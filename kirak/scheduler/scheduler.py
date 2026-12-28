# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
SchedulerModule -- the public facade for the Kirak scheduler.

Inherits from BaseModule for hooks, logging, and dispatch support.
Follows the same lazy-init pattern as Payments, AI, and Storage modules.

Usage:
    # In on_kirak_ready callback:
    @kirak.scheduler.task("send_welcome_email")
    async def send_welcome_email(payload: dict) -> None:
        await kirak.notifications.send_email({...})

    @kirak.scheduler.cron("0 9 * * 1-5")
    async def daily_digest(payload: dict) -> None:
        ...

    # Enqueue from a hook:
    @kirak.on("users").hook("after_create")
    async def on_user_created(result):
        await kirak.scheduler.enqueue({"task": "send_welcome_email", "payload": {"user_id": result["data"]["id"]}})
        return result
"""

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import httpx

from ..core.base_module import BaseModule
from ..core.error_response import create_success_response
from ..core.exceptions import ConfigurationError, KirakException
from ..core.manifest import SCHEDULER_MODE_TICK, TICK_MAX_JOB_TIMEOUT_S
from ..core.providers import ProviderSet
from .backends.base import check_tick_support
from .backends.registry import DATABASE_TYPE, create_scheduler_registry

ENV_PREFIX = "KIRAK_SCHEDULER"
# Removes finished jobs older than job_retention_days; daily at 03:30 UTC, after monitoring's 03:00 retention
HISTORY_CLEANUP_CRON = "30 3 * * *"
HISTORY_CLEANUP_TASK = "kirak_scheduler_history_cleanup"
FINISHED_STATUSES = ("done", "failed")

# Who a task runs as (task / cron run_as=).
RUN_AS_SYSTEM = "system"
RUN_AS_CALLER = "caller"
RUN_AS_VALUES = (RUN_AS_SYSTEM, RUN_AS_CALLER)
# The payload key a run_as="caller" job's enqueuer is stored under. Kirak sets it at enqueue,
# strips any copy a caller sent, and removes it before the hooks and the task see the payload.
ENQUEUED_BY_KEY = "_kirak_enqueued_by"
# Every stored job carries an HMAC of its task and payload (enqueuer included) under this key,
# made with the app's secret: a job written straight into Redis, RabbitMQ or the jobs
# table by someone without that secret is refused by the worker instead of run.
JOB_SIGNATURE_KEY = "_kirak_signature"
_RESERVED_KEYS = (ENQUEUED_BY_KEY, JOB_SIGNATURE_KEY)
GUEST_ROLE = "guest"
SYSTEM_ROLE = "system"


# The next-due notify to the host waits at most this long, because it sits inside the write
NOTIFY_TIMEOUT_S = 2.0
NOTIFY_ATTEMPTS = 2
NOTIFY_TOKEN_HEADER = "X-Kirak-Tick-Token"


async def _post_next_due(url: str, token: str, next_due: Optional[int],
                         transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
    async with httpx.AsyncClient(transport=transport, timeout=NOTIFY_TIMEOUT_S) as client:
        response = await client.post(url, json={"next_due": next_due}, headers={NOTIFY_TOKEN_HEADER: token})
    response.raise_for_status()


def check_tick_job_timeout(job_timeout: float) -> None:
    """Refuse a tick-mode job_timeout that cannot fit a tick's budget. Checked at startup,
    so a misconfigured tenant fails at deploy rather than never running its jobs."""
    if job_timeout > TICK_MAX_JOB_TIMEOUT_S:
        raise ConfigurationError(
            f"scheduler.job_timeout is {job_timeout} s, but in tick mode it must be at most "
            f"{TICK_MAX_JOB_TIMEOUT_S} s: a job that does not fit a tick's budget never starts",
            config_key="scheduler.job_timeout",
        )


def _check_run_as(run_as: Optional[str], allowed: Tuple[str, ...]) -> None:
    if run_as is not None and run_as not in allowed:
        raise ValueError(f"run_as must be one of {', '.join(allowed)} (or omitted for guest), not {run_as!r}")


def _without_reserved(payload: Any) -> Any:
    """The payload without the keys only Kirak may set (enqueuer, signature)."""
    if isinstance(payload, dict) and any(k in payload for k in _RESERVED_KEYS):
        return {k: v for k, v in payload.items() if k not in _RESERVED_KEYS}
    return payload


def _signed_content(task: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"task": task, "payload": payload}


def sign_job_payload(task: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """The payload as stored: with its signature. The payload must be JSON, as every backend
    stores it as JSON (the signature covers that form, so it survives the round trip)."""
    from kirak.core.utils import signing
    payload = dict(payload)
    payload[JOB_SIGNATURE_KEY] = signing.signature(signing.JOB, _signed_content(task, payload))
    return payload


SCHEDULE_SIGNATURE_KEY = "_kirak_schedule_signature"


def _schedule_content(cron_expression: Any, queue: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    # The cron and queue are signed too: a row that keeps its payload but moves to a new cron is changed
    return {"cron_expression": cron_expression, "queue": queue, "payload": payload}


def sign_schedule(cron_expression: Any, queue: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """The schedule payload as stored: with the signature over its cron, queue and payload."""
    from kirak.core.utils import signing
    payload = {k: v for k, v in dict(payload).items() if k != SCHEDULE_SIGNATURE_KEY}
    payload[SCHEDULE_SIGNATURE_KEY] = signing.signature(
        signing.SCHEDULE, _schedule_content(cron_expression, queue, payload))
    return payload


def verified_schedule_payload(cron_expression: Any, queue: Any, stored: Any) -> Optional[Dict[str, Any]]:
    """The stored payload without its signature when the signature matches the row, else None."""
    from kirak.core.utils import signing
    payload = dict(stored or {})
    mac = payload.pop(SCHEDULE_SIGNATURE_KEY, None)
    if not signing.verify(signing.SCHEDULE, _schedule_content(cron_expression, queue, payload), mac):
        return None
    return payload


def verified_job_payload(task: str, stored: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The stored payload without its signature when the signature matches, else None."""
    from kirak.core.utils import signing
    payload = dict(stored or {})
    mac = payload.pop(JOB_SIGNATURE_KEY, None)
    if not signing.verify(signing.JOB, _signed_content(task, payload), mac):
        return None
    return payload


