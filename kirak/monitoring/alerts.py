# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Alert-rule evaluation for kirak.monitoring.

Pure computation, no storage of its own -- Studio owns alert rule
definitions and firing state (docs/Kirak Monitoring Alerts Design.md
section 4); this module only answers "is this check breaching right now"
against the existing monitoring SQLite data (section 3.1).
"""

import time
from typing import Any, Dict, List, Optional

_SUPPORTED_METRICS = {
    "5xx_rate", "4xx_rate", "p95_latency", "p99_latency",
    "request_rate", "5xx_count", "health",
    "ai_cost_rate", "ai_error_rate", "ai_token_rate",
}

_AI_METRIC_PREFIX = "ai_"

_OPS = {
    "gt": lambda value, threshold: value > threshold,
    "lt": lambda value, threshold: value < threshold,
}


class InvalidCheck(ValueError):
    """A check in the batch is missing a required field or names an
    unsupported metric/op -- the whole request is rejected (422) rather
    than silently dropping or partially answering a malformed batch."""


def _is_number(value: Any) -> bool:
    # bool is an int subclass: true / false must not pass as 1 / 0.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_check(check: Any) -> None:
    if not isinstance(check, dict):
        raise InvalidCheck("each check must be an object")
    metric = check.get("metric")
    if metric not in _SUPPORTED_METRICS:
        raise InvalidCheck(f"unsupported metric: {metric!r}")
    if not check.get("id"):
        raise InvalidCheck("each check requires a non-empty 'id'")
    if metric == "health":
        return
    check_id = check.get("id")
    if check.get("op") not in _OPS:
        raise InvalidCheck(f"check {check_id!r}: 'op' must be 'gt' or 'lt'")
    if check.get("value") is None:
        raise InvalidCheck(f"check {check_id!r}: 'value' is required")
    if not _is_number(check["value"]):
        raise InvalidCheck(f"check {check_id!r}: 'value' must be a number")
    if not check.get("window_seconds"):
        raise InvalidCheck(f"check {check_id!r}: 'window_seconds' is required")
    if not _is_number(check["window_seconds"]) or check["window_seconds"] <= 0:
        raise InvalidCheck(f"check {check_id!r}: 'window_seconds' must be a positive number")
    routes = check.get("routes")
    if routes is not None and (
        not isinstance(routes, list) or not all(isinstance(r, str) for r in routes)
    ):
        raise InvalidCheck(f"check {check_id!r}: 'routes' must be a list of strings")


async def _evaluate_one(storage, check: Dict[str, Any], now: float) -> Dict[str, Any]:
    check_id = check["id"]

    if check["metric"] == "health":
        # Liveness only -- no windowed query, matches /monitoring/health's
        # own sqlite_reachable check (router.py).
        reachable = storage.is_current() and await storage.ping()
        return {"id": check_id, "breaching": not reachable, "value": None, "sample_count": None}

    if check["metric"].startswith(_AI_METRIC_PREFIX):
        agg = await storage.evaluate_ai_metric(check["metric"], check["window_seconds"], now=now)
    else:
        agg = await storage.evaluate_metric(
            check["metric"],
            check["window_seconds"],
            routes=check.get("routes"),
            now=now,
        )
    value = agg["value"]
    breaching = value is not None and _OPS[check["op"]](value, check["value"])
    return {
        "id": check_id,
        "breaching": breaching,
        "value": value,
        "sample_count": agg["sample_count"],
    }


async def evaluate_checks(storage, checks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Evaluate a batch of alert-rule checks against one storage instance.
    Raises InvalidCheck (caller maps to 422) if any check is malformed --
    validated up front so a bad check fails the whole batch loudly instead
    of silently degrading part of the response."""
    for check in checks:
        _validate_check(check)

    now = time.time()
    return [await _evaluate_one(storage, check, now) for check in checks]
