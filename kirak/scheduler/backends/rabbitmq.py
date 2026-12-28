# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
RabbitMQ queue backend (optional).

Push-based consumption via aio-pika. Each named queue maps to a RabbitMQ
queue with the same name. Messages are durable and use manual ack.

Two more queues are declared beside each named queue "q":

  q.delay   jobs waiting for their time (a retry after retry_backoff, or a run_at in
            the future). Each is published with an expiry; when it expires RabbitMQ
            dead-letters it back to "q". Nothing consumes q.delay.
  q.failed  jobs that used up all their attempts, with the last error. Nothing
            consumes it: inspect or replay the messages from the broker.

Cron locks are exclusive queues named kirak.cron-lock.<name>.<slot>: RabbitMQ refuses a
second connection that declares one (RESOURCE_LOCKED), and drops it when its connection closes.

Requires: pip install kirak[scheduler-rabbitmq]
"""

import asyncio
import json
import re
import time
import uuid
import logging
from typing import Any, Callable, Dict, Optional, Set

from kirak.catalog.specs import scheduler as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import CREDENTIALS_INVALID, PERMISSION_DENIED, PROVIDER_UNREACHABLE, CheckResult

from .base import Job, QueueBackend

logger = logging.getLogger("scheduler.rabbitmq")

DEFAULT_URL = "amqp://guest:guest@localhost/"

DELAY_SUFFIX = ".delay"
FAILED_SUFFIX = ".failed"

# RabbitMQ stores a message expiry as milliseconds in 32 bits (about 49 days). A longer
# delay is served in chunks: the message comes back early and is deferred again.
MAX_DELAY_SECONDS = 30 * 24 * 3600

# RabbitMQ gives a delivery back to the queue when it is not acked within the broker's
# consumer_timeout, while the job may still be running. Jobs are stopped this long before
# it, so they are settled in time. RabbitMQ's own default is 30 minutes.
DEFAULT_CONSUMER_TIMEOUT = 1800
CONSUMER_TIMEOUT_MARGIN = 60

CRON_LOCK_PREFIX = "kirak.cron-lock."
# How long a claimed minute stays locked: longer than any instance's cron tick can trail
# the first one (60 s apart at most), short enough that locks do not pile up.
CRON_LOCK_HOLD_SECONDS = 300

REDELIVERED_ERROR = ("The worker stopped during the job (crash, shutdown or broker consumer_timeout) "
                     "and no attempts are left")

# Strips "user:password@" from AMQP URLs before logging.
_CREDENTIAL_RE = re.compile(r":[^@/]+@")


def _safe_url(url: str) -> str:
    return _CREDENTIAL_RE.sub(":***@", url)


class RabbitMQBackend(QueueBackend):
    """
    Job queue backed by RabbitMQ.

    Delivery is push-based (channel.basic_consume) so there is no poll
    interval. Jobs are dispatched as fast as RabbitMQ sends them, up to
    the configured concurrency prefetch count.

    Config keys: consumer_timeout (the broker's, in seconds; default 1800); url is a secret
    read from env (default amqp://guest:guest@localhost/ when unset).
    """

    @property
    def is_push_based(self) -> bool:
        return True

    TYPE_NAME = "rabbitmq"
    SECRET_FIELDS = _specs.RABBITMQ.secret_fields

    def __init__(self, config: Dict[str, Any], scheduler: Any = None) -> None:
        super().__init__(config, scheduler)
        try:
            import aio_pika  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "RabbitMQ backend requires the aio-pika package"
            ) from exc

        self._consumer_timeout = self._read_consumer_timeout()
        self._connection: Any = None
        self._channel: Any = None
        # Cron locks live on a connection of their own: a refused lock closes its channel,
        # and a robust connection would redeclare the exclusive queues after a reconnect.
        self._lock_connection: Any = None
        self._lock_releases: Set["asyncio.Task[None]"] = set()
        # Delivered messages by job id, until the worker acks or nacks the job
        self._inflight: Dict[Any, Any] = {}
        # Queues whose delay and failed queues are already declared
        self._declared: set = set()

    def _read_consumer_timeout(self) -> int:
        value = self.config.get("consumer_timeout", DEFAULT_CONSUMER_TIMEOUT)
        if isinstance(value, bool) or not isinstance(value, int) or value <= CONSUMER_TIMEOUT_MARGIN:
            raise ConfigurationError(
                f"Scheduler provider '{self.instance_name}': consumer_timeout must be the broker's "
                f"consumer_timeout in whole seconds, above {CONSUMER_TIMEOUT_MARGIN}; got {value!r}",
                config_key=f"scheduler.providers.{self.instance_name}.consumer_timeout",
            )
        return value

    def job_time_limit(self, job_timeout: float) -> float:
        """job_timeout, capped so a job ends before the broker gives its message back."""
        return min(job_timeout, self._consumer_timeout - CONSUMER_TIMEOUT_MARGIN)

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Connects and opens a channel, which needs valid credentials and access to the
        virtual host. The queues are not declared: that would create them."""
        import aio_pika
        from aiormq.exceptions import AMQPConnectionError, ConnectionNotAllowed, ProbableAuthenticationError

        url = self.config.get("url") or DEFAULT_URL
        try:
            connection = await aio_pika.connect(url, timeout=timeout)
        except ProbableAuthenticationError:
            return CheckResult.failed(CREDENTIALS_INVALID, f"RabbitMQ at {_safe_url(url)} rejected the credentials")
        except ConnectionNotAllowed:
            return CheckResult.failed(PERMISSION_DENIED, f"RabbitMQ at {_safe_url(url)} refused access to the "
                                                         "virtual host")
        except AMQPConnectionError as exc:
            return CheckResult.failed(PROVIDER_UNREACHABLE, f"Could not connect to RabbitMQ at {_safe_url(url)}: {exc}")
        try:
            await connection.channel()
        finally:
            await connection.close()
        default = " (the default URL: url is not set)" if not self.config.get("url") else ""
        return CheckResult.ok(f"RabbitMQ at {_safe_url(url)} accepted a connection{default}")

    async def connect(self) -> None:
        import aio_pika

        url = self.config.get("url") or DEFAULT_URL
        self._connection = await aio_pika.connect_robust(url)
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=self.scheduler.config.concurrency, global_=True)
        logger.info("RabbitMQBackend connected to %s", _safe_url(url))
        job_timeout = self.scheduler.config.job_timeout
        limit = self.job_time_limit(job_timeout)
        if limit < job_timeout:
            logger.warning(
                "Scheduler provider '%s': jobs are stopped after %ss, not job_timeout (%ss), because "
                "RabbitMQ gives a job back after consumer_timeout (%ds) and it would run twice. To allow "
                "longer jobs, raise consumer_timeout on the broker and this provider's consumer_timeout.",
                self.instance_name, limit, job_timeout, self._consumer_timeout,
            )

    async def disconnect(self) -> None:
        for release in list(self._lock_releases):
            release.cancel()
        if self._lock_connection is not None and not self._lock_connection.is_closed:
            await self._lock_connection.close()  # drops the locks it holds
        if self._connection and not self._connection.is_closed:
            await self._connection.close()
            logger.debug("RabbitMQBackend disconnected")

    async def try_acquire_cron_lock(self, name: str, *, slot: int) -> bool:
        """Claim the firing of cron `name` for minute `slot` across app instances.

        The claim is an exclusive queue named after the cron and the minute, held for
        CRON_LOCK_HOLD_SECONDS; a crashed holder never keeps it, since RabbitMQ drops the
        queue with its connection.
        """
        import aio_pika
        from aiormq.exceptions import ChannelLockedResource

        if self._lock_connection is None or self._lock_connection.is_closed:
            self._lock_connection = await aio_pika.connect(self.config.get("url") or DEFAULT_URL)
        channel = await self._lock_connection.channel()
        lock = f"{CRON_LOCK_PREFIX}{name}.{slot}"
        try:
            await channel.declare_queue(lock, exclusive=True)
        except ChannelLockedResource:
            return False  # held by another instance; the broker closed this channel
        await channel.close()
        release = asyncio.create_task(self._release_cron_lock(lock, CRON_LOCK_HOLD_SECONDS))
        self._lock_releases.add(release)
        release.add_done_callback(self._lock_releases.discard)
        return True

    async def _release_cron_lock(self, lock: str, after: float) -> None:
        await asyncio.sleep(after)
        try:
            channel = await self._lock_connection.channel()
            await channel.queue_delete(lock)
            await channel.close()
        except Exception as exc:  # connection gone: the broker dropped the lock with it
            logger.debug("Cron lock %s not deleted: %s", lock, exc)

    async def _declare(self, queue: str) -> Any:
        """Declare a named queue with its delay and failed queues, once per queue."""
        rmq_queue = await self._channel.declare_queue(queue, durable=True)
        if queue not in self._declared:
            await self._channel.declare_queue(
                queue + DELAY_SUFFIX,
                durable=True,
                arguments={"x-dead-letter-exchange": "", "x-dead-letter-routing-key": queue},
            )
            await self._channel.declare_queue(queue + FAILED_SUFFIX, durable=True)
            self._declared.add(queue)
        return rmq_queue

    async def _publish(self, queue: str, body: Dict[str, Any], *, priority: int = 0, delay: int = 0) -> None:
        """Publish a job to "queue", or to its delay queue when it is not due yet."""
        import aio_pika

        await self._declare(queue)
        target = queue
        expiration = None
        if delay > 0:
            target = queue + DELAY_SUFFIX
            expiration = min(delay, MAX_DELAY_SECONDS)
        await self._channel.default_exchange.publish(
            aio_pika.Message(
                body=json.dumps(body).encode(),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                priority=min(priority, 9),  # RabbitMQ max priority is 9
                expiration=expiration,
            ),
            routing_key=target,
        )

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
        self._validate_payload(payload or {})

        job_id = str(uuid.uuid4())
        body = {
            "id": job_id,
            "task": task,
            "payload": payload or {},
            "attempts": 0,
            "max_attempts": max_attempts,
            "run_at": run_at,
            "queue": queue,
        }
        await self._publish(queue, body, priority=priority, delay=run_at - int(time.time()))
        return job_id

    async def dequeue(self, queue: str) -> Optional[Job]:
        # RabbitMQ is push-based; dequeue() is not used -- start_consuming() handles delivery
        raise NotImplementedError("RabbitMQ backend uses start_consuming(), not dequeue()")

    async def ack(self, job_id: Any) -> None:
        item = self._inflight.pop(job_id, None)
        if item is None:
            return  # already settled
        await item[0].ack()

    async def nack(self, job_id: Any, error: str, retry_at: Optional[int]) -> None:
        """Retry the job at retry_at, or park it in the failed queue when retry_at is None.

        The new copy is published before the delivered message is acked, so a crash
        in between repeats the job instead of losing it.
        """
        item = self._inflight.pop(job_id, None)
        if item is None:
            return  # already settled
        message, data, queue = item
        data = {**data, "attempts": data.get("attempts", 0) + 1, "error": error[:4000]}
        if retry_at is not None:
            data["run_at"] = retry_at
            await self._publish(queue, data, delay=max(retry_at - int(time.time()), 0))
        else:
            await self._channel.default_exchange.publish(
                self._failed_message(data), routing_key=queue + FAILED_SUFFIX,
            )
        await message.ack()

    @staticmethod
    def _failed_message(data: Dict[str, Any]) -> Any:
        import aio_pika

        return aio_pika.Message(body=json.dumps(data).encode(), delivery_mode=aio_pika.DeliveryMode.PERSISTENT)

    async def _count_lost_run(self, queue: str, message: Any, data: Dict[str, Any]) -> None:
        """Count the run a redelivered message stands for, then retry or park the job.

        The broker redelivers a message the worker never settled (crash, shutdown, consumer
        timeout) unchanged, so the attempts in its body miss that run and max_retries would
        never stop a job that keeps crashing the worker. The new count goes in a new copy.
        """
        data = {**data, "attempts": data.get("attempts", 0) + 1}
        if data["attempts"] >= data.get("max_attempts", 3):
            logger.warning("Job %s was interrupted on its last attempt; parking it in %s",
                           data["id"], queue + FAILED_SUFFIX)
            data["error"] = REDELIVERED_ERROR
            await self._channel.default_exchange.publish(
                self._failed_message(data), routing_key=queue + FAILED_SUFFIX,
            )
        else:
            await self._publish(queue, data)
        await message.ack()

    async def reset_stale(self, queue: str = "default") -> int:
        # RabbitMQ handles unacked messages automatically on reconnect
        return 0

    async def start_consuming(self, queue: str, handler: Callable[[Job], Any]) -> None:
        """Push-based consumption -- RabbitMQ calls back for each message."""
        import asyncio

        rmq_queue = await self._declare(queue)

        async def on_message(message: Any) -> None:
            try:
                data = json.loads(message.body.decode())
                if not isinstance(data, dict) or "id" not in data or "task" not in data:
                    raise ValueError("missing id or task")
            except (ValueError, UnicodeDecodeError) as exc:
                logger.error("RabbitMQ message on %s is not a job, dropping it: %s", queue, exc)
                await message.reject(requeue=False)
                return

            wait = data.get("run_at", 0) - int(time.time())
            if wait > 0:
                # Not due (a delay longer than RabbitMQ can hold, or an old message): wait in
                # the delay queue instead of being redelivered in a tight loop.
                await self._publish(queue, data, delay=wait)
                await message.ack()
                return

            if message.redelivered:
                await self._count_lost_run(queue, message, data)
                return

            job = Job(
                id=data["id"],
                queue=data.get("queue", queue),
                task=data["task"],
                payload=data.get("payload", {}),
                attempts=data.get("attempts", 0) + 1,
                max_attempts=data.get("max_attempts", 3),
            )
            self._inflight[job.id] = (message, data, queue)
            try:
                await handler(job)
            except asyncio.CancelledError:
                # Shutting down mid-job: give the message back so another worker runs it.
                if self._inflight.pop(job.id, None) is not None:
                    await message.nack(requeue=True)
                raise
            except Exception as exc:
                # The worker settles every job itself; reaching here is a bug, so park the job.
                logger.error("RabbitMQ job handler raised for job %s: %s", job.id, exc)
                await self.nack(job.id, f"Handler raised: {exc}", None)
            finally:
                if job.id in self._inflight:
                    logger.warning("Job %s was not acked or nacked by the worker; acking it", job.id)
                    await self.ack(job.id)

        await rmq_queue.consume(on_message)

        # Block until cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            pass
