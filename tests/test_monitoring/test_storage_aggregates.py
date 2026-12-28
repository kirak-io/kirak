# SPDX-License-Identifier: Apache-2.0
"""The SQL aggregation of the HTTP summary queries returns what the original Python
aggregation did (that code loaded every row of the window onto the event loop).

The reference functions below are the plain Python implementations, kept verbatim in
behaviour, run over the same rows."""

import bisect
import math
import random

import pytest

from kirak.monitoring.storage import (
    _LATENCY_BUCKET_EDGES_MS,
    _percentile,
    _resolve_route_label,
    _route_matches,
)

NOW = 1_000_000.0
WINDOW = 600

_ROUTES = [
    ("GET", "/{model_name}/fetch", ["products", "orders", "users"]),
    ("POST", "/{model_name}/create", ["products", "orders"]),
    ("GET", "/{model_name}/count", ["users"]),
    ("POST", "/auth/login", None),
    ("POST", "/webhook/stripe", None),
    ("GET", "/files/{file_id}", None),
]


def _rows(seed, n):
    rnd = random.Random(seed)
    rows = []
    for i in range(n):
        method, route, models = rnd.choice(_ROUTES)
        if models:
            path = route.replace("{model_name}", rnd.choice(models))
        elif "{file_id}" in route:
            path = f"/files/{rnd.randint(1, 50)}"
        else:
            path = route
        status = rnd.choice([200, 200, 200, 201, 404, 422, 500, 503])
        # Ties matter for percentiles: half the durations come from a small set.
        duration = rnd.choice([1.0, 5.0, 12.5, 100.0, 250.0]) if rnd.random() < 0.5 else rnd.uniform(0.1, 12000)
        # Spread over two windows, plus rows exactly on the edges.
        created = rnd.choice([NOW, NOW - WINDOW, NOW - 2 * WINDOW, rnd.uniform(NOW - 2 * WINDOW - 50, NOW)])
        rows.append({"request_id": f"r{i}", "method": method, "route": route, "path": path,
                     "status_code": status, "duration_ms": duration, "req_bytes": None,
                     "resp_bytes": None, "user_id": None, "created_at": created})
    return rows


# --- reference implementations ------------------------------------

def _ref_window_stats(rows, lo, hi, hi_inclusive=False):
    rows = [r for r in rows if r["created_at"] >= lo and (r["created_at"] <= hi if hi_inclusive else r["created_at"] < hi)]
    total = len(rows)
    if total == 0:
        return {"request_count": 0, "rps": 0.0, "error_rate": 0.0, "error_count": 0,
                "p50_duration_ms": 0.0, "p95_duration_ms": 0.0, "p99_duration_ms": 0.0}
    error_count = sum(1 for r in rows if r["status_code"] >= 500)
    durations = sorted(r["duration_ms"] for r in rows)
    return {"request_count": total, "rps": total / (hi - lo), "error_rate": error_count / total,
            "error_count": error_count, "p50_duration_ms": _percentile(durations, 0.50),
            "p95_duration_ms": _percentile(durations, 0.95), "p99_duration_ms": _percentile(durations, 0.99)}


def _ref_route_breakdown(rows, cutoff):
    groups = {}
    for r in (r for r in rows if r["created_at"] >= cutoff):
        key = (_resolve_route_label(r["route"], r["path"]), r["method"])
        g = groups.setdefault(key, {"error_count": 0, "durations": [], "last_seen": r["created_at"]})
        if r["status_code"] >= 500:
            g["error_count"] += 1
        g["durations"].append(r["duration_ms"])
        g["last_seen"] = max(g["last_seen"], r["created_at"])
    out = {}
    for (route, method), g in groups.items():
        d = sorted(g["durations"])
        out[(route, method)] = {"request_count": len(d), "error_count": g["error_count"],
                                "avg_duration_ms": sum(d) / len(d), "p95_duration_ms": _percentile(d, 0.95),
                                "p99_duration_ms": _percentile(d, 0.99), "last_seen": g["last_seen"]}
    return out


