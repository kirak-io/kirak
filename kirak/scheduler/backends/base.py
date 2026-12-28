# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Abstract base class for all scheduler queue backends.

Mirrors the DatabaseDriver ABC pattern so backends are fully swappable
without touching SchedulerModule or Worker code.
"""

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, Optional, Tuple

from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import ProviderCheckMixin
from kirak.core.providers import TimedProviderMixin


# A running job is only treated as orphaned this long after job_timeout, so a job the
# worker is about to stop at the timeout is not reset first
STALE_GRACE_SECONDS = 60
SECONDS_PER_DAY = 24 * 60 * 60

# Keys (case-insensitive substrings) that must never appear in a job payload.
# Job payloads are stored in the queue backend (DB/Redis/RabbitMQ) and may be
# logged or exported.  Secrets belong in the task handler's own secure lookup,
# not in the enqueued data.
_PAYLOAD_KEY_BLOCKLIST: frozenset[str] = frozenset({
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "private_key", "privatekey", "credentials", "credential",
    "access_token", "refresh_token", "jwt", "bearer",
    "webhook_secret", "signing_secret", "auth_token",
})


class Job:
    """Represents a job claimed from the queue."""

    __slots__ = ("id", "queue", "task", "payload", "attempts", "max_attempts")

    def __init__(
        self,
        id: Any,
        queue: str,
        task: str,
        payload: Dict[str, Any],
        attempts: int,
        max_attempts: int,
    ) -> None:
        self.id = id
        self.queue = queue
        self.task = task
        self.payload = payload
        self.attempts = attempts
        self.max_attempts = max_attempts


def check_tick_support(name: str, backend: Any) -> None:
    """Refuse a provider that cannot run in tick mode. Called before any provider connects, so a
    refusal never leaves another provider connected."""
    if not backend.SUPPORTS_TICK:
        raise ConfigurationError(
            f"Scheduler provider '{name}' supports loops mode only (scheduler.mode = tick needs a provider that supports tick)",
            config_key=f"scheduler.providers.{name}",
        )


class QueueBackend(TimedProviderMixin, ProviderCheckMixin, ABC):
    """
    Abstract interface every queue backend must implement.

    The Worker and SchedulerModule only talk to this interface -- the backend
    is fully swappable (database -> redis -> rabbitmq) without changing any
    other code.

    Class attributes a backend declares:
        TYPE_NAME:     the "type" string used in kirak.json.
        SECRET_FIELDS: config fields read from env vars, never from kirak.json.
                       Field F on instance "redis" is read from KIRAK_SCHEDULER_REDIS_F.

    Backends receive their own kirak.json entry as config. Module-wide tuning
    (poll_interval, concurrency, ...) is read from scheduler.config.
    """

    TYPE_NAME: str = ""
    SECRET_FIELDS: Tuple[str, ...] = ()

    def __init__(self, config: Dict[str, Any], scheduler: Any = None) -> None:
        self.config = config
        self.scheduler = scheduler

    @property
    def instance_name(self) -> str:
        """The kirak.json instance name; falls back to the type when built directly."""
        return self.config.get("name") or self.TYPE_NAME

    def _require(self, *fields: str) -> None:
        """Fail early when a required config field is missing."""
        missing = [f for f in fields if not self.config.get(f)]
        if missing:
            raise ConfigurationError(
                f"Scheduler provider '{self.instance_name}' is missing: {', '.join(missing)}",
                config_key=f"scheduler.providers.{self.instance_name}",
            )

    @abstractmethod
    async def connect(self) -> None:
        """Establish backend connection / create table if needed."""
        pass

    @abstractmethod
    async def disconnect(self) -> None:
        """Close backend connections gracefully."""
        pass

    # Tick mode (run_once) drives a provider by polling: it needs dequeue and next_run_at
    SUPPORTS_TICK = False

    def job_time_limit(self, job_timeout: float) -> float:
        """Seconds the worker lets a job run on this backend: job_timeout, unless the backend
        cannot hold a running job that long (RabbitMQ caps it below its consumer_timeout)."""
        return job_timeout

    def _stale_after(self) -> int:
        """Seconds a job must have been running before reset_stale may reset it."""
        return int(self.scheduler.config.job_timeout) + STALE_GRACE_SECONDS

    def _finished_job_ttl(self) -> int:
        """Seconds a finished job's record is kept (job_retention_days); 0 keeps it forever."""
        return int(self.scheduler.config.job_retention_days) * SECONDS_PER_DAY

    @staticmethod
    def _validate_payload(payload: Dict[str, Any]) -> None:
        """
        Reject payloads that contain secret-looking keys.

        Job payloads are persisted in queue storage and may be logged.
        Secrets must be stored in a secure vault and looked up inside the
        task handler -- never embedded in the enqueued payload.

        Raises:
            ValueError: If a blocklisted key is found.
        """
        for key in payload:
            key_lower = key.lower()
            for blocked in _PAYLOAD_KEY_BLOCKLIST:
                if blocked in key_lower:
                    raise ValueError(
                        f"Job payload contains a potentially sensitive key '{key}'. "
                        "Store secrets in a secure vault and look them up inside the "
                        "task handler instead of embedding them in the payload."
                    )

    @abstractmethod
    async def enqueue(
        self,
        task: str,
        payload: Dict[str, Any],
        *,
        queue: str = "default",
        priority: int = 0,
        run_at: int,
        max_attempts: int = 3,
    ) -> str:
        """
        Insert a job into the queue.

        SECURITY: Never put secrets (passwords, tokens, API keys, credentials)
        in the payload -- it is stored in queue backend storage and may be logged.
        Look secrets up inside the task handler from a secure vault instead.
        Call _validate_payload(payload) at the top of every concrete implementation.

        Args:
            task: Registered task name.
            payload: Arbitrary dict passed to the task function.
            queue: Named queue (default: "default").
            priority: Higher = picked up first (default: 0).
            run_at: Unix epoch seconds -- when the job becomes eligible.
            max_attempts: Max retry count before marking failed.

        Returns:
            Job ID as string.
        """
        pass

    @abstractmethod
    async def dequeue(self, queue: str) -> Optional[Job]:
        """
        Atomically claim the next eligible job.

        For the database backend this uses FOR UPDATE SKIP LOCKED so
        multiple concurrent workers cannot claim the same row.

        Args:
            queue: Named queue to poll.

        Returns:
            A Job instance if one is available, else None.
        """
        pass

    @abstractmethod
    async def ack(self, job_id: Any) -> None:
        """Mark a job as successfully completed."""
        pass

    @abstractmethod
    async def nack(self, job_id: Any, error: str, retry_at: Optional[int]) -> None:
        """
        Mark a job as failed.

        Args:
            job_id: The job to nack.
            error: Error message / traceback to store.
            retry_at: If not None, reschedule at this epoch second; else mark permanently failed.
        """
        pass

    @abstractmethod
    async def reset_stale(self, queue: str = "default") -> int:
        """
        Reset jobs orphaned in 'running' state back to 'pending'.

        This handles the case where a worker process crashed mid-job. The worker calls it
        at startup and then every minute, while other app instances may be running jobs
        on the same queue, so a backend shared between processes must only reset jobs whose
        worker is gone: the database backend by an expired lease, Redis by _stale_after().

        Returns:
            Number of jobs reset.
        """
        pass

    @abstractmethod
    async def start_consuming(
        self,
        queue: str,
        handler: Callable[[Job], Any],
    ) -> None:
        """
        Start the consumption loop.

        For DB/Redis backends: runs an async poll loop.
        For RabbitMQ: sets up channel.basic_consume() (push-based).

        The Worker calls this and never returns until shutdown.
        """
        pass

    @property
    def is_push_based(self) -> bool:
        """
        Return True for push-based backends (e.g. RabbitMQ) where the broker
        delivers messages via a callback rather than a poll loop.

        The Worker checks this flag at startup: push-based backends are driven
        via start_consuming(); poll-based backends are driven via dequeue() in
        the Worker's own job loop.
        """
        return False

    async def try_acquire_cron_lock(self, name: str, *, slot: int) -> bool:
        """
        Claim one firing of cron `name` before enqueuing it.

        `slot` is the epoch second of the minute being fired (cron.prev_run), the same on
        every app instance however their loops' ticks are spread. Backends that can share
        state between instances override this so exactly one instance gets True per
        (name, slot); an instance that ticks late gets False for a slot already claimed.
        The default always returns True (single-instance safe).

        Returns:
            True if the caller should enqueue the cron job, False otherwise.
        """
        return True
