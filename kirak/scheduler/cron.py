# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Pure-Python cron expression parser -- no external dependencies.

Supports standard 5-field cron syntax:
    +----- minute        (0-59)
    | +----- hour         (0-23)
    | | +----- day-of-month (1-31)
    | | | +----- month       (1-12)
    | | | | +----- day-of-week (0-6, Sunday=0)
    | | | | |
    * * * * *

Supported field syntax:
    *       any value
    */n     every n units
    n       exact value
    n,m,p   list of values
    n-m     range (inclusive)
    n-m/s   range with step

Examples:
    "* * * * *"       -- every minute
    "0 9 * * 1-5"     -- 09:00 Mon-Fri
    "*/15 * * * *"    -- every 15 minutes
    "0 0 1 * *"       -- midnight on the 1st of each month
"""

import time
from datetime import datetime, timezone
from typing import List, Optional, Set

_HOUR = 60 * 60
_DAY = 24 * _HOUR


def _parse_field(field: str, min_val: int, max_val: int) -> Set[int]:
    """Expand a single cron field into a set of matching integers."""
    result: Set[int] = set()

    for part in field.split(","):
        if "/" in part:
            range_part, step_str = part.split("/", 1)
            step = int(step_str)
            if step < 1:
                raise ValueError(f"step must be 1 or more, got '{part}'")
            if range_part == "*":
                start, end = min_val, max_val
            elif "-" in range_part:
                start, end = (int(x) for x in range_part.split("-", 1))
            else:
                start = int(range_part)
                end = max_val
            result.update(range(start, end + 1, step))
        elif part == "*":
            result.update(range(min_val, max_val + 1))
        elif "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
            result.update(range(start, end + 1))
        else:
            result.add(int(part))

    return result


def _check_range(expr: str, name: str, values: Set[int], low: int, high: int) -> None:
    if not values:
        raise ValueError(f"Invalid cron expression '{expr}': {name} matches no value")
    outside = sorted(v for v in values if v < low or v > high)
    if outside:
        raise ValueError(
            f"Invalid cron expression '{expr}': {name} {outside[0]} is outside {low}-{high}"
        )


class CronExpression:
    """Parsed cron expression with a fast match() method."""

    def __init__(self, expr: str) -> None:
        self.expr = expr
        fields = expr.strip().split()
        if len(fields) != 5:
            raise ValueError(
                f"Invalid cron expression '{expr}': expected 5 fields "
                f"(minute hour day month weekday), got {len(fields)}"
            )
        self.minutes: Set[int] = _parse_field(fields[0], 0, 59)
        self.hours: Set[int] = _parse_field(fields[1], 0, 23)
        self.days: Set[int] = _parse_field(fields[2], 1, 31)
        self.months: Set[int] = _parse_field(fields[3], 1, 12)
        self.weekdays: Set[int] = _parse_field(fields[4], 0, 6)
        self.dom_is_star: bool = fields[2] == "*"
        self.dow_is_star: bool = fields[4] == "*"
        _check_range(expr, "minute", self.minutes, 0, 59)
        _check_range(expr, "hour", self.hours, 0, 23)
        _check_range(expr, "day of month", self.days, 1, 31)
        _check_range(expr, "month", self.months, 1, 12)
        # 7 is also Sunday, as in most cron implementations.
        _check_range(expr, "day of week", self.weekdays, 0, 7)

    def matches_date(self, dt: datetime) -> bool:
        """Return True if the day of dt matches, whatever its time."""
        dom_match = dt.day in self.days
        dow_match = dt.weekday() in {(d - 1) % 7 for d in self.weekdays}  # cron Sunday=0, Python Monday=0
        # POSIX: OR dom and dow when both are restricted (non-*); AND otherwise.
        if not self.dom_is_star and not self.dow_is_star:
            return dt.month in self.months and (dom_match or dow_match)
        return dt.month in self.months and dom_match and dow_match

    def matches(self, dt: datetime) -> bool:
        """Return True if the given datetime matches this expression."""
        return dt.minute in self.minutes and dt.hour in self.hours and self.matches_date(dt)


def next_run(expr: str, after: int) -> int:
    """
    Return the next Unix epoch second at which the cron expression fires.

    Args:
        expr: Standard 5-field cron expression string.
        after: Unix epoch second to search from (exclusive).

    Returns:
        Unix epoch second of the next matching minute boundary.

    Raises:
        ValueError: If the expression is invalid or no match found within 2 years.
    """
    cron = CronExpression(expr)

    # Start from the next whole minute after `after`
    candidate = after - (after % 60) + 60

    # Scan up to ~2 years (safety limit)
    limit = candidate + (366 * 24 * 60 * 60 * 2)

    # Skip whole days and hours that cannot match, so the scan is at most
    # ~731 days + 24 hours + 60 minutes steps instead of ~1M minutes.
    while candidate < limit:
        dt = datetime.fromtimestamp(candidate, tz=timezone.utc)
        if not cron.matches_date(dt):
            candidate += _DAY - candidate % _DAY
            continue
        if dt.hour not in cron.hours:
            candidate += _HOUR - candidate % _HOUR
            continue
        if dt.minute in cron.minutes:
            return candidate
        candidate += 60

    raise ValueError(f"No next run found for cron expression '{expr}' within 2 years")


def prev_run(expr: str, at: int) -> Optional[int]:
    """
    Return the last minute boundary at or before `at` at which the expression fires.

    This is the "slot" a cron firing claims, so every app instance names the same firing the
    same way whenever its own loop ticks. Returns None when nothing matched in the 2 years
    before `at`.
    """
    cron = CronExpression(expr)
    candidate = at - at % 60
    limit = candidate - (366 * 24 * 60 * 60 * 2)

    # Mirror image of next_run: step back over whole days and hours that cannot match.
    while candidate > limit:
        dt = datetime.fromtimestamp(candidate, tz=timezone.utc)
        if not cron.matches_date(dt):
            candidate -= candidate % _DAY + 60
            continue
        if dt.hour not in cron.hours:
            candidate -= candidate % _HOUR + 60
            continue
        if dt.minute in cron.minutes:
            return candidate
        candidate -= 60

    return None


def validate_expression(expr: str) -> None:
    """Raise ValueError if expr is invalid or would not fire within the next 2 years."""
    next_run(expr, int(time.time()))


# Firings examined for the shortest gap. Minute and hour cadences show their shortest gap within
# this window; a gap that only appears in a later month is not caught. A full year costs about a
# second for an hourly cron, too slow for a request.
MIN_GAP_SCAN_FIRINGS = 500


def shortest_gap(expr: str, after: int) -> int:
    """Shortest number of seconds between two firings of expr among its next MIN_GAP_SCAN_FIRINGS."""
    previous = next_run(expr, after)
    shortest = None
    for _ in range(MIN_GAP_SCAN_FIRINGS - 1):
        current = next_run(expr, previous)
        gap = current - previous
        shortest = gap if shortest is None else min(shortest, gap)
        previous = current
    return shortest


def check_min_interval(expr: str, min_seconds: int, after: int) -> None:
    """Raise ValueError if expr fires closer together than min_seconds (tick mode)."""
    gap = shortest_gap(expr, after)
    if gap < min_seconds:
        raise ValueError(
            f"'{expr}' fires {gap} s apart, below the minimum of {min_seconds} s"
        )


def is_due(expr: str, last_run: int, now: int) -> bool:
    """
    Return True if the cron expression should fire between last_run and now.

    Used by the cron loop to decide whether to enqueue a job.

    Args:
        expr: Cron expression string.
        last_run: Epoch second of the last time this cron fired (0 = never).
        now: Current epoch second.
    """
    try:
        nxt = next_run(expr, last_run)
        return nxt <= now
    except ValueError:
        return False
