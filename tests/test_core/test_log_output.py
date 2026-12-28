# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""log_output: where the app's own log lines go -- kirak.log, stdout, or both.

The line format is the stable one log tools parse (test_log_format.py), so stdout
lines use the same regex.
"""

import json
import logging
import re
from logging.handlers import RotatingFileHandler

import pytest

import kirak.core.base_module as base_module
from kirak.core.base_module import (
    DEFAULT_LOG_FILENAME,
    BaseModule,
    StdoutLogHandler,
    app_logs_to_stdout,
    configure_log_json,
    configure_log_output,
)

LINE = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - \[-\] - (?P<name>\S+) - WARNING - "
    r"\[user:-\] - (?P<message>.*)$"
)


@pytest.fixture(autouse=True)
def _isolate_log_output(tmp_path, monkeypatch):
    monkeypatch.setattr(base_module, "_log_dir", str(tmp_path / "logs"))
    monkeypatch.setattr(base_module, "_log_output", "file")
    monkeypatch.setattr(base_module, "_log_format_json", False)
    monkeypatch.setattr(base_module, "_log_level", logging.DEBUG)
    monkeypatch.setattr(base_module, "_shared_file_handler", None)
    yield
    if base_module._shared_file_handler is not None:
        base_module._shared_file_handler.close()


def _stdout_lines(capsys):
    """The WARNING lines printed since the last read: a module also logs its DEBUG
    "initialized" line, on stdout just as in the file."""
    return [line for line in capsys.readouterr().out.splitlines() if " - WARNING - " in line]


class TestFileOutput:
    def test_default_writes_the_file_and_no_stdout_handler(self, tmp_path):
        module = BaseModule(slug="out-file")
        module.logger.warning("to the file")
        for handler in module.logger.handlers:
            handler.flush()

        assert not any(isinstance(h, StdoutLogHandler) for h in module.logger.handlers)
        assert "to the file" in (tmp_path / "logs" / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")

    def test_default_prints_nothing(self, capsys):
        BaseModule(slug="out-quiet").logger.warning("not on stdout")
        assert _stdout_lines(capsys) == []


class TestStdoutOutput:
    def test_each_record_is_one_line_in_the_shared_format(self, capsys):
        configure_log_output("stdout")
        BaseModule(slug="out-stdout").logger.warning("hello stdout")

        [line] = _stdout_lines(capsys)
        match = LINE.match(line)
        assert match is not None, line
        assert match["name"] == "out-stdout"
        assert match["message"] == "hello stdout"

    def test_no_log_file_and_no_log_directory(self, tmp_path):
        configure_log_output("stdout")
        module = BaseModule(slug="out-no-file")
        module.logger.warning("nothing written to disk")

        assert not (tmp_path / "logs").exists()
        assert not any(isinstance(h, RotatingFileHandler) for h in module.logger.handlers)

    def test_secrets_are_redacted_as_in_the_file(self, capsys):
        configure_log_output("stdout")
        BaseModule(slug="out-redact").logger.warning("GET /cb?access_token=abc123secret")

        [line] = _stdout_lines(capsys)
        assert "[REDACTED]" in line
        assert "abc123secret" not in line


class TestBothOutputs:
    def test_a_record_goes_to_the_file_and_to_stdout(self, tmp_path, capsys):
        configure_log_output("both")
        module = BaseModule(slug="out-both")
        module.logger.warning("in both places")
        for handler in module.logger.handlers:
            handler.flush()

        assert "in both places" in (tmp_path / "logs" / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        [line] = _stdout_lines(capsys)
        assert LINE.match(line) is not None


class TestJsonFormat:
    def test_each_record_is_valid_json_with_severity(self, capsys):
        configure_log_output("stdout")
        configure_log_json(True)
        BaseModule(slug="json-out").logger.warning("structured message")

        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
        warning_lines = [l for l in lines if '"WARNING"' in l]
        assert len(warning_lines) == 1
        record = json.loads(warning_lines[0])
        assert record["severity"] == "WARNING"
        assert record["message"] == "structured message"
        assert record["logger"] == "json-out"
        assert "request_id" in record
        assert "user_id" in record

    def test_secrets_are_redacted(self, capsys):
        configure_log_output("stdout")
        configure_log_json(True)
        BaseModule(slug="json-redact").logger.warning("GET /cb?access_token=abc123secret")

        lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("{") and '"WARNING"' in l]
        [line] = lines
        record = json.loads(line)
        assert "[REDACTED]" in record["message"]
        assert "abc123secret" not in record["message"]

    def test_file_handler_stays_text(self, tmp_path):
        configure_log_output("both")
        configure_log_json(True)
        module = BaseModule(slug="json-file")
        module.logger.warning("check file format")
        for handler in module.logger.handlers:
            handler.flush()

        content = (tmp_path / "logs" / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        file_line = next(l for l in content.splitlines() if "check file format" in l)
        assert LINE.match(file_line) is not None

    def test_default_is_text_not_json(self, capsys):
        configure_log_output("stdout")
        BaseModule(slug="json-not-set").logger.warning("default format")

        [line] = _stdout_lines(capsys)
        assert LINE.match(line) is not None


class TestConfiguration:
    def test_defaults_to_file(self):
        assert base_module._log_output == "file"
        assert app_logs_to_stdout() is False

    @pytest.mark.parametrize("output,expected", [("file", False), ("stdout", True), ("both", True)])
    def test_app_logs_to_stdout_follows_the_setting(self, output, expected):
        configure_log_output(output)
        assert app_logs_to_stdout() is expected

    def test_an_unknown_value_is_rejected(self):
        with pytest.raises(ValueError, match="log_output"):
            configure_log_output("syslog")
