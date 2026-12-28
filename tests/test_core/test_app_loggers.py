# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The developer's own loggers (logging.getLogger("shop.orders")) follow log_output, log_format and
log_level like Kirak's modules do. Before, they had no handler: INFO lines were lost and
WARNING lines reached stderr as bare text, through Python's last-resort handler."""

import json
import logging

import pytest

import kirak.core.base_module as base_module
from kirak.core.base_module import (
    DEFAULT_LOG_FILENAME,
    BaseModule,
    configure_app_logger,
    configure_log_json,
    configure_log_level,
    configure_log_output,
)


def _bare():
    """A root logger with no handlers, as under uvicorn. pytest adds its capture handlers when the
    test body starts, so each test clears them itself; the fixture puts them back."""
    logging.getLogger().handlers.clear()


@pytest.fixture(autouse=True)
def _bare_root(tmp_path, monkeypatch):
    monkeypatch.setattr(base_module, "_log_dir", str(tmp_path / "logs"))
    monkeypatch.setattr(base_module, "_log_output", "file")
    monkeypatch.setattr(base_module, "_log_format_json", False)
    monkeypatch.setattr(base_module, "_log_level", logging.DEBUG)
    monkeypatch.setattr(base_module, "_shared_file_handler", None)
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    libraries = {name: logging.getLogger(name).level for name in base_module.QUIET_LIBRARY_LOGGERS}
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    for name, level in libraries.items():
        logging.getLogger(name).setLevel(level)
    if base_module._shared_file_handler is not None:
        base_module._shared_file_handler.close()


def _json_lines(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]


def _stdout_json(level="INFO"):
    _bare()
    configure_log_output("stdout")
    configure_log_json(True)
    configure_log_level(level)
    configure_app_logger()


def test_an_info_line_of_the_app_reaches_stdout_as_json(capsys):
    _stdout_json()

    logging.getLogger("shop.orders").info("order %s created", 42)

    [record] = [r for r in _json_lines(capsys) if r["logger"] == "shop.orders"]
    assert record["severity"] == "INFO"
    assert record["message"] == "order 42 created"
    assert record["request_id"] == "-"
    assert record["user_id"] == "-"


def test_an_app_line_goes_to_kirak_log_with_file_output(tmp_path):
    _bare()
    configure_log_level("INFO")
    configure_app_logger()

    logging.getLogger("shop.orders").info("into the shared file")
    base_module._shared_file_handler.flush()

    content = (tmp_path / "logs" / DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
    assert " - shop.orders - INFO - " in content
    assert "into the shared file" in content


def test_a_line_below_log_level_is_dropped(capsys):
    _stdout_json("WARNING")

    logging.getLogger("shop.orders").info("too detailed")
    logging.getLogger("shop.orders").warning("kept")

    assert [r["message"] for r in _json_lines(capsys) if r["logger"] == "shop.orders"] == ["kept"]


def test_a_kirak_module_line_is_written_once(capsys):
    _stdout_json()

    BaseModule(slug="once-module").logger.warning("only one copy")

    assert len([r for r in _json_lines(capsys) if r["message"] == "only one copy"]) == 1


def test_http_client_request_lines_are_quiet_but_its_warnings_pass(capsys):
    _stdout_json()

    logging.getLogger("httpx").info('HTTP Request: GET https://example.test "HTTP/1.1 200 OK"')
    logging.getLogger("httpcore.connection").info("connect_tcp.started")
    logging.getLogger("httpx").warning("retrying")

    assert [r["message"] for r in _json_lines(capsys) if r["logger"].startswith("http")] == ["retrying"]


def test_a_library_level_the_app_set_is_kept(capsys):
    logging.getLogger("httpx").setLevel(logging.INFO)
    _stdout_json()

    logging.getLogger("httpx").info("wanted by the app")

    assert [r["message"] for r in _json_lines(capsys) if r["logger"] == "httpx"] == ["wanted by the app"]


def test_secrets_in_an_app_line_are_redacted(capsys):
    _stdout_json()

    logging.getLogger("shop.oauth").warning("GET /cb?access_token=abc123secret")

    [record] = [r for r in _json_lines(capsys) if r["logger"] == "shop.oauth"]
    assert "abc123secret" not in record["message"]


def test_a_root_logger_the_developer_set_up_is_left_alone(capsys):
    _bare()
    own = logging.StreamHandler()
    logging.getLogger().addHandler(own)
    configure_log_output("stdout")

    configure_app_logger()

    assert logging.getLogger().handlers == [own]


def test_configuring_twice_does_not_double_the_lines(capsys):
    _stdout_json()
    configure_app_logger()

    logging.getLogger("shop.orders").warning("once")

    assert len([r for r in _json_lines(capsys) if r["message"] == "once"]) == 1
