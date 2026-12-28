# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
DB-backed rate limiter.

Requires the following table to exist (create during migration/setup):

    CREATE TABLE kirak_rate_limits (
        key          VARCHAR(255) PRIMARY KEY,
        count        INT NOT NULL DEFAULT 1,
        window_start TIMESTAMP NOT NULL
    );

The RateLimiter class is intentionally designed behind a minimal interface so the
Redis backend (kirak[redis]) is a drop-in replacement without caller changes.
"""

import calendar
from datetime import datetime, timezone, timedelta
from typing import Tuple


class RateLimitExceeded(Exception):
    """Raised by RateLimiter.check() when the caller has exceeded the allowed request rate."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"Rate limit exceeded. Retry after {retry_after} seconds.")


class RateLimiter:
    """
    Fixed-window DB-backed rate limiter.

    Each unique `key` gets an independent counter. The counter resets automatically
    after `window_seconds` have elapsed since the first request in the window.

    Usage:
        limiter = RateLimiter(db_pool, max_requests=5, window_seconds=60)
        remaining, reset_ts = await limiter.check("login:ip:1.2.3.4")
    """

    def __init__(self, db_pool, max_requests: int, window_seconds: int) -> None:
        self._db = db_pool
        self.max_requests = max_requests
        self.window_seconds = window_seconds

    async def check(self, key: str, record: bool = True) -> Tuple[int, int]:
        """
        Check and increment the rate limit counter for key.

        With record=False the request is only checked: the counter is read, and the answer
        is the one a counted request would get. Used for a lock that only failed attempts feed.

        Returns:
            (remaining, reset_unix_ts) -- requests left in window, window reset time.

        Raises:
            RateLimitExceeded: if the request count for key exceeds max_requests
                               within the current window.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC
        window_age = timedelta(seconds=self.window_seconds)

        # One atomic statement counts the request: no transaction, no row lock held
        # between a read and a write. A refused request is counted too; the window
        # still resets window_seconds after its first request.
        async with self._db.acquire() as conn:
            async with conn.cursor() as cur:
                if record:
                    row = await self._count_request(cur, key, now, now - window_age)
                else:
                    row = await self._read_request(cur, key, now, now - window_age)

        # A read answers for the request it would be: one more than the counter holds.
        count = row["count"] if record else row["count"] + 1
        window_end = _normalise_dt(row["window_start"]) + window_age
        if count > self.max_requests:
            retry_after = max(1, int((window_end - now).total_seconds()))
            raise RateLimitExceeded(retry_after=retry_after)
        return self.max_requests - count, _utc_ts(window_end)

    async def reset(self, key: str) -> None:
        """Forget key's window: the next check() starts a new one."""
        dialect = self._db.dialect
        async with self._db.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"DELETE FROM kirak_rate_limits WHERE {dialect.quote_identifier('key')} = {dialect.placeholder(0)}",
                    (key,),
                )

    async def _read_request(self, cur, key: str, now: datetime, cutoff: datetime) -> dict:
        """The count and window_start of key's current window, without counting a request.
        A missing or expired window reads as empty, starting now."""
        dialect = self._db.dialect
        await cur.execute(
            f"SELECT count, window_start FROM kirak_rate_limits"
            f" WHERE {dialect.quote_identifier('key')} = {dialect.placeholder(0)}",
            (key,),
        )
        row = await cur.fetchone()
        if row is None or _normalise_dt(row["window_start"]) <= cutoff:
            return {"count": 0, "window_start": now}
        return row

    async def _count_request(self, cur, key: str, now: datetime, cutoff: datetime) -> dict:
        """Add the request to key's window (a new window when the last one started at or
        before cutoff) and return the row's count and window_start."""
        dialect = self._db.dialect
        key_col = dialect.quote_identifier("key")
        expired = f"kirak_rate_limits.window_start <= {dialect.placeholder(2)}"

        if dialect.supports_returning:
            # PostgreSQL and SQLite: numbered placeholders can be reused.
            await cur.execute(
                f"INSERT INTO kirak_rate_limits ({key_col}, count, window_start)"
                f" VALUES ({dialect.placeholder(0)}, 1, {dialect.placeholder(1)})"
                f" ON CONFLICT ({key_col}) DO UPDATE SET"
                f" count = CASE WHEN {expired} THEN 1 ELSE kirak_rate_limits.count + 1 END,"
                f" window_start = CASE WHEN {expired} THEN {dialect.placeholder(1)}"
                f" ELSE kirak_rate_limits.window_start END"
                f" RETURNING count, window_start",
                (key, now, cutoff),
            )
            return await cur.fetchone()

        # MySQL: no RETURNING, so the row is read back. Assignments apply left to right
        # and later ones see the new values, so count must come before window_start.
        await cur.execute(
            f"INSERT INTO kirak_rate_limits ({key_col}, count, window_start) VALUES (%s, 1, %s)"
            f" ON DUPLICATE KEY UPDATE"
            f" count = IF(window_start <= %s, 1, count + 1),"
            f" window_start = IF(window_start <= %s, %s, window_start)",
            (key, now, cutoff, cutoff, now),
        )
        await cur.execute(
            f"SELECT count, window_start FROM kirak_rate_limits WHERE {key_col} = %s", (key,))
        return await cur.fetchone()


def _normalise_dt(dt) -> datetime:
    """Strip timezone info from a datetime, normalising to naive UTC. SQLite returns a
    RETURNING column without its declared type, so the timestamp arrives as text."""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _utc_ts(dt: datetime) -> int:
    """Return a Unix timestamp for a naive-UTC datetime."""
    return calendar.timegm(dt.timetuple())
