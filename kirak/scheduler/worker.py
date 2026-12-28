# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Async worker -- concurrent asyncio tasks:

  1. one job loop (or consume loop) per configured backend and consumed queue;
     each backend has its own concurrency limit, shared by its queues --
     executes registered task functions
  2. one cron_loop -- checks registered cron expressions every 60 s, enqueues
     when due

Both loops run inside the FastAPI lifespan (same process, same event loop).
No separate process or container required for simple deployments.
"""

import asyncio
import json
import logging
import math
import time
import traceback
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple, Callable

from kirak.core.context import as_system, user_context
from kirak.core.manifest import SCHEDULER_MODE_TICK

from .backends.base import Job, check_tick_support
from .scheduler import (
    ENQUEUED_BY_KEY, RUN_AS_CALLER, RUN_AS_SYSTEM, verified_job_payload, verified_schedule_payload,
)

if TYPE_CHECKING:
    from .scheduler import SchedulerModule

logger = logging.getLogger("scheduler.worker")

# How often each polled backend is checked for jobs orphaned by a crashed worker
STALE_CHECK_INTERVAL = 60


class ForgedJobError(Exception):
    """A stored job whose signature does not match: not enqueued by this app."""


async def _identity(scheduler: Any, task: str, enqueued_by: Any) -> Any:
    """The context the task runs in (task / cron run_as=): system, the user who enqueued the job
    (read now; a missing, closed or deactivated account fails the job), or guest."""
    run_as = scheduler.run_as(task)
    if run_as == RUN_AS_SYSTEM:
        return as_system()
    if run_as == RUN_AS_CALLER:
        if enqueued_by is None:
            raise LookupError(f"Job of task '{task}' has no recorded caller (run_as=\"caller\")")
        from kirak.auth.operations.get_current_user import caller_for_user
        return user_context(await caller_for_user(scheduler._auth, enqueued_by))
    return nullcontext()


class Worker:
    """
    Manages the job and cron background tasks for a SchedulerModule.

    Lifecycle:
        await worker.start()   # called in FastAPI lifespan startup
        await worker.stop()    # called in FastAPI lifespan shutdown
    """

    def __init__(self, scheduler: "SchedulerModule") -> None:
        self._scheduler = scheduler
        self._tasks: list = []
        # One concurrency limit per backend so a slow backend cannot starve the others.
        self._semaphores: Dict[str, asyncio.Semaphore] = {}
        # Counters reset on each worker start; logged periodically and on stop.
        self._jobs_succeeded: int = 0
        self._jobs_failed: int = 0
        self._jobs_retried: int = 0
        self._stats_logged_at: float = 0.0
        self._STATS_INTERVAL: float = 300.0  # log aggregate stats every 5 minutes

    async def start(self) -> None:
        scheduler = self._scheduler
        config = scheduler.config
        queue = config.default_queue
        queues = scheduler._consumed_queues()
        if config.mode == SCHEDULER_MODE_TICK:
            self._check_tick_support()

        self._jobs_succeeded = 0
        self._jobs_failed = 0
        self._jobs_retried = 0
        self._stats_logged_at = time.time()

        for name in scheduler._backends:
            # The concurrency limit is per backend, shared by all of its queues
            self._semaphores[name] = asyncio.Semaphore(config.concurrency)
        await self._reset_stale_all(queues)

        if config.mode == SCHEDULER_MODE_TICK:
            logger.info("Scheduler worker started in tick mode: no background loops, run_once drives it")
            return

        for name, backend in scheduler._backends.items():
            for consumed in queues:
                if backend.is_push_based:
                    # Push-based backends (e.g. RabbitMQ) deliver messages via a callback.
                    # We hand _run_job to start_consuming() -- the backend calls it
                    # for each message without polling.
                    task = asyncio.create_task(
                        backend.start_consuming(consumed, self._handler_for(name, backend)),
                        name=f"kirak-scheduler-consume-loop-{name}-{consumed}",
                    )
                else:
                    # Poll-based backends (Database, Redis) -- Worker owns the poll loop.
                    task = asyncio.create_task(
                        self._job_loop(name, backend, consumed),
                        name=f"kirak-scheduler-job-loop-{name}-{consumed}",
                    )
                self._tasks.append(task)

            if not backend.is_push_based:
                # Push-based brokers requeue unacknowledged messages themselves.
                self._tasks.append(asyncio.create_task(
                    self._stale_loop(name, backend, queues),
                    name=f"kirak-scheduler-stale-loop-{name}",
                ))

        # Start cron loop -- code-registered crons, or DB-defined schedules
        # (scheduler_jobs rows with cron_expression set) which only the database
        # provider can hold.
        if scheduler._cron_registry or scheduler._database_backend() is not None:
            cron_task = asyncio.create_task(
                self._cron_loop(queue), name="kirak-scheduler-cron-loop"
            )
            self._tasks.append(cron_task)

        logger.info(
            "Scheduler worker started: providers=%s queues=%s concurrency=%d (per provider)",
            ", ".join(scheduler._backends),
            ", ".join(queues),
            config.concurrency,
        )

    def _handler_for(self, name: str, backend: Any) -> Callable:
        async def handle(job: Job) -> None:
            await self._run_job(name, backend, job)
        return handle

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info(
            "Scheduler worker stopped: succeeded=%d failed=%d retried=%d",
            self._jobs_succeeded, self._jobs_failed, self._jobs_retried,
        )

    # ------------------------------------------------------------------ #
    # Job loop
    # ------------------------------------------------------------------ #

    def _maybe_log_stats(self) -> None:
        now = time.time()
        if now - self._stats_logged_at >= self._STATS_INTERVAL:
            logger.info(
                "Scheduler stats: succeeded=%d failed=%d retried=%d",
                self._jobs_succeeded, self._jobs_failed, self._jobs_retried,
            )
            self._stats_logged_at = now

    async def _job_loop(self, name: str, backend: Any, queue: str) -> None:
        """Continuously poll one backend and dispatch jobs with bounded concurrency."""
        interval = self._scheduler.config.poll_interval

        while True:
            try:
                job = await backend.dequeue(queue)
                if job is not None:
                    # Acquire semaphore slot; run job concurrently up to config.concurrency
                    await self._semaphores[name].acquire()
                    asyncio.create_task(self._run_job(name, backend, job))
                else:
                    self._maybe_log_stats()
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Job loop error (provider=%s): %s", name, exc)
                await asyncio.sleep(interval)

    async def _stale_loop(self, name: str, backend: Any, queues: list) -> None:
        """Periodically reset jobs a crashed worker left in 'running' (startup ran the first pass)."""
        while True:
            try:
                await asyncio.sleep(STALE_CHECK_INTERVAL)
                for queue in queues:
                    await backend.reset_stale(queue)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Stale job check failed (provider=%s): %s", name, exc)

    async def _run_job(self, name: str, backend: Any, job: Job) -> None:
        """Execute a single job, then ack or nack it on the backend that delivered it."""
        scheduler = self._scheduler
        config = scheduler.config

        try:
            func = scheduler._registry.get(job.task)
            if func is None:
                raise LookupError(f"Task '{job.task}' is not registered in this worker")

            stored = verified_job_payload(job.task, job.payload)
            if stored is None:
                raise ForgedJobError(
                    f"Job {job.id} of task '{job.task}' has no valid signature: it was not enqueued by "
                    f"this app (or KIRAK_AUTH_JWT_SECRET_KEY changed since). Refused, not retried."
                )
            enqueued_by = stored.pop(ENQUEUED_BY_KEY, None)
            identity = await _identity(scheduler, job.task, enqueued_by)

            # Run before_job hook -- capture return value so mutations reach the task.
            payload = await scheduler.run_hooks("scheduler_jobs", "before_job", stored, {})

            limit = backend.job_time_limit(config.job_timeout)
            try:
                with identity:
                    await asyncio.wait_for(func(payload), timeout=limit)
            except asyncio.TimeoutError:
                if limit < config.job_timeout:
                    raise TimeoutError(
                        f"Task '{job.task}' exceeded {limit}s, the time limit of provider '{name}' "
                        f"(below job_timeout: see its consumer_timeout)"
                    ) from None
                raise TimeoutError(f"Task '{job.task}' exceeded job_timeout ({config.job_timeout}s)") from None

            await backend.ack(job.id)

            # Run after_job hook with the same (possibly mutated) payload.
            await scheduler.run_hooks("scheduler_jobs", "after_job", payload, {})

            self._jobs_succeeded += 1
            logger.debug("Job done: id=%s task=%s provider=%s", job.id, job.task, name)

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            error_text = traceback.format_exc()
            self._jobs_failed += 1
            logger.error("Job failed: id=%s task=%s provider=%s error=%s", job.id, job.task, name, exc)

            # Run on_job_failure hook
            job_dict = {slot: getattr(job, slot, None) for slot in job.__slots__}
            job_dict["provider"] = name
            await scheduler.run_hooks("scheduler_jobs", "on_job_failure", {"job": job_dict, "error": str(exc)}, {})

            if job.attempts < job.max_attempts and not isinstance(exc, ForgedJobError):
                self._jobs_retried += 1
                backoff = config.retry_backoff * job.attempts
                retry_at = math.ceil(time.time()) + backoff
                logger.info(
                    "Scheduling retry: id=%s provider=%s attempt=%d/%d retry_in=%ds",
                    job.id, name, job.attempts, job.max_attempts, backoff,
                )
                await backend.nack(job.id, error_text, retry_at)
            else:
                logger.warning(
                    "Job permanently failed after %d attempts: id=%s task=%s provider=%s",
                    job.attempts, job.id, job.task, name,
                )
                await backend.nack(job.id, error_text, None)

        finally:
            if not backend.is_push_based:
                self._semaphores[name].release()

    # ------------------------------------------------------------------ #
    # Cron loop
    # ------------------------------------------------------------------ #

    async def _cron_loop(self, queue: str) -> None:
        """Every 60 s, check registered crons and enqueue jobs that are due."""
        scheduler = self._scheduler
        # The last slot (minute fired) handled per cron; minutes before startup are not caught up.
        last_fired: Dict[str, int] = {name: int(time.time()) for name in scheduler._cron_registry}

        while True:
            try:
                await asyncio.sleep(60)
                now = int(time.time())

                await self.fire_due_crons(now, last_fired)

                if scheduler._database_backend() is not None:
                    await self._check_db_schedules(queue, now)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Cron loop error: %s", exc)

    async def fire_due_crons(self, now: int, last_fired: Dict[str, int]) -> None:
        """Enqueue each registered cron whose latest slot has not fired yet. last_fired holds the
        slots this process already handled; tick mode passes an empty one, so the DB cron lock
        alone decides, which is safe across a cold start and across concurrent ticks."""
        from .cron import prev_run

        scheduler = self._scheduler
        for name, (expr, _func) in scheduler._cron_registry.items():
            slot = prev_run(expr, now)
            if slot is None or slot <= last_fired.get(name, 0):
                continue
            # Handled either way: by this instance, or by the one holding the claim.
            last_fired[name] = slot
            # A cron fires on the backend it was registered with (the
            # default provider when it named none) and is claimed there,
            # once per slot, by whichever app instance ticks first.
            provider = scheduler._cron_providers.get(name) or scheduler._providers.default
            backend = scheduler._get_backend(provider)
            if not await backend.try_acquire_cron_lock(name, slot=slot):
                logger.debug("Cron claimed by another instance: name=%s slot=%s", name, slot)
                continue
            cron_queue = scheduler._cron_queues.get(name) or scheduler.config.default_queue
            await scheduler.enqueue({
                "task": name,
                "payload": {},
                "queue": cron_queue,
                "provider": provider,
                "_skip_registry_check": True,
                "_announce": False,
            })
            logger.debug("Cron enqueued: name=%s expr=%s queue=%s", name, expr, cron_queue)

    async def run_once(self, budget_s: float) -> Optional[int]:
        """Tick mode: one pass of the scheduler's work. budget_s is the time for starting and
        running jobs; the housekeeping before them (stale-job reset, cron firing, schedule check)
        runs first and is not counted, so a slow database cannot leave no time for a job.
        Returns the earliest epoch second anything is due, or None when nothing is scheduled."""
        self._check_tick_support()
        scheduler = self._scheduler
        queues = scheduler._consumed_queues()
        now = int(time.time())

        await self._reset_stale_all(queues)
        await self.fire_due_crons(now, {})
        if scheduler._database_backend() is not None:
            await self._check_db_schedules(scheduler.config.default_queue, now)
        await self._drain(queues, time.monotonic() + budget_s)
        return await self.next_due(now)

    async def next_due(self, now: int) -> Optional[int]:
        """Earliest epoch second anything is due: a code cron slot, a DB schedule, a pending
        run_at, or the lease of a running job. None when nothing is scheduled."""
        from .cron import next_run

        scheduler = self._scheduler
        queues = scheduler._consumed_queues()
        candidates = [next_run(expr, now) for expr, _func in scheduler._cron_registry.values()]
        for backend in scheduler._backends.values():
            for queue in queues:
                candidates.append(await backend.next_run_at(queue))
        candidates.extend(await self._next_schedule_times(now))
        due = [at for at in candidates if at is not None]
        return min(due) if due else None

    def _check_tick_support(self) -> None:
        for name, backend in self._scheduler._backends.items():
            check_tick_support(name, backend)

    async def _drain(self, queues: list, deadline: float) -> None:
        """Run pending jobs while the budget can hold a whole job: a job starts only if its time
        limit fits in what is left, so none is cut off by the end of the tick."""
        scheduler = self._scheduler
        cap = scheduler.config.max_jobs_per_tick
        started = 0
        for name, backend in scheduler._backends.items():
            limit = backend.job_time_limit(scheduler.config.job_timeout)
            for queue in queues:
                while deadline - time.monotonic() >= limit:
                    if cap is not None and started >= cap:
                        return
                    job = await backend.dequeue(queue)
                    if job is None:
                        break
                    started += 1
                    await self._semaphores[name].acquire()
                    await self._run_job(name, backend, job)

    async def _reset_stale_all(self, queues: list) -> None:
        """Put back jobs a crashed process left in 'running'."""
        for backend in self._scheduler._backends.values():
            for queue in queues:
                await backend.reset_stale(queue)

    async def _next_schedule_times(self, now: int) -> list:
        """Next due time of each DB-defined schedule, empty when there is no database provider."""
        from .cron import next_run
        from kirak.core.context import as_system, set_request_context

        scheduler = self._scheduler
        if scheduler._kirak_instance is None or scheduler._database_backend() is None:
            return []
        set_request_context(None)
        with as_system():
            rows = await self._fetch_schedules()
        return [next_run(row["cron_expression"], now) for row in rows]

    async def _fetch_schedules(self) -> list:
        """The DB-defined schedules (scheduler_jobs rows with cron_expression set) that are active."""
        result = await self._scheduler._kirak_instance.fetch("scheduler_jobs", {
            "cron_expression__is_not_null": 1,
            "status": "scheduled",
        }, limit=500)
        return result.get("data") or []

    async def _check_db_schedules(self, queue: str, now: int) -> None:
        """DB-defined schedules -- scheduler_jobs rows with cron_expression set,
        created via /scheduler/schedules (see docs/modules/scheduler.md,
        "Dynamic Schedules"). Independent of _cron_registry so this
        also runs for a project with zero code-registered crons but at
        least one DB-defined schedule.

        Due-ness is recomputed live from (cron_expression, last_run) the same
        way the in-memory path above does it -- no "next run" is ever
        precomputed or stored.
        """
        from .cron import prev_run
        from kirak.core.context import as_system, set_request_context

        scheduler = self._scheduler
        kirak_instance = scheduler._kirak_instance
        db_backend = scheduler._database_backend()
        if kirak_instance is None or db_backend is None:
            return

        set_request_context(None)
        # No caller: the poll reads and updates every due schedule as system, scoped to the poll.
        with as_system():
            try:
                rows = await self._fetch_schedules()
            except Exception as exc:
                logger.error("DB schedule poll failed: %s", exc)
                return

            for row in rows:
                expr = row.get("cron_expression")
                slot = prev_run(expr, now) if expr else None
                if slot is None or slot <= (row.get("last_run") or 0):
                    continue

                # Same per-slot claim as code-registered crons, keyed
                # by the definition row's id instead of a registry name.
                if not await db_backend.try_acquire_cron_lock(f"schedule:{row['id']}", slot=slot):
                    logger.debug("Schedule lock held by another instance: id=%s", row["id"])
                    continue

                payload = row.get("payload") or {}
                if isinstance(payload, str):
                    payload = json.loads(payload) if payload else {}
                payload = verified_schedule_payload(expr, row.get("queue"), payload)
                if payload is None:
                    logger.error("Schedule id=%s failed its signature check and is not fired", row["id"])
                    continue

                try:
                    # Always the database provider: the job row id is what links this run
                    # back to its schedule below, and only that backend keeps job rows.
                    schedule_queue = row.get("queue") or queue
                    result = await scheduler.enqueue({
                        "task": "api_call", "payload": payload, "queue": schedule_queue,
                        "provider": scheduler._database_provider_name(), "_skip_registry_check": True,
                        "_announce": False,
                    })
                    job_id = result["data"]["job_id"]
                    await kirak_instance.update("scheduler_jobs", {"id": job_id}, {"schedule_id": row["id"]})
                    await kirak_instance.update("scheduler_jobs", {"id": row["id"]}, {"last_run": now})
                    logger.debug("DB schedule enqueued: id=%s expr=%s", row["id"], expr)
                except Exception as exc:
                    logger.error("DB schedule enqueue failed: id=%s error=%s", row["id"], exc)
