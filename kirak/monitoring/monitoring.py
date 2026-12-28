# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MonitoringModule -- the public facade for kirak.monitoring.

Inherits from BaseModule for hooks, logging, and dispatch support.
Follows the same lazy-init pattern as Scheduler, Payments, and AI modules.

Captures RED metrics (Rate, Errors, Duration) for every HTTP request and
CRUD dispatch() call, buffers them in memory, and batch-writes them to the
configured sinks: a local SQLite file, stdout, or both (monitoring.sinks).
See docs/Kirak Core Monitoring Architecture.md for the full design.
"""

import asyncio
import time
from collections import defaultdict
from typing import Any, Awaitable, DefaultDict, Dict, List, Optional

from ..core.base_module import BaseModule, app_logs_to_stdout
from ..core.manifest import MONITORING_SINK_SQLITE, MONITORING_SINK_STDOUT

# insert_* method of MonitoringStorage for each table
_SQLITE_INSERTS = {
    "http_requests": "insert_requests",
    "request_errors": "insert_errors",
    "request_steps": "insert_steps",
    "logs": "insert_logs",
    "audit_events": "insert_audit_events",
    "ai_runs": "insert_ai_runs",
    "ai_tool_calls": "insert_ai_tool_calls",
    "mcp_calls": "insert_mcp_calls",
    "integration_calls": "insert_integration_calls",
}


def _drain(queue: Optional[asyncio.Queue]) -> List[Any]:
    items: List[Any] = []
    while queue is not None and not queue.empty():
        items.append(queue.get_nowait())
    return items


class MonitoringModule(BaseModule):
    """
    Kirak monitoring facade. start() opens the sinks set in monitoring.sinks (the
    SQLite connection, stdout), creates the bounded queues, and launches the background
    flush task. stop() does a final drain-and-flush before closing the connection.
    """

    def __init__(self, db_pool: Any = None, auth: Any = None, kirak_instance: Any = None) -> None:
        super().__init__(db_pool=db_pool, slug="monitoring")
        self._kirak_instance = kirak_instance
        self._config: Any = None

        self._storage: Any = None
        self._stdout_sink: Any = None
        self._failing_sinks: set = set()
        self._request_queue: Optional[asyncio.Queue] = None
        self._log_queue: Optional[asyncio.Queue] = None
        self._audit_queue: Optional[asyncio.Queue] = None
        self._ai_queue: Optional[asyncio.Queue] = None
        self._mcp_queue: Optional[asyncio.Queue] = None
        self._integration_queue: Optional[asyncio.Queue] = None
        self._log_sink: Any = None
        self._flush_task: Optional[asyncio.Task] = None
        self._retention_task: Optional[asyncio.Task] = None
        self.request_dropped_count = 0
        self.log_dropped_count = 0
        self.audit_dropped_count = 0
        self.ai_dropped_count = 0
        self.mcp_dropped_count = 0
        self.integration_dropped_count = 0

    def _setup_module(self) -> None:
        pass  # nothing to do at BaseModule init time

    @property
    def config(self) -> Any:
        if self._config is None:
            from .config import MonitoringConfig
            from kirak.core.merged_config import MergedConfig
            from kirak.core.manifest import MonitoringManifest
            manifest_monitoring = (
                self._kirak_instance.manifest.monitoring
                if self._kirak_instance and hasattr(self._kirak_instance, "manifest")
                else MonitoringManifest()
            )
            self._config = MergedConfig(manifest_monitoring, MonitoringConfig())
        return self._config

    # ------------------------------------------------------------------ #
    # Lifecycle -- called by kirak_instance during startup/shutdown
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        from .storage import MonitoringStorage
        from .stdout_sink import StdoutSink
        from .hooks import register_step_hooks
        from .log_sink import create_log_sink
        from .retention import register_retention
        from .audit import set_audit_sink, set_integration_call_sink
        from ..core.base_module import set_log_sink

        sinks = self.config.sinks
        self._storage = None
        if MONITORING_SINK_SQLITE in sinks:
            self._storage = MonitoringStorage(self.config.db_path)
            await self._storage.connect()
        self._stdout_sink = StdoutSink() if MONITORING_SINK_STDOUT in sinks else None

        self._request_queue = asyncio.Queue(maxsize=self.config.queue_max_size)
        self._log_queue = asyncio.Queue(maxsize=self.config.log_queue_max_size)
        self._audit_queue = asyncio.Queue(maxsize=self.config.queue_max_size)
        self._ai_queue = asyncio.Queue(maxsize=self.config.queue_max_size)
        self._mcp_queue = asyncio.Queue(maxsize=self.config.queue_max_size)
        self._integration_queue = asyncio.Queue(maxsize=self.config.queue_max_size)
        self.request_dropped_count = 0
        self.log_dropped_count = 0
        self.audit_dropped_count = 0
        self.ai_dropped_count = 0
        self.mcp_dropped_count = 0
        self.integration_dropped_count = 0

        if self._kirak_instance is not None:
            register_step_hooks(self._kirak_instance, self)
            if self._storage is not None:
                register_retention(self._kirak_instance, self)

        self._log_sink = create_log_sink(self)
        set_log_sink(self._log_sink)
        set_audit_sink(self.enqueue_audit_event)
        set_integration_call_sink(self.enqueue_integration_call)

        self._flush_task = asyncio.create_task(self._flush_loop())
        self.logger.info("MonitoringModule started (sinks=%s)", ", ".join(sinks))

    async def stop(self) -> None:
        from .audit import set_audit_sink, set_integration_call_sink
        from ..core.base_module import set_log_sink

        set_log_sink(None)  # unregister -- tests/apps creating multiple instances must not leak a sink
        set_audit_sink(None)
        set_integration_call_sink(None)
        self._integration_queue = None
        self._log_sink = None
        self._audit_queue = None

        if self._flush_task is not None:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None

        if self._retention_task is not None:
            self._retention_task.cancel()
            try:
                await self._retention_task
            except asyncio.CancelledError:
                pass
            self._retention_task = None

        await self._flush_once()  # drain whatever is still queued, to every sink
        if self._storage is not None:
            await self._storage.close()
            self._storage = None
        self._stdout_sink = None

        self.logger.info("MonitoringModule stopped")

    # ------------------------------------------------------------------ #
    # Enqueue -- called from MonitoringMiddleware, never awaited (must not
    # backpressure the request path)
    # ------------------------------------------------------------------ #

    def enqueue(self, record: Dict[str, Any]) -> None:
        self._put_request_item("http_requests", record)

    def enqueue_error(self, record: Dict[str, Any]) -> None:
        self._put_request_item("request_errors", record)

    def enqueue_step(self, record: Dict[str, Any]) -> None:
        self._put_request_item("request_steps", record)

    def enqueue_audit_event(self, record: Dict[str, Any]) -> None:
        if self._audit_queue is None:
            return
        if self._put_bounded(self._audit_queue, record):
            self.audit_dropped_count += 1

    def enqueue_ai_run(self, record: Dict[str, Any]) -> None:
        self._put_ai_item("ai_runs", record)

    def enqueue_ai_tool_call(self, record: Dict[str, Any]) -> None:
        self._put_ai_item("ai_tool_calls", record)

    def enqueue_integration_call(self, record: Dict[str, Any]) -> None:
        """One outgoing call of an integration with audit_requests on (kirak/integrations). Its own queue, as MCP's."""
        if self._integration_queue is None:
            return  # monitoring not started -- drop silently, nothing to flush into
        if self._put_bounded(self._integration_queue, {**record, "created_at": time.time()}):
            self.integration_dropped_count += 1

    def enqueue_mcp_call(self, record: Dict[str, Any]) -> None:
        """One MCP tools/call (kirak/mcp). A queue of its own, so a burst of MCP calls cannot
        evict AI runs (or the other way round) and /health tells their drops apart."""
        if self._mcp_queue is None:
            return  # monitoring not started -- drop silently, nothing to flush into

        if self._put_bounded(self._mcp_queue, {**record, "created_at": time.time()}):
            self.mcp_dropped_count += 1

    def _put_ai_item(self, table: str, record: Dict[str, Any]) -> None:
        if self._ai_queue is None:
            return  # monitoring not started -- drop silently, nothing to flush into

        item = (table, {**record, "created_at": time.time()})
        if self._put_bounded(self._ai_queue, item):
            self.ai_dropped_count += 1

    def enqueue_log(self, record: Dict[str, Any]) -> None:
        """Called from the log_sink callback -- a separate, independent
        queue from the request queue above, since log volume and request
        volume have very different burst characteristics (one request can
        emit many log lines)."""
        if self._log_queue is None:
            return  # monitoring not started -- drop silently, nothing to flush into

        item = {**record, "created_at": time.time()}
        if self._put_bounded(self._log_queue, item):
            self.log_dropped_count += 1

    def _put_request_item(self, table: str, record: Dict[str, Any]) -> None:
        if self._request_queue is None:
            return  # monitoring not started -- drop silently, nothing to flush into

        item = (table, {**record, "created_at": time.time()})
        if self._put_bounded(self._request_queue, item):
            self.request_dropped_count += 1

    @staticmethod
    def _put_bounded(queue: asyncio.Queue, item: Any) -> bool:
        """Drop-oldest-on-full enqueue. Returns True if an item had to be
        evicted to make room, so the caller can track its own dropped count
        -- request and log queues are independent and can overflow
        independently, so a single shared counter wouldn't say which one is
        under pressure."""
        try:
            queue.put_nowait(item)
            return False
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass
            return True

    # ------------------------------------------------------------------ #
    # Background flush loop
    # ------------------------------------------------------------------ #

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.batch_interval_seconds)
            try:
                await self._flush_once()
            except Exception:
                # One failed batch (disk full, a malformed record) must not end the loop:
                # every later record would stay queued until restart. The batch is
                # already dequeued, so a bad record cannot block the next flush.
                self.logger.exception("Monitoring flush failed; the batch was dropped")

    async def _flush_once(self) -> None:
        buckets = self._drain_queues()
        # Each sink on its own: a SQLite error must not drop the stdout copy, and a closed
        # stdout must not drop the SQLite rows.
        if self._storage is not None:
            await self._write_isolated("sqlite", self._write_sqlite(buckets))
        if self._stdout_sink is not None:
            await self._write_isolated("stdout", self._write_stdout(buckets))

    def _drain_queues(self) -> DefaultDict[str, List[Dict[str, Any]]]:
        buckets: DefaultDict[str, List[Dict[str, Any]]] = defaultdict(list)
        for queue in (self._request_queue, self._ai_queue):
            for table, record in _drain(queue):
                buckets[table].append(record)
        for table, queue in (
            ("logs", self._log_queue),
            ("audit_events", self._audit_queue),
            ("mcp_calls", self._mcp_queue),
            ("integration_calls", self._integration_queue),
        ):
            buckets[table].extend(_drain(queue))
        return buckets

    async def _write_sqlite(self, buckets: Dict[str, List[Dict[str, Any]]]) -> None:
        # Reopened on every flush, even an empty one: a replaced file is seen before records arrive.
        await self._storage.reopen_if_replaced()
        for table, records in buckets.items():
            if records:
                await getattr(self._storage, _SQLITE_INSERTS[table])(records)

    async def _write_stdout(self, buckets: Dict[str, List[Dict[str, Any]]]) -> None:
        # With log_output on stdout the app's own lines already carry each captured record:
        # leave the logs lines out, so a record is printed once.
        for table, records in buckets.items():
            if table == "logs" and app_logs_to_stdout():
                continue
            if records:
                await self._stdout_sink.write(table, records)

    async def _write_isolated(self, sink: str, write: Awaitable[None]) -> None:
        # Logged once per outage, not per flush: each logged line is captured and written by
        # the next flush, so a line per failed flush would fail and log again, forever.
        try:
            await write
        except Exception:
            if sink not in self._failing_sinks:
                self._failing_sinks.add(sink)
                self.logger.exception(
                    "Monitoring %s sink failed; its records are dropped until it works again "
                    "(logged once per outage)", sink,
                )
            return
        if sink in self._failing_sinks:
            self._failing_sinks.discard(sink)
            self.logger.info("Monitoring %s sink works again", sink)

    # ------------------------------------------------------------------ #
    # Router
    # ------------------------------------------------------------------ #

    def router(self) -> Any:
        from .router import get_router
        return get_router(self)
