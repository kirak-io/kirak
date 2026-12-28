# SPDX-License-Identifier: Apache-2.0
"""mcp_calls in the monitoring store: one row per MCP tools/call (kirak/mcp/server.py)."""
import pytest


@pytest.fixture
async def storage(tmp_path):
    from kirak.monitoring.storage import MonitoringStorage

    s = MonitoringStorage(str(tmp_path / "metrics.db"))
    await s.connect()
    yield s
    await s.close()


def _call(**overrides):
    row = {
        "server": "support", "tool": "orders_fetch", "kind": "operation", "ref": "orders.fetch",
        "user_id": "7", "status": "ok", "error_code": None, "confirmation": "not_needed",
        "duration_ms": 10.0, "created_at": 990.0, "client_id": None,
    }
    row.update(overrides)
    return row


async def test_summary_per_server_and_tool(storage):
    await storage.insert_mcp_calls([
        _call(duration_ms=10.0), _call(duration_ms=30.0), _call(status="error", error_code="PERMISSION_DENIED"),
        _call(tool="orders_create", status="asked", confirmation="asked"),
        _call(server="admin", tool="wipe", created_at=100.0),  # outside the window
    ])
    summary = await storage.get_mcp_summary(window_seconds=60, now=1000.0)
    assert [(t["server"], t["tool"], t["call_count"]) for t in summary["tools"]] == [
        ("support", "orders_fetch", 3), ("support", "orders_create", 1)]
    fetch = summary["tools"][0]
    assert fetch["error_count"] == 1 and fetch["confirmation_asked_count"] == 0
    assert fetch["avg_duration_ms"] == pytest.approx(50.0 / 3)
    assert summary["tools"][1]["confirmation_asked_count"] == 1


async def test_recent_calls_newest_first_and_filtered(storage):
    await storage.insert_mcp_calls([
        _call(created_at=991.0), _call(status="error", created_at=995.0), _call(server="admin", created_at=999.0),
    ])
    recent = await storage.get_mcp_recent_calls(window_seconds=60, limit=10, now=1000.0)
    assert [c["created_at"] for c in recent["calls"]] == [999.0, 995.0, 991.0]
    errors = await storage.get_mcp_recent_calls(window_seconds=60, limit=10, server="support", status="error", now=1000.0)
    assert [c["created_at"] for c in errors["calls"]] == [995.0]


async def test_swept_by_retention(storage):
    await storage.insert_mcp_calls([_call(created_at=1.0), _call(created_at=100.0)])
    await storage.delete_older_than(50.0)
    assert len(await storage._fetch_all("SELECT * FROM mcp_calls")) == 1


def _module(maxsize=10):
    import asyncio
    from kirak.monitoring.monitoring import MonitoringModule

    module = MonitoringModule.__new__(MonitoringModule)
    module._ai_queue = asyncio.Queue(maxsize=maxsize)
    module._mcp_queue = asyncio.Queue(maxsize=maxsize)
    module.ai_dropped_count = module.mcp_dropped_count = 0
    return module


def test_enqueue_goes_to_the_mcp_queue():
    module = _module()
    module.enqueue_mcp_call(_call())
    record = module._mcp_queue.get_nowait()
    assert record["tool"] == "orders_fetch" and "created_at" in record
    assert module._ai_queue.empty()


def test_mcp_drops_are_counted_apart_and_never_evict_ai_runs():
    """MCP calls had the AI queue and counter, so /health reported their drops as AI
    drops and a burst of MCP calls evicted AI run records."""
    module = _module(maxsize=2)
    module.enqueue_ai_run({"run_id": "r1"})
    for _ in range(3):
        module.enqueue_mcp_call(_call())
    assert (module.mcp_dropped_count, module.ai_dropped_count) == (1, 0)
    assert module._ai_queue.get_nowait()[1]["run_id"] == "r1"


async def test_the_oauth_client_of_a_call_is_kept(storage):
    await storage.insert_mcp_calls([_call(client_id="c1"), _call(created_at=980.0)])
    recent = await storage.get_mcp_recent_calls(window_seconds=60, limit=10, now=1000.0)
    assert [c["client_id"] for c in recent["calls"]] == ["c1", None]


async def test_a_store_without_the_client_column_gets_it(tmp_path):
    import sqlite3

    from kirak.monitoring.storage import MonitoringStorage

    path = str(tmp_path / "metrics.db")
    first = MonitoringStorage(path)
    await first.connect()
    await first.close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE mcp_calls DROP COLUMN client_id")
    db.commit()
    db.close()
    again = MonitoringStorage(path)
    await again.connect()
    await again.insert_mcp_calls([_call(client_id="c1")])
    assert (await again.get_mcp_recent_calls(window_seconds=60, limit=1, now=1000.0))["calls"][0]["client_id"] == "c1"
    await again.close()
