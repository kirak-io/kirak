# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Feeds the SQLite `logs` table from every module's logger.

Independent of the core shared-log-file change (base_module.py's 5a):
that solves "one file to tail"; this solves "queryable by request_id in
SQLite" for /monitoring/trace/{request_id}. Does not write any file itself.
"""

import logging
from typing import Any, Callable, Optional


def create_log_sink(monitoring: Any) -> Callable[[logging.LogRecord], None]:
    """Returns a callback for base_module.set_log_sink() that pushes every
    log record at or above monitoring.config.log_capture_level onto
    MonitoringModule's log queue."""

    def _on_log_record(record: logging.LogRecord) -> None:
        threshold = getattr(logging, monitoring.config.log_capture_level, logging.WARNING)
        is_auth_info = record.name.startswith("kirak.auth") and record.levelno >= logging.INFO
        if record.levelno < threshold and not is_auth_info:
            return

        request_id: Optional[str] = getattr(record, "request_id", None)
        if request_id in (None, "-"):
            request_id = None  # RequestContextFilter uses "-" as its missing-value sentinel

        monitoring.enqueue_log({
            "request_id": request_id,
            "logger": record.name,
            "level": record.levelname,
            "message": record.getMessage(),
        })

    return _on_log_record