def _check_single_database(provider_set: ProviderSet) -> None:
    """All database instances would share one scheduler_jobs table and CRUD model."""
    names = provider_set.names_of_type(DATABASE_TYPE)
    if len(names) > 1:
        raise ConfigurationError(
            f"scheduler providers: at most one '{DATABASE_TYPE}' provider is allowed, "
            f"found {len(names)}: {', '.join(names)}",
            config_key="scheduler.providers",
        )


class SchedulerModule(BaseModule):
    """
    Kirak scheduler facade providing task registration, cron scheduling,
    and job enqueuing over swappable queue backends.

    kirak.json declares the active backends (provider instances) and the default:

        "scheduler": {
            "default_provider": "db",
            "providers": {
                "db":    {"type": "database"},
                "redis": {"type": "redis"}
            }
        }

    Every backend gets its own worker loop. enqueue() takes an optional "provider"
    (an instance name); omitted means default_provider. Secrets come from
    KIRAK_SCHEDULER_<INSTANCE>_<FIELD>.
    """

    def __init__(self, db_pool: Any = None, auth: Any = None, kirak_instance: Any = None) -> None:
        super().__init__(db_pool=db_pool, slug="scheduler")
        self._default_model = "scheduler_jobs"
        self._auth = auth  # Auth module reference -- the router authenticates callers with it
        self._kirak_instance = kirak_instance

        # In-memory registries -- populated before worker starts
        self._registry: Dict[str, Callable] = {}
        self._cron_registry: Dict[str, Tuple[str, Callable]] = {}
        # Backend instance name a cron fires on; None means the default provider
        self._cron_providers: Dict[str, Optional[str]] = {}
        # Queue a cron enqueues onto; None means default_queue
        self._cron_queues: Dict[str, Optional[str]] = {}
        # check_tick_settings() scans 500 firings per cron (about 200 ms for a monthly one), so it
        # runs once. Where the build checked it, the Worker's snapshot carries this True and the
        # cold start of every isolate skips the scan.
        self._tick_settings_checked = False
        # Who a task runs as (RUN_AS_SYSTEM, RUN_AS_CALLER); a task not listed runs as guest
        self._run_as: Dict[str, str] = {}

        # Connected backends by instance name and the worker -- filled by start()
        self._backends: Dict[str, Any] = {}
        self._worker: Any = None
        self._config: Any = None
        # Queues already warned about, so a busy producer does not flood the log
        self._warned_queues: Set[str] = set()

        self._backend_registry = create_scheduler_registry()
        self._providers = self._build_provider_set()

    def _setup_module(self) -> None:
        pass  # nothing to do at BaseModule init time

    @property
    def config(self) -> Any:
        if self._config is None:
            from kirak.core.merged_config import MergedConfig
            self._config = MergedConfig(self._manifest_section(), None)
        return self._config

    def _consumed_queues(self) -> List[str]:
        """The queues this app's worker consumes: default_queue, then scheduler.queues."""
        return list(dict.fromkeys([self.config.default_queue, *self.config.queues]))

    def _manifest_section(self) -> Any:
        from kirak.core.manifest import SchedulerManifest
        if self._kirak_instance and hasattr(self._kirak_instance, "manifest"):
            return self._kirak_instance.manifest.scheduler
        return SchedulerManifest()

    def _build_provider_set(self) -> ProviderSet:
        manifest = self._manifest_section()
        return ProviderSet(
            self._backend_registry,
            manifest.default_provider,
            manifest.providers,
            module=self,
            env_prefix=ENV_PREFIX,
            checks=[_check_single_database],
        )

    def provider_sets(self) -> list:
        return [self._providers]

    def register_provider(self, type_name: str, cls: Optional[type] = None) -> Any:
        """
        Register a custom QueueBackend subclass under a type name, usable as "type"
        in kirak.json. Call from on_kirak_ready. Omit cls to use as a decorator.
        """
        return self._backend_registry.register(type_name, cls)

    # ------------------------------------------------------------------ #
    # Backend lookup
    # ------------------------------------------------------------------ #

    def _get_backend(self, name: Optional[str] = None) -> Any:
        """Return the connected backend for an instance name, or the default when None."""
        if not self._backends:
            raise KirakException(
                "Scheduler is not started. Add 'scheduler' to modules in kirak.json "
                "or call await kirak.scheduler.start().",
                code="SCHEDULER_NOT_STARTED",
                status_code=503,
            )
        chosen = name if name is not None else self._providers.default
        if chosen not in self._backends:
            raise KirakException(
                f"scheduler provider '{chosen}' is not configured. "
                f"Active providers: {', '.join(self._backends)}",
                code="PROVIDER_NOT_CONFIGURED",
                status_code=400,
                details={"provider": chosen, "active": list(self._backends)},
            )
        return self._backends[chosen]

    def _database_provider_name(self) -> Optional[str]:
        """Instance name of the (single) database-type provider, or None."""
        names = self._providers.names_of_type(DATABASE_TYPE)
        return names[0] if names else None

    def _database_backend(self) -> Any:
        """The connected database backend, or None when no database provider is running."""
        name = self._database_provider_name()
        return self._backends.get(name) if name else None

    # ------------------------------------------------------------------ #
    # Lifecycle -- called by kirak_instance during startup/shutdown
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """
        Connect every configured backend and launch the worker loops.

        Called automatically when "scheduler" is in kirak.json modules. If any backend fails to
        connect, the ones already connected are disconnected and startup fails:
        a configured backend without a worker would only accumulate jobs.
        """
        from .worker import Worker
        from .api_call import register as register_api_call

        self.check_tick_settings()
        if self.config.mode == SCHEDULER_MODE_TICK:
            for name in self._providers.names:
                check_tick_support(name, self._providers.get(name))
        register_api_call(self)

        await self._connect_backends()
        self._register_history_cleanup()

        self._worker = Worker(self)
        await self._worker.start()
        self.logger.info(
            "SchedulerModule started (providers=%s, default=%s)",
            ", ".join(self._backends), self._providers.default,
        )

    def check_tick_settings(self) -> None:
        """The tick-mode refusals that need nothing but config: the job timeout and the code crons'
        shortest gap. Called from start(), and from the app build where the host builds Kirak at
        import -- there startup runs on the first request, so a refusal raised then reaches the
        owner as an opaque 502 and a rolled-back deploy instead of failing the deploy itself.
        Provider tick support stays in start(), which builds the providers anyway:
        building them here would put them in the import snapshot. Scans once."""
        if self.config.mode != SCHEDULER_MODE_TICK or self._tick_settings_checked:
            return
        check_tick_job_timeout(self.config.job_timeout)
        self._check_tick_crons()
        self._tick_settings_checked = True

    def _check_tick_crons(self) -> None:
        """Refuse a code cron that fires closer together than the tick minimum. Checked while
        the app is built so a misconfigured app fails at deploy, not on the first tick."""
        if self.config.mode != SCHEDULER_MODE_TICK:
            return
        from .cron import check_min_interval

        for name, (expr, _func) in self._cron_registry.items():
            try:
                check_min_interval(expr, self.config.min_interval_seconds, int(time.time()))
            except ValueError as exc:
                raise ConfigurationError(
                    f"cron '{name}': {exc}", config_key="scheduler.min_interval_seconds",
                ) from exc

    def _register_history_cleanup(self) -> None:
        """Finished jobs in scheduler_jobs are removed after job_retention_days by a daily cron.
        Redis job hashes expire instead, and RabbitMQ keeps no record of a finished job."""
        if self.config.job_retention_days <= 0 or self._database_provider_name() is None:
            return
        self.cron(HISTORY_CLEANUP_CRON, name=HISTORY_CLEANUP_TASK)(self._prune_job_history)

    async def _prune_job_history(self, payload: Optional[Dict[str, Any]] = None) -> None:
        from ..core.context import as_system

        cutoff = datetime.now(timezone.utc) - timedelta(days=self.config.job_retention_days)
        with as_system():
            result = await self._kirak_instance.destroy(self._default_model, {
                "status__in": list(FINISHED_STATUSES),
                "completed_at__lt": cutoff.isoformat(),
                # Schedule definitions live in the same table; they are never finished jobs
                "cron_expression__is_null": 1,
            })
        deleted = (result.get("data") or {}).get("deleted_count", 0)
        self.logger.info("Removed %d finished scheduler jobs older than %d days",
                         deleted, self.config.job_retention_days)

    async def stop(self) -> None:
        """Gracefully stop the worker loops and disconnect every backend."""
        if self._worker:
            await self._worker.stop()
        await self._disconnect(self._backends)
        self._backends = {}
        self.logger.info("SchedulerModule stopped")

    def after_mount(self, app: Any) -> None:
        if self.config.mode == SCHEDULER_MODE_TICK:
            from .router import get_tick_router
            app.include_router(get_tick_router(self))

    async def next_due(self) -> Optional[int]:
        """The earliest epoch second the scheduler has work due, or None when nothing is scheduled."""
        if self._worker is None:
            raise ConfigurationError("Scheduler is not started; next_due needs a started scheduler")
        return await self._worker.next_due(int(time.time()))

    async def notify_next_due(self, next_due: Optional[int]) -> None:
        """Tick mode: tell the host when work is next due, so its clock ticks then rather than
        at its own interval. The write is already stored, so a failed or slow notify is logged and
        not raised; the host's safety tick covers a missed one."""
        url = self.config.next_due_webhook_url
        if self.config.mode != SCHEDULER_MODE_TICK or not url:
            return
        token = os.getenv("KIRAK_SCHEDULER_TICK_TOKEN", "")
        # One retry for a transient failure. Both attempts share NOTIFY_TIMEOUT_S, so the write
        # never waits longer than that.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + NOTIFY_TIMEOUT_S
        last_error: Optional[BaseException] = None
        for _attempt in range(NOTIFY_ATTEMPTS):
            try:
                await asyncio.wait_for(_post_next_due(url, token, next_due), deadline - loop.time())
                return
            except (asyncio.TimeoutError, httpx.HTTPError) as exc:
                last_error = exc
        self.logger.warning("Next-due notify to %s failed: %r", url, last_error)

    async def run_once(self, budget_s: float) -> Optional[int]:
        """Tick mode: run one pass of the due work within budget_s seconds and return the
        earliest epoch second anything is due next (None when nothing is scheduled)."""
        if self.config.mode != SCHEDULER_MODE_TICK:
            raise ConfigurationError(
                "run_once needs scheduler.mode = \"tick\"", config_key="scheduler.mode",
            )
        if self._worker is None:
            raise ConfigurationError("Scheduler is not started; run_once needs a started scheduler")
        return await self._worker.run_once(budget_s)

    async def _connect_backends(self) -> None:
        connected: Dict[str, Any] = {}
        for name in self._providers.names:
            try:
                backend = self._providers.get(name)
                await backend.connect()
            except Exception as exc:
                await self._disconnect(connected)
                if isinstance(exc, KirakException):
                    raise
                raise KirakException(
                    f"Scheduler provider '{name}' failed to connect: {exc}",
                    code="QUEUE_BACKEND_ERROR",
                    status_code=503,
                    details={"provider": name},
                ) from exc
            connected[name] = backend
        self._backends = connected

    async def _disconnect(self, backends: Dict[str, Any]) -> None:
        for name, backend in backends.items():
            try:
                await backend.disconnect()
            except Exception as exc:
                self.logger.error("Scheduler provider '%s' failed to disconnect: %s", name, exc)

    # ------------------------------------------------------------------ #
    # Task / cron registration
    # ------------------------------------------------------------------ #

    def task(self, name: str, *, run_as: Optional[str] = None) -> Callable:
        """
        Decorator to register an async function as a named background task.

        The function receives (payload: dict) and should be async.

        run_as: who the task's Kirak calls run as. "system" for work no user owns (allowed only
        where a model's access lists system); "caller" for the user who enqueued the job, read
        again when it runs, so a role change or a closed account counts (enqueue then needs a
        signed-in caller); omitted, guest.

        Example:
            @kirak.scheduler.task("send_welcome_email", run_as="system")
            async def send_welcome_email(payload: dict) -> None:
                user_id = payload["user_id"]
                ...
        """
        _check_run_as(run_as, RUN_AS_VALUES)

        def decorator(func: Callable) -> Callable:
            self._registry[name] = func
            self._set_run_as(name, run_as)
            self.logger.debug("Task registered: %s -> %s", name, func.__name__)
            return func
        return decorator

    def cron(
        self,
        expression: str,
        *,
        name: Optional[str] = None,
        provider: Optional[str] = None,
        queue: Optional[str] = None,
        run_as: Optional[str] = None,
    ) -> Callable:
        """
        Decorator to register an async function as a cron job.

        The expression follows standard 5-field cron syntax:
            "* * * * *"      -- every minute
            "0 9 * * 1-5"    -- 09:00 UTC, Monday-Friday
            "*/15 * * * *"   -- every 15 minutes

        The function name (or explicit name=) is used as the task key and
        must be unique. The function receives (payload: dict) -- always {}.
        provider= picks the backend instance the job is enqueued on; omitted
        means default_provider.
        queue= picks the named queue the job is enqueued onto; omitted means
        default_queue.
        run_as="system" runs it as system (allowed only where a model's access lists
        system); omitted, guest. A cron has no caller, so "caller" is refused.

        Example:
            @kirak.scheduler.cron("0 9 * * 1-5", queue="emails")
            async def morning_digest(payload: dict) -> None:
                ...
        """
        from .cron import validate_expression
        validate_expression(expression)  # raises ValueError at registration time
        _check_run_as(run_as, (RUN_AS_SYSTEM,))
        if provider is not None and provider not in self._providers.names:
            raise ValueError(
                f"cron provider '{provider}' is not listed in kirak.json "
                f"(scheduler providers: {', '.join(self._providers.names) or 'none'})"
            )
        if queue is not None and queue not in self._consumed_queues():
            raise ValueError(
                f"cron queue '{queue}' is not listed in kirak.json "
                f"(scheduler queues: {', '.join(self._consumed_queues()) or 'none'})"
            )

        def decorator(func: Callable) -> Callable:
            task_name = name or func.__name__
            self._cron_registry[task_name] = (expression, func)
            self._cron_providers[task_name] = provider
            self._cron_queues[task_name] = queue
            # Also add to task registry so the worker can execute it
            self._registry[task_name] = func
            self._set_run_as(task_name, run_as)
            self.logger.debug(
                "Cron registered: %s -> %s (%s)", task_name, func.__name__, expression
            )
            return func
        return decorator

    def _set_run_as(self, task: str, run_as: Optional[str]) -> None:
        if run_as is None:
            self._run_as.pop(task, None)
        else:
            self._run_as[task] = run_as

    def run_as(self, task: str) -> Optional[str]:
        """Who a registered task runs as: "system", "caller", or None (guest)."""
        return self._run_as.get(task)

    async def _enqueued_by(self, task: str) -> Optional[Any]:
        """The user id recorded with a job of a run_as="caller" task: the signed-in caller
        enqueuing it. Raises CALLER_REQUIRED (400) for a guest or system."""
        if self._run_as.get(task) != RUN_AS_CALLER:
            return None
        from kirak.auth.operations.get_current_user import current_caller

        caller = await current_caller(self._auth)
        user_id = caller.get("user_id") or caller.get("id")
        if user_id is None or caller.get("role") in (GUEST_ROLE, SYSTEM_ROLE):
            raise KirakException(
                f"Task '{task}' runs as the user who enqueues it (run_as=\"caller\"): enqueue it as a "
                f"signed-in user, not as guest or system.",
                code="CALLER_REQUIRED", status_code=400,
            )
        return user_id

    def _warn_if_not_consumed(self, queue: str) -> None:
        """Enqueue is still allowed (another process may consume the queue), but a job
        on a queue no worker here reads waits until one runs, so say so once."""
        consumed = self._consumed_queues()
        if queue in consumed or queue in self._warned_queues:
            return
        self._warned_queues.add(queue)
        self.logger.warning(
            "Queue '%s' is not consumed by this app (consumed: %s). Jobs on it wait until a "
            "worker for that queue runs; add it to scheduler.queues in kirak.json to run them here.",
            queue, ", ".join(consumed),
        )

    # ------------------------------------------------------------------ #
    # Enqueue
    # ------------------------------------------------------------------ #

    async def enqueue(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Enqueue a job for background execution.

        Args:
            params: {
                "task": str (required) -- name of a registered task,
                "payload": dict (default {}) -- passed to the task function,
                "provider": str (optional) -- backend instance name; default_provider if omitted,
                "queue": str (default config.default_queue),
                "priority": int (default 0) -- higher = picked up first,
                "run_at": int (default now) -- unix epoch second for deferred execution,
                "max_retries": int (default config.max_retries),
                "_skip_registry_check": bool (default False) -- internal, used by the cron loop,
                "_announce": bool (default True) -- internal: False when the caller announces the
                    next-due time itself (tick mode)
            }

        Returns:
            create_success_response(data={"job_id": str, "provider": str, "task", "payload",
                "queue", "priority", "run_at", "max_retries"}) -- the values the job was
                stored with, after any before_enqueue hook.

        Raises:
            KirakException: SCHEDULER_NOT_STARTED (503), PROVIDER_NOT_CONFIGURED (400),
                TASK_NOT_REGISTERED (400), INVALID_PAYLOAD (400), QUEUE_BACKEND_ERROR (503).
        """
        task = params["task"]
        payload = params.get("payload")
        queue = params.get("queue")
        priority = params.get("priority", 0)
        run_at = params.get("run_at")
        max_retries = params.get("max_retries")
        skip_registry_check = params.get("_skip_registry_check", False)

        backend = self._get_backend(params.get("provider"))
        provider = params.get("provider") or self._providers.default

        if not skip_registry_check and task not in self._registry:
            raise KirakException(
                f"Task '{task}' is not registered. "
                f"Register it with @kirak.scheduler.task('{task}') before enqueuing.",
                code="TASK_NOT_REGISTERED",
                status_code=400,
            )

        enqueued_by = await self._enqueued_by(task)
        job = {
            "task": task,
            "payload": _without_reserved(payload),
            "queue": queue or self.config.default_queue,
            "priority": priority,
            "run_at": run_at if run_at is not None else int(time.time()),
            "max_retries": max_retries if max_retries is not None else self.config.max_retries,
            "provider": provider,
        }
        hook_payload = await self.run_hooks(
            "scheduler_jobs", "before_enqueue", create_success_response(data=dict(job)), {},
            propagate_errors=True,
        )
        hook_data = hook_payload.get("data") if isinstance(hook_payload, dict) else None
        if not isinstance(hook_data, dict):
            raise TypeError("A before_enqueue hook must return the envelope it received, or None")
        # The registry check and backend choice are already done: task and provider stay fixed.
        job = {**job, **hook_data, "task": task, "provider": provider}
        job["payload"] = _without_reserved(job["payload"])
        self._warn_if_not_consumed(job["queue"])
        stored = dict(job["payload"] or {})
        if enqueued_by is not None:
            # Set here, after the hooks, and stripped from what anyone sent: only Kirak records it.
            stored[ENQUEUED_BY_KEY] = enqueued_by

        try:
            stored = sign_job_payload(task, stored)
            job_id = await backend.enqueue(
                task=task,
                payload=stored,
                queue=job["queue"],
                priority=job["priority"],
                run_at=job["run_at"],
                max_attempts=job["max_retries"],
            )
        except ValueError as exc:
            # Raised by the payload secret-key blocklist before anything is stored.
            raise KirakException(str(exc), code="INVALID_PAYLOAD", status_code=400) from exc
        except KirakException:
            raise
        except Exception as exc:
            self.logger.error("Enqueue failed on provider '%s': %s", provider, exc, exc_info=True)
            raise KirakException(
                f"Failed to enqueue on scheduler provider '{provider}': {exc}",
                code="QUEUE_BACKEND_ERROR",
                status_code=503,
                details={"provider": provider},
            ) from exc

        result = create_success_response(data={**job, "job_id": job_id})
        result = await self.run_hooks("scheduler_jobs", "after_enqueue", result, {})

        self.logger.debug(
            "Job enqueued: id=%s task=%s provider=%s queue=%s run_at=%d",
            job_id, task, provider, job["queue"], job["run_at"],
        )
        if params.get("_announce", True) and self.config.mode == SCHEDULER_MODE_TICK:
            await self._announce_next_due()
        return result

    async def _announce_next_due(self) -> None:
        """Tick mode: an enqueue from code moves the host's clock as an HTTP write does. The
        job is already stored, so a failed hint is logged and never fails the enqueue."""
        try:
            next_due = await self.next_due()
        except Exception:
            self.logger.exception("Next-due hint not computed after an enqueue")
            return
        await self.notify_next_due(next_due)

    # ------------------------------------------------------------------ #
    # Router
    # ------------------------------------------------------------------ #

    def router(self) -> Any:
        from .router import get_router
        return get_router(self)
