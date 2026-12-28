# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/log_sink.py -- feeding the SQLite logs table."""

import logging
from unittest.mock import MagicMock

import pytest

from kirak.monitoring.log_sink import create_log_sink


def _make_monitoring(log_capture_level="WARNING"):
    monitoring = MagicMock()
    monitoring.config.log_capture_level = log_capture_level
    return monitoring


def _make_record(level, message, request_id="-", logger_name="scheduler"):
    record = logging.LogRecord(
        name=logger_name, level=level, pathname=__file__, lineno=1,
        msg=message, args=(), exc_info=None,
    )
    record.request_id = request_id
    record.user_id = "-"
    return record


class TestLevelFiltering:
    def test_info_below_warning_threshold_is_dropped(self):
        monitoring = _make_monitoring(log_capture_level="WARNING")
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.INFO, "just info"))

        monitoring.enqueue_log.assert_not_called()

    def test_at_threshold_is_enqueued(self):
        monitoring = _make_monitoring(log_capture_level="WARNING")
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.WARNING, "careful"))

        monitoring.enqueue_log.assert_called_once()

    def test_above_threshold_is_enqueued(self):
        monitoring = _make_monitoring(log_capture_level="WARNING")
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.ERROR, "broken"))

        monitoring.enqueue_log.assert_called_once()

    def test_unknown_level_name_falls_back_to_warning(self):
        monitoring = _make_monitoring(log_capture_level="NOT_A_REAL_LEVEL")
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.INFO, "info"))
        sink(_make_record(logging.WARNING, "warn"))

        monitoring.enqueue_log.assert_called_once()  # only the WARNING-and-above one


class TestRecordShape:
    def test_enqueued_record_shape(self):
        monitoring = _make_monitoring()
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.ERROR, "boom", request_id="r1", logger_name="auth"))

        record = monitoring.enqueue_log.call_args[0][0]
        assert record == {
            "request_id": "r1", "logger": "auth", "level": "ERROR", "message": "boom",
        }

    def test_dash_sentinel_normalized_to_none(self):
        monitoring = _make_monitoring()
        sink = create_log_sink(monitoring)

        sink(_make_record(logging.ERROR, "boom", request_id="-"))

        record = monitoring.enqueue_log.call_args[0][0]
        assert record["request_id"] is None

    def test_missing_request_id_attribute_is_none(self):
        monitoring = _make_monitoring()
        sink = create_log_sink(monitoring)
        # No .request_id attribute at all -- RequestContextFilter not attached.
        record = logging.LogRecord(
            name="x", level=logging.ERROR, pathname=__file__, lineno=1,
            msg="no filter attached", args=(), exc_info=None,
        )

        sink(record)

        enqueued = monitoring.enqueue_log.call_args[0][0]
        assert enqueued["request_id"] is None


class TestEndToEndWithRealLogger:
    """Exercises the real base_module.py wiring (global set_log_sink,
    _SinkHandler, RequestContextFilter) end to end, not just log_sink.py in
    isolation -- Step 4's hooks.py bug only surfaced once tested this way."""

    @pytest.fixture(autouse=True)
    def _reset_shared_handler(self):
        import kirak.core.base_module as base_module_mod

        base_module_mod._shared_file_handler = None
        base_module_mod._log_sink = None
        yield
        if base_module_mod._shared_file_handler is not None:
            base_module_mod._shared_file_handler.close()
        base_module_mod._shared_file_handler = None
        base_module_mod._log_sink = None

    async def test_real_module_log_call_lands_in_sqlite(self, tmp_path, monkeypatch):
        from kirak.core.base_module import BaseModule
        from kirak.core.manifest import KirakManifest, MonitoringManifest
        from kirak.monitoring.monitoring import MonitoringModule

        monkeypatch.setattr("kirak.core.base_module._log_dir", str(tmp_path))

        class FakeKirak:
            def __init__(self, manifest):
                self.manifest = manifest
                self.db = None
                self.auth = None
                self.models = {}

        manifest = KirakManifest(monitoring=MonitoringManifest(
            db_path=str(tmp_path / "metrics.db"),
            batch_interval_seconds=3600,
            log_capture_level="WARNING",
        ))
        monitoring = MonitoringModule(kirak_instance=FakeKirak(manifest))
        await monitoring.start()
        try:
            other_module = BaseModule(slug="test-other-module")
            other_module.logger.warning("disk getting full")
            other_module.logger.debug("this is below threshold, must not land")

            await monitoring._flush_once()
            rows = await monitoring._storage._fetch_all("SELECT * FROM logs")

            assert len(rows) == 1
            assert rows[0]["logger"] == "test-other-module"
            assert rows[0]["level"] == "WARNING"
            assert rows[0]["message"] == "disk getting full"
        finally:
            await monitoring.stop()

    async def test_real_module_log_call_redacts_pii(self, tmp_path, monkeypatch):
        from kirak.core.base_module import BaseModule
        from kirak.core.manifest import KirakManifest, MonitoringManifest
        from kirak.monitoring.monitoring import MonitoringModule

        monkeypatch.setattr("kirak.core.base_module._log_dir", str(tmp_path))

        class FakeKirak:
            def __init__(self, manifest):
                self.manifest = manifest
                self.db = None
                self.auth = None
                self.models = {}

        manifest = KirakManifest(monitoring=MonitoringManifest(
            db_path=str(tmp_path / "metrics.db"),
            batch_interval_seconds=3600,
            log_capture_level="WARNING",
        ))
        monitoring = MonitoringModule(kirak_instance=FakeKirak(manifest))
        await monitoring.start()
        try:
            other_module = BaseModule(slug="test-redact-module")
            other_module.logger.warning("login failed for user@example.com password=hunter2")

            await monitoring._flush_once()
            rows = await monitoring._storage._fetch_all("SELECT * FROM logs")

            assert len(rows) == 1
            assert "user@example.com" not in rows[0]["message"]
            assert "hunter2" not in rows[0]["message"]
            assert "use..@..com" in rows[0]["message"]
        finally:
            await monitoring.stop()

    async def test_sink_unregistered_after_stop_stops_capturing(self, tmp_path, monkeypatch):
        from kirak.core.base_module import BaseModule
        from kirak.core.manifest import KirakManifest, MonitoringManifest
        from kirak.monitoring.monitoring import MonitoringModule
        import kirak.core.base_module as base_module_mod

        monkeypatch.setattr("kirak.core.base_module._log_dir", str(tmp_path))

        class FakeKirak:
            def __init__(self, manifest):
                self.manifest = manifest
                self.db = None
                self.auth = None
                self.models = {}

        manifest = KirakManifest(monitoring=MonitoringManifest(
            db_path=str(tmp_path / "metrics.db"), batch_interval_seconds=3600,
        ))
        monitoring = MonitoringModule(kirak_instance=FakeKirak(manifest))

        assert base_module_mod._log_sink is None
        await monitoring.start()
        assert base_module_mod._log_sink is not None
        await monitoring.stop()
        assert base_module_mod._log_sink is None

        # Logging after stop() must not error even though the sink is gone.
        other_module = BaseModule(slug="test-other-module-2")
        other_module.logger.error("should be a no-op, not a crash")
