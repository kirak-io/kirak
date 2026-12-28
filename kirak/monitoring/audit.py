# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Module-level audit event sink -- plugged by MonitoringModule.start().

Same pattern as base_module.set_log_sink: a process-wide callable so auth
operations can emit events without importing MonitoringModule directly.
No-ops when monitoring is not started.
"""
import json
import logging
import time
from typing import Any, Callable, Dict, Optional

_audit_sink: Optional[Callable[[Dict[str, Any]], None]] = None

# Pinned to INFO, not log_level: the trail must exist when the app logs only warnings and
# when monitoring is off. Records propagate to the root handlers that configure_app_logger adds.
_audit_logger = logging.getLogger("kirak.audit")
_audit_logger.setLevel(logging.INFO)

# Kept out of the log line: app log stores are rarely locked down like the monitoring store, which keeps these fields.
_PERSONAL_FIELDS = ("actor_email", "ip_address", "user_agent")


def set_audit_sink(fn: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    global _audit_sink
    _audit_sink = fn


_integration_call_sink: Optional[Callable[[Dict[str, Any]], None]] = None


def set_integration_call_sink(fn: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    """Where an integration's audited outgoing calls go (its `audit_requests` setting). Set by the monitoring start."""
    global _integration_call_sink
    _integration_call_sink = fn


def record_integration_call(record: Dict[str, Any]) -> None:
    """One outgoing call of an integration. A no-op when monitoring is not started. The record never holds a token,
    a key, the query string or the body."""
    if _integration_call_sink is not None:
        _integration_call_sink(record)


def emit_audit_event(
    event_type: str,
    *,
    actor_id: Optional[str] = None,
    actor_email: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Emit a security-relevant audit event. Always logged to kirak.audit; also queued for the
    monitoring store (audit_events) when monitoring is started."""
    record = {
        "event_type": event_type,
        "actor_id": str(actor_id) if actor_id is not None else None,
        "actor_email": actor_email,
        "ip_address": ip_address,
        "user_agent": user_agent,
        "metadata": json.dumps(metadata) if metadata else None,
        "created_at": time.time(),
    }
    log_record = {k: v for k, v in record.items() if k not in _PERSONAL_FIELDS}
    _audit_logger.info("audit event %s", json.dumps({**log_record, "metadata": metadata}, default=str))
    if _audit_sink is not None:
        _audit_sink(record)
