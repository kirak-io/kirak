# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""log_level in kirak.json sets the level of every module logger.

Before this, the setting changed only the "kirak" logger, and each module logger set
itself to DEBUG when it was created, so DEBUG lines reached kirak.log and stdout whatever
kirak.json said.
"""

import logging
from logging.handlers import RotatingFileHandler

import pytest

import kirak.core.base_module as base_module
from kirak.core.base_module import DEFAULT_LOG_FILENAME, BaseModule, configure_log_level, configure_log_output


@pytest.fixture(autouse=True)
def _isolate_log_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(base_module, "_log_dir", str(tmp_path / "logs"))
    monkeypatch.setattr(base_module, "_log_output", "file")
    monkeypatch.setattr(base_module, "_log_level", logging.DEBUG)
    monkeypatch.setattr(base_module, "_shared_file_handler", None)
    yield
    if base_module._shared_file_handler is not None:
        base_module._shared_file_handler.close()


class TestModuleLoggerLevel:
    def test_debug_without_a_setting(self):
        assert BaseModule(slug="level-default").logger.level == logging.DEBUG

    def test_the_configured_level_applies_to_new_modules(self):
        configure_log_level("INFO")
        assert BaseModule(slug="level-info").logger.level == logging.INFO

    def test_an_explicit_argument_wins(self):
        configure_log_level("INFO")
        assert BaseModule(slug="level-explicit", log_level=logging.DEBUG).logger.level == logging.DEBUG

    def test_the_level_setter_still_changes_one_module(self):
        configure_log_level("INFO")
        module = BaseModule(slug="level-setter")
        module.log_level = logging.DEBUG
        assert module.logger.level == logging.DEBUG

    def test_an_unknown_level_is_rejected(self):
        with pytest.raises(ValueError, match="log_level"):
            configure_log_level("CHATTY")


class TestLevelReachesTheOutput:
    def test_debug_lines_are_not_written_to_the_file(self, tmp_path):
        configure_log_level("INFO")
        module = BaseModule(slug="level-file")
        module.logger.debug("quiet detail")
        module.logger.warning("loud warning")
        for handler in module.logger.handlers:
            handler.flush()

        text = (tmp_path / "logs" / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        assert "quiet detail" not in text
        assert "loud warning" in text

    def test_debug_lines_are_not_printed_on_stdout(self, capsys):
        configure_log_output("stdout")
        configure_log_level("INFO")
        module = BaseModule(slug="level-stdout")
        module.logger.debug("routine debug")
        module.logger.info("routine info")
        out = capsys.readouterr().out
        assert "routine debug" not in out
        assert "routine info" in out

    def test_the_file_handler_is_still_attached(self, tmp_path):
        configure_log_level("ERROR")
        module = BaseModule(slug="level-handler")
        assert any(isinstance(h, RotatingFileHandler) for h in module.logger.handlers)
