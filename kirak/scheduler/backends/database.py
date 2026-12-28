# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Database queue backend -- default, zero additional dependencies.

Uses the existing database connection pool to safely claim jobs across multiple
concurrent workers: FOR UPDATE SKIP LOCKED on MySQL and PostgreSQL, the transaction's
database write lock on SQLite, and one UPDATE ... RETURNING on a database without
transactions (D1).

The scheduler_jobs table is managed by the Kirak migration system. Run
`kirak db migrate` to create it before starting the scheduler backend.

run_at is stored as Unix epoch seconds (BIGINT) so job scheduling is
completely timezone-agnostic regardless of DB or app server locale settings.
"""

import json
import logging
import re
import asyncio
from typing import Any, Callable, Dict, Optional

from kirak.core.exceptions import ConfigurationError
from kirak.core.database.exceptions import IntegrityError
from kirak.core.utils.db_conn import lacks_transactions
from kirak.core.utils.ids import uuid7

from .base import Job, QueueBackend

logger = logging.getLogger("scheduler.database")

DEFAULT_TABLE = "scheduler_jobs"
# A claim's lease runs past the job timeout, so a job the worker stops at its timeout is not
# handed to another worker while it is still finishing.
LEASE_MARGIN_SECONDS = 30
# Stored in error when a job's lease expired with no attempts left
LEASE_EXPIRED_ERROR = "lease_expired"


class DatabaseBackend(QueueBackend):
    """
    Job queue backed by the application's existing database.

    Killer feature: enqueue() can be called inside the same DB transaction
    as the business operation -- if the transaction rolls back, no phantom
    job is left behind. Redis/RabbitMQ cannot offer this guarantee.

    The job table is always "scheduler_jobs", the table of the scheduler_jobs model
    that the jobs and schedules routes use, and it lives in the application database,
    so this type needs no config and no secrets.
    """

    TYPE_NAME = "database"
    SUPPORTS_TICK = True

    def __init__(self, config: Dict[str, Any], scheduler: Any = None) -> None:
        super().__init__(config, scheduler)
        pool = getattr(scheduler, "db", None)
        if pool is None:
            raise ConfigurationError(
                "Scheduler 'database' provider requires a database pool. "
                "Ensure Kirak is connected before accessing kirak.scheduler.",
                config_key=f"scheduler.providers.{self.instance_name}",
            )
        self._pool = pool
        self._table = DEFAULT_TABLE
        self._dialect: Any = None
        self._skip_locked = True

    async def connect(self) -> None:
        """Detect dialect and verify the scheduler_jobs table exists."""
        self._dialect = self._pool.dialect
        dialect_name = self._dialect.name

        if dialect_name == "mysql":
            self._skip_locked = await self._detect_skip_locked()

        if not await self._table_exists():
            raise ConfigurationError(
                f"Scheduler table '{self._table}' does not exist. "
                "Run `kirak db makemigrations` and `kirak db migrate` to create it before starting the app.",
                config_key="scheduler",
            )

        logger.info(
            "DatabaseBackend connected; table=%s dialect=%s skip_locked=%s",
            self._table, dialect_name, self._skip_locked,
        )

    async def _detect_skip_locked(self) -> bool:
        """MariaDB only added SKIP LOCKED in 10.6; MySQL added it in 8.0.
        Older servers (stock MariaDB 10.3/10.5 ships with many distros/hosts)
        reject the syntax outright, so detect support once at connect time
        instead of failing every dequeue poll."""
        try:
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT VERSION() AS v")
                    row = await cur.fetchone()
            version = str(row["v"]) if row else ""
        except Exception:
            logger.warning("Could not detect MySQL/MariaDB version; disabling SKIP LOCKED")
            return False

        match = re.match(r"(\d+)\.(\d+)", version)
        if not match:
            return False
        ver = (int(match.group(1)), int(match.group(2)))
        if "MariaDB" in version:
            return ver >= (10, 6)
        return ver >= (8, 0)

    async def _table_exists(self) -> bool:
        try:
            async with self._pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(f"SELECT 1 FROM {self._table} LIMIT 1")
            return True
        except Exception:
            return False

    async def disconnect(self) -> None:
        # Pool lifecycle managed by Kirak core -- nothing to do here
        logger.debug("DatabaseBackend disconnect (pool managed by Kirak core)")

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
        payload_json = json.dumps(payload or {})
        ph = self._dialect.placeholder
        job_id = str(uuid7())
        query = (
            f"INSERT INTO {self._table} "
            f"(id, queue, task, payload, run_at, priority, max_attempts) "
            f"VALUES ({ph(0)}, {ph(1)}, {ph(2)}, {ph(3)}, {ph(4)}, {ph(5)}, {ph(6)})"
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (job_id, queue, task, payload_json, run_at, priority, max_attempts))
        return job_id

    async def dequeue(self, queue: str) -> Optional[Job]:
        """
        Atomically claim the next eligible job using FOR UPDATE SKIP LOCKED.

        This is safe for any number of concurrent workers -- each worker
        sees a different row, no duplicate processing.
        """
        ph = self._dialect.placeholder
        epoch_now = self._dialect.epoch_now()
        lock_clause = self._dialect.lock_rows(self._skip_locked)

        select_q = (
            f"SELECT id, queue, task, payload, attempts, max_attempts "
            f"FROM {self._table} "
            f"WHERE status = 'pending' AND queue = {ph(0)} AND run_at <= {epoch_now} "
            f"ORDER BY priority DESC, run_at ASC "
            f"LIMIT 1 "
            f"{lock_clause}"
        )

        update_q = (
            f"UPDATE {self._table} "
            f"SET status = 'running', started_at = CURRENT_TIMESTAMP, attempts = attempts + 1, "
            f"lease_until = {epoch_now} + {ph(0)} "
            f"WHERE id = {ph(1)}"
        )

        if lacks_transactions(self._dialect):
            row = await self._claim_in_one_statement(queue)
            if row is None:
                return None
            return self._job(row)

        async with self._pool.acquire() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(select_q, (queue,))
                    row = await cur.fetchone()
                    if row is None:
                        return None

                    await cur.execute(update_q, (self._lease_seconds(), row["id"]))

        # The row was read before the UPDATE counted this attempt
        return self._job({**row, "attempts": row["attempts"] + 1})

    async def _claim_in_one_statement(self, queue: str) -> Optional[Dict[str, Any]]:
        """Claim the next job without a transaction (D1): one UPDATE picks and claims it, and
        a worker that lost the race to the same row updates nothing (status is no longer
        'pending'). Returns the claimed row, attempts already counted."""
        ph = self._dialect.placeholder
        query = (
            f"UPDATE {self._table} "
            f"SET status = 'running', started_at = CURRENT_TIMESTAMP, attempts = attempts + 1, "
            f"lease_until = {self._dialect.epoch_now()} + {ph(0)} "
            f"WHERE id = (SELECT id FROM {self._table} "
            f"WHERE status = 'pending' AND queue = {ph(1)} AND run_at <= {self._dialect.epoch_now()} "
            f"ORDER BY priority DESC, run_at ASC LIMIT 1) "
            f"AND status = 'pending' "
            f"RETURNING id, queue, task, payload, attempts, max_attempts"
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (self._lease_seconds(), queue))
                return await cur.fetchone()

    def _lease_seconds(self) -> int:
        return int(self.scheduler.config.job_timeout) + LEASE_MARGIN_SECONDS

    @staticmethod
    def _job(row: Dict[str, Any]) -> Job:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload) if payload else {}

        return Job(
            id=row["id"],
            queue=row["queue"],
            task=row["task"],
            payload=payload,
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
        )

    async def ack(self, job_id: Any) -> None:
        ph = self._dialect.placeholder
        query = (
            f"UPDATE {self._table} "
            f"SET status = 'done', completed_at = CURRENT_TIMESTAMP, error = NULL "
            f"WHERE id = {ph(0)}"
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (job_id,))

    async def nack(self, job_id: Any, error: str, retry_at: Optional[int]) -> None:
        ph = self._dialect.placeholder
        if retry_at is not None:
            query = (
                f"UPDATE {self._table} "
                f"SET status = 'pending', run_at = {ph(0)}, error = {ph(1)} "
                f"WHERE id = {ph(2)}"
            )
            params = (retry_at, error[:4000], job_id)
        else:
            query = (
                f"UPDATE {self._table} "
                f"SET status = 'failed', completed_at = CURRENT_TIMESTAMP, error = {ph(0)} "
                f"WHERE id = {ph(1)}"
            )
            params = (error[:4000], job_id)

        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, params)

    async def next_run_at(self, queue: str) -> Optional[int]:
        """Earliest epoch second the queue needs a tick for: the oldest pending run_at, or the
        lease of a running job. Past values are returned as they are: that job is due now."""
        ph = self._dialect.placeholder
        query = (
            f"SELECT MIN(CASE WHEN status = 'pending' THEN run_at ELSE lease_until END) AS next_at "
            f"FROM {self._table} "
            f"WHERE queue = {ph(0)} AND (status = 'pending' OR (status = 'running' AND lease_until IS NOT NULL))"
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (queue,))
                row = await cur.fetchone()
        next_at = row["next_at"] if row else None
        return None if next_at is None else int(next_at)

    async def reset_stale(self, queue: str = "default") -> int:
        """Recover jobs whose lease expired: the worker running them died or was stopped.

        A job with attempts left goes back to pending and can be claimed again. A job that has
        used all its attempts fails with error LEASE_EXPIRED_ERROR. A live job holds its lease
        past its timeout, so another instance never resets it. One statement decides each row
        with CASE, so a tick pays one round trip for this step.
        """
        ph = self._dialect.placeholder
        epoch_now = self._dialect.epoch_now()
        out_of_attempts = "attempts >= max_attempts"
        query = (
            f"UPDATE {self._table} "
            f"SET status = CASE WHEN {out_of_attempts} THEN 'failed' ELSE 'pending' END, "
            f"completed_at = CASE WHEN {out_of_attempts} THEN CURRENT_TIMESTAMP ELSE completed_at END, "
            f"error = CASE WHEN {out_of_attempts} THEN {ph(0)} ELSE error END, "
            f"started_at = CASE WHEN {out_of_attempts} THEN started_at ELSE NULL END, "
            f"lease_until = CASE WHEN {out_of_attempts} THEN lease_until ELSE NULL END "
            f"WHERE status = 'running' AND queue = {ph(1)} "
            f"AND (lease_until IS NULL OR lease_until < {epoch_now})"
        )
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(query, (LEASE_EXPIRED_ERROR, queue))
                recovered = cur.rowcount
        if recovered:
            logger.warning("Recovered %d jobs whose lease expired (failed or reset), queue=%s", recovered, queue)
        return recovered

    async def start_consuming(self, queue: str, handler: Callable[[Job], Any]) -> None:
        """Poll loop -- runs until cancelled."""
        interval = self.scheduler.config.poll_interval
        while True:
            try:
                job = await self.dequeue(queue)
                if job is not None:
                    await handler(job)
                else:
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("DatabaseBackend poll error: %s", exc)
                await asyncio.sleep(interval)

    async def try_acquire_cron_lock(self, name: str, *, slot: int) -> bool:
        """
        Claim the firing of cron `name` for minute `slot` in the scheduler_cron_locks table.

        One row per cron; locked_until is the end of the last claimed minute. The claim is one
        atomic statement: insert the row, or move locked_until forward when it is at or before
        `slot`. Concurrent claims for the same slot cannot both win (the unique name constraint
        and the WHERE on the conflict update decide). MySQL keeps the two-step form, since its
        affected-row count does not tell an unchanged row from a missing one.

        Returns True if this instance claimed the slot, False otherwise.
        """
        locked_until = slot + 60
        ph = self._dialect.placeholder
        lock_table = "scheduler_cron_locks"

        async with self._pool.acquire() as conn:
            if self._dialect.name == "mysql":
                return await self._claim_cron_two_step(conn, name, slot, locked_until)
            upsert_q = (
                f"INSERT INTO {lock_table} (name, locked_until) VALUES ({ph(0)}, {ph(1)}) "
                f"ON CONFLICT (name) DO UPDATE SET locked_until = excluded.locked_until "
                f"WHERE {lock_table}.locked_until <= {ph(2)}"
            )
            async with conn.cursor() as cur:
                await cur.execute(upsert_q, (name, locked_until, slot))
                return cur.rowcount == 1

    async def _claim_cron_two_step(self, conn: Any, name: str, slot: int, locked_until: int) -> bool:
        ph = self._dialect.placeholder
        lock_table = "scheduler_cron_locks"
        update_q = (
            f"UPDATE {lock_table} SET locked_until = {ph(0)} "
            f"WHERE name = {ph(1)} AND locked_until <= {ph(2)}"
        )
        insert_q = (
            f"INSERT IGNORE INTO {lock_table} (name, locked_until) "
            f"VALUES ({ph(0)}, {ph(1)})"
        )
        async with conn.cursor() as cur:
            await cur.execute(update_q, (locked_until, name, slot))
            if cur.rowcount == 1:
                return True
        async with conn.cursor() as cur:
            try:
                await cur.execute(insert_q, (name, locked_until))
                return cur.rowcount == 1
            except IntegrityError:
                return False
