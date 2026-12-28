# SPDX-License-Identifier: Apache-2.0
"""Audit events reach the kirak.audit logger whether or not monitoring stores them."""

import logging

import pytest

from kirak.monitoring.audit import emit_audit_event, set_audit_sink
from tests.test_monitoring.test_monitoring_module import _make_module


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.NOTSET)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture()
def audit_log():
    handler = _Collect()
    logger = logging.getLogger("kirak.audit")
    logger.addHandler(handler)
    yield handler.messages
    logger.removeHandler(handler)


@pytest.fixture()
def no_monitoring_sink():
    set_audit_sink(None)
    yield
    set_audit_sink(None)


def test_event_reaches_audit_logger_without_monitoring(audit_log, no_monitoring_sink):
    emit_audit_event("auth.login.failure", actor_email="a@example.com", metadata={"reason": "x"})

    assert len(audit_log) == 1
    assert "auth.login.failure" in audit_log[0]


def test_log_line_omits_personal_data(audit_log, no_monitoring_sink):
    emit_audit_event(
        "auth.login.failure",
        actor_id="7",
        actor_email="a@example.com",
        ip_address="203.0.113.7",
        user_agent="UA-marker",
        metadata={"reason": "x"},
    )

    assert "a@example.com" not in audit_log[0]
    assert "203.0.113.7" not in audit_log[0]
    assert "UA-marker" not in audit_log[0]
    assert '"actor_id": "7"' in audit_log[0]


def test_event_reaches_audit_logger_above_root_log_level(audit_log, no_monitoring_sink, monkeypatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.ERROR)

    emit_audit_event("auth.login.failure")

    assert len(audit_log) == 1


async def test_queue_overflow_keeps_every_event_in_audit_logger(tmp_path, audit_log):
    module = _make_module(tmp_path, queue_max_size=1)
    await module.start()
    try:
        for name in ("auth.a", "auth.b", "auth.c"):
            emit_audit_event(name)

        assert module.audit_dropped_count == 2
        for name in ("auth.a", "auth.b", "auth.c"):
            assert any(name in message for message in audit_log)
    finally:
        await module.stop()
