# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the shared-log-file contract in kirak/core/base_module.py.

DEFAULT_LOG_FORMAT is parsed by log tools with a regex, not as JSON. If this
format string changes, those parsers break silently unless this test catches
it first.
"""

from logging.handlers import RotatingFileHandler

import pytest


def test_default_log_format_is_locked():
    from kirak.core.base_module import DEFAULT_LOG_FORMAT

    assert DEFAULT_LOG_FORMAT == (
        "%(asctime)s - [%(request_id)s] - %(name)s - %(levelname)s - "
        "[user:%(user_id)s] - %(message)s"
    )


def test_default_log_filename_is_kirak_log():
    from kirak.core.base_module import DEFAULT_LOG_FILENAME

    assert DEFAULT_LOG_FILENAME == "kirak.log"


class TestSharedFileHandler:
    @pytest.fixture(autouse=True)
    def _reset_shared_handler(self):
        """The shared handler is a module-level singleton -- reset it between
        tests so each test's tmp_path LOG_PATH actually takes effect."""
        import kirak.core.base_module as base_module_mod

        base_module_mod._shared_file_handler = None
        yield
        if base_module_mod._shared_file_handler is not None:
            base_module_mod._shared_file_handler.close()
        base_module_mod._shared_file_handler = None

    def test_two_modules_share_one_handler_instance(self, tmp_path, monkeypatch):
        import kirak.core.base_module as base_module_mod
        from kirak.core.base_module import BaseModule

        monkeypatch.setattr(base_module_mod, "_log_dir", str(tmp_path))

        module_a = BaseModule(slug="test-module-a")
        module_b = BaseModule(slug="test-module-b")

        handlers_a = [h for h in module_a.logger.handlers if isinstance(h, RotatingFileHandler)]
        handlers_b = [h for h in module_b.logger.handlers if isinstance(h, RotatingFileHandler)]

        assert len(handlers_a) == 1
        assert len(handlers_b) == 1
        assert handlers_a[0] is handlers_b[0]

    def test_both_modules_write_to_one_shared_file(self, tmp_path, monkeypatch):
        import kirak.core.base_module as base_module_mod
        from kirak.core.base_module import BaseModule, DEFAULT_LOG_FILENAME

        monkeypatch.setattr(base_module_mod, "_log_dir", str(tmp_path))

        module_a = BaseModule(slug="test-module-a")
        module_b = BaseModule(slug="test-module-b")

        module_a.logger.warning("message from A")
        module_b.logger.warning("message from B")
        for handler in module_a.logger.handlers:
            handler.flush()

        log_file = tmp_path / DEFAULT_LOG_FILENAME
        assert log_file.exists()
        content = log_file.read_text(encoding="utf-8")
        assert "test-module-a" in content and "message from A" in content
        assert "test-module-b" in content and "message from B" in content

        # No per-module files -- the old behavior is fully replaced, not additive.
        assert not (tmp_path / "test-module-a.log").exists()
        assert not (tmp_path / "test-module-b.log").exists()
