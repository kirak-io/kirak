# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Stdout sink -- monitoring records as JSON lines, one per record.

For stateless instances: the platform collects stdout from every replica, so no local
file is needed. Columns are the same as the SQLite tables (storage.py), so the fields
documented for the store are the fields on each line.
"""

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List

from .storage import (
    _AI_RUN_COLUMNS,
    _AI_TOOL_CALL_COLUMNS,
    _AUDIT_EVENT_COLUMNS,
    _ERROR_COLUMNS,
    _LOG_COLUMNS,
    _INTEGRATION_CALL_COLUMNS,
    _MCP_CALL_COLUMNS,
    _REQUEST_COLUMNS,
    _STEP_COLUMNS,
)

STDOUT_FD = 1
# Tells these lines apart from uvicorn's access log and anything else on stdout.
LINE_MARKER = "monitoring"

_COLUMNS_BY_TABLE = {
    "http_requests": _REQUEST_COLUMNS,
    "request_errors": _ERROR_COLUMNS,
    "request_steps": _STEP_COLUMNS,
    "logs": _LOG_COLUMNS,
    "audit_events": _AUDIT_EVENT_COLUMNS,
    "ai_runs": _AI_RUN_COLUMNS,
    "ai_tool_calls": _AI_TOOL_CALL_COLUMNS,
    "mcp_calls": _MCP_CALL_COLUMNS,
    "integration_calls": _INTEGRATION_CALL_COLUMNS,
}


class StdoutSink:
    async def write(self, table: str, records: List[Dict[str, Any]]) -> None:
        lines = [_format_line(table, record) for record in records]
        # A full pipe (a slow collector) blocks the writer thread, not the event loop.
        await asyncio.to_thread(_write_lines, lines)


def _format_line(table: str, record: Dict[str, Any]) -> str:
    fields = {column: record.get(column) for column in _COLUMNS_BY_TABLE[table]}
    line = {
        "kirak": LINE_MARKER,
        "type": table,
        "ts": _iso_utc(fields["created_at"]),
        **fields,
    }
    # ensure_ascii (the default) keeps the line ASCII; default=str keeps one odd value
    # (a Decimal, a date) from failing the whole batch.
    return json.dumps(line, default=str)


def _iso_utc(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _write_lines(lines: List[str]) -> None:
    # One os.write per line: up to PIPE_BUF bytes are atomic on a pipe, so lines from
    # several uvicorn workers sharing stdout do not mix.
    for line in lines:
        data = (line + "\n").encode("ascii")
        while data:
            data = data[os.write(STDOUT_FD, data):]