def _ref_timeseries(rows, window_seconds, bucket_seconds):
    cutoff = NOW - window_seconds
    count = math.ceil(window_seconds / bucket_seconds)
    durations = [[] for _ in range(count)]
    errors = [0] * count
    for r in (r for r in rows if r["created_at"] >= cutoff):
        i = min(max(int((r["created_at"] - cutoff) // bucket_seconds), 0), count - 1)
        durations[i].append(r["duration_ms"])
        errors[i] += r["status_code"] >= 500
    return [(len(d), (sum(d) / len(d)) if d else 0.0, errors[i]) for i, d in enumerate(durations)]


def _ref_histogram(rows, cutoff):
    counts = [0] * (len(_LATENCY_BUCKET_EDGES_MS) + 1)
    for r in (r for r in rows if r["created_at"] >= cutoff):
        counts[bisect.bisect_right(_LATENCY_BUCKET_EDGES_MS, r["duration_ms"])] += 1
    return counts


def _ref_evaluate(rows, metric, routes):
    rows = [r for r in rows if NOW - WINDOW <= r["created_at"] <= NOW]
    if routes:
        rows = [r for r in rows if _route_matches(_resolve_route_label(r["route"], r["path"]), routes)]
    n = len(rows)
    if metric == "request_rate":
        return n / WINDOW, n
    if metric == "5xx_count":
        return float(sum(1 for r in rows if r["status_code"] >= 500)), n
    if metric == "5xx_rate":
        return (sum(1 for r in rows if r["status_code"] >= 500) / n) if n else 0.0, n
    if metric == "4xx_rate":
        return (sum(1 for r in rows if 400 <= r["status_code"] <= 499) / n) if n else 0.0, n
    if n == 0:
        return None, 0
    return _percentile(sorted(r["duration_ms"] for r in rows), 0.95 if metric == "p95_latency" else 0.99), n


# --- tests ---------------------------------------------------------------------

@pytest.fixture(params=[1, 2, 3, 5, 20, 400], ids=lambda n: f"{n}rows")
async def seeded(request, tmp_path):
    from kirak.monitoring.storage import MonitoringStorage

    storage = MonitoringStorage(str(tmp_path / "metrics.db"))
    await storage.connect()
    rows = _rows(seed=request.param, n=request.param)
    await storage.insert_requests(rows)
    yield storage, rows
    await storage.close()


async def test_summary_matches(seeded):
    storage, rows = seeded
    got = await storage.get_summary(WINDOW, now=NOW)
    cur = _ref_window_stats(rows, NOW - WINDOW, NOW, hi_inclusive=True)
    prev = _ref_window_stats(rows, NOW - 2 * WINDOW, NOW - WINDOW)
    for key in ("request_count", "error_count", "p50_duration_ms", "p95_duration_ms", "p99_duration_ms"):
        assert got[key] == cur[key], key
    assert got["rps"] == pytest.approx(cur["rps"])
    assert got["error_rate"] == pytest.approx(cur["error_rate"])
    if prev["p95_duration_ms"] and cur["request_count"]:
        expected = (cur["p95_duration_ms"] - prev["p95_duration_ms"]) / prev["p95_duration_ms"] * 100
        assert got["p95_change_pct"] == pytest.approx(expected)


async def test_route_breakdown_matches(seeded):
    storage, rows = seeded
    got = {(r["route"], r["method"]): r for r in (await storage.get_route_breakdown(WINDOW, now=NOW))["routes"]}
    ref = _ref_route_breakdown(rows, NOW - WINDOW)
    assert got.keys() == ref.keys()
    for key, expected in ref.items():
        for field in ("request_count", "error_count", "p95_duration_ms", "p99_duration_ms", "last_seen"):
            assert got[key][field] == expected[field], (key, field)
        assert got[key]["avg_duration_ms"] == pytest.approx(expected["avg_duration_ms"])


async def test_route_breakdown_is_newest_first(seeded):
    storage, _ = seeded
    seen = [r["last_seen"] for r in (await storage.get_route_breakdown(WINDOW, now=NOW))["routes"]]
    assert seen == sorted(seen, reverse=True)


@pytest.mark.parametrize("bucket_seconds", [None, 7, 60, 600])
async def test_timeseries_matches(seeded, bucket_seconds):
    storage, rows = seeded
    got = await storage.get_timeseries(WINDOW, bucket_seconds=bucket_seconds, now=NOW)
    ref = _ref_timeseries(rows, WINDOW, got["bucket_seconds"])
    assert len(got["buckets"]) == len(ref)
    for bucket, (count, avg, errors) in zip(got["buckets"], ref):
        assert bucket["request_count"] == count
        assert bucket["error_count"] == errors
        assert bucket["avg_duration_ms"] == pytest.approx(avg)
        assert bucket["error_rate"] == pytest.approx((errors / count) if count else 0.0)


async def test_latency_histogram_matches(seeded):
    storage, rows = seeded
    got = await storage.get_latency_histogram(WINDOW, now=NOW)
    ref = _ref_histogram(rows, NOW - WINDOW)
    assert [b["count"] for b in got["buckets"]] == ref
    assert got["total_count"] == sum(ref)


@pytest.mark.parametrize("routes", [None, ["products"], ["/auth/login", "orders"], ["/files"], ["nothing"]])
@pytest.mark.parametrize("metric", ["request_rate", "5xx_count", "5xx_rate", "4xx_rate", "p95_latency", "p99_latency"])
async def test_evaluate_metric_matches(seeded, metric, routes):
    storage, rows = seeded
    got = await storage.evaluate_metric(metric, WINDOW, routes=routes, now=NOW)
    value, sample_count = _ref_evaluate(rows, metric, routes)
    assert got["sample_count"] == sample_count
    assert got["value"] == (value if value is None else pytest.approx(value))


async def test_trace_lookup_uses_an_index(tmp_path):
    """get_trace looked http_requests up by request_id with no index: a full table scan."""
    from kirak.monitoring.storage import MonitoringStorage

    storage = MonitoringStorage(str(tmp_path / "metrics.db"))
    await storage.connect()
    try:
        plan = await storage._fetch_all(
            "EXPLAIN QUERY PLAN SELECT * FROM http_requests WHERE request_id = ?", ("r1",))
        assert any("USING INDEX" in str(row.get("detail", "")) for row in plan), plan
    finally:
        await storage.close()
