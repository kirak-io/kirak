# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""hook_timeout_seconds and log_path come from kirak.json only.

Kirak used to copy them into the KIRAK_HOOK_TIMEOUT and LOG_PATH environment variables
with setdefault and read them back, so an environment variable silently overrode
kirak.json: two sources of truth for the same setting. Nothing reads those variables now.
"""
import json
import logging

import pytest
from fastapi import FastAPI

import kirak.core.base_module as base_module
from kirak.core.base_module import (
    DEFAULT_HOOK_TIMEOUT_SECONDS,
    DEFAULT_LOG_FILENAME,
    BaseModule,
    configure_hook_timeout,
    configure_log_path,
)
from kirak.kirak_instance import Kirak


@pytest.fixture(autouse=True)
def _isolate_module_settings(tmp_path, monkeypatch):
    """The settings and the shared log handler are module-level: put them back after each test."""
    monkeypatch.setattr(base_module, "_hook_timeout_seconds", DEFAULT_HOOK_TIMEOUT_SECONDS)
    monkeypatch.setattr(base_module, "_log_dir", str(tmp_path / "default-logs"))
    monkeypatch.setattr(base_module, "_log_output", "file")
    monkeypatch.setattr(base_module, "_log_level", logging.DEBUG)
    monkeypatch.setattr(base_module, "_shared_file_handler", None)
    yield
    if base_module._shared_file_handler is not None:
        base_module._shared_file_handler.close()


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _module_with_hook(hook):
    module = BaseModule(slug="settings-test")
    module.on("posts").hook("after_create")(hook)
    return module


async def _slow_hook(payload):
    import asyncio
    await asyncio.sleep(0.05)
    return {**payload, "hook": "finished"}


class TestHookTimeout:
    def test_default_is_five_seconds(self):
        assert DEFAULT_HOOK_TIMEOUT_SECONDS == 5.0

    @pytest.mark.asyncio
    async def test_configured_timeout_cancels_a_slower_hook(self):
        configure_hook_timeout(0.01)
        result = await _module_with_hook(_slow_hook).run_hooks("posts", "after_create", {"id": 1}, {})
        assert result == {"id": 1}

    @pytest.mark.asyncio
    async def test_a_faster_hook_finishes_under_the_configured_timeout(self):
        configure_hook_timeout(2)
        result = await _module_with_hook(_slow_hook).run_hooks("posts", "after_create", {"id": 1}, {})
        assert result == {"id": 1, "hook": "finished"}

    @pytest.mark.asyncio
    async def test_the_environment_variable_is_ignored(self, monkeypatch):
        monkeypatch.setenv("KIRAK_HOOK_TIMEOUT", "0.001")
        result = await _module_with_hook(_slow_hook).run_hooks("posts", "after_create", {"id": 1}, {})
        assert result == {"id": 1, "hook": "finished"}

    @pytest.mark.asyncio
    async def test_the_timeout_message_names_only_kirak_json(self):
        configure_hook_timeout(0.01)
        module = _module_with_hook(_slow_hook)
        seen = _Collect()
        module.logger.addHandler(seen)
        await module.run_hooks("posts", "after_create", {"id": 1}, {})
        message = next(m for m in seen.messages if "timed out" in m)
        assert "hook_timeout_seconds in kirak.json" in message
        assert "KIRAK_HOOK_TIMEOUT" not in message


class TestLogPath:
    def test_configured_directory_holds_the_shared_log(self, tmp_path):
        target = tmp_path / "configured"
        configure_log_path(str(target))
        BaseModule(slug="log-test")
        assert (target / DEFAULT_LOG_FILENAME).exists()

    def test_the_environment_variable_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LOG_PATH", str(tmp_path / "from-env"))
        configure_log_path(str(tmp_path / "from-config"))
        BaseModule(slug="log-test")
        assert (tmp_path / "from-config" / DEFAULT_LOG_FILENAME).exists()
        assert not (tmp_path / "from-env").exists()

    def test_without_a_setting_logs_go_under_the_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.setattr(base_module, "_log_dir", None)
        monkeypatch.chdir(tmp_path)
        BaseModule(slug="log-test")
        assert (tmp_path / "logs" / DEFAULT_LOG_FILENAME).exists()


def _kirak(tmp_path, manifest):
    (tmp_path / "models.json").write_text("{}")
    (tmp_path / "kirak.json").write_text(json.dumps({"version": "1", **manifest}))
    return Kirak(app=FastAPI(), models_path=str(tmp_path / "models.json"))


class TestKirakAppliesTheManifest:
    @pytest.fixture(autouse=True)
    def _in_project_root(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)  # kirak.json is read from the directory the app starts in

    def test_values_from_kirak_json_are_applied(self, tmp_path):
        _kirak(tmp_path, {"hook_timeout_seconds": 0.7, "log_path": str(tmp_path / "app-logs")})
        assert base_module._hook_timeout_seconds == 0.7
        assert base_module._log_dir == str(tmp_path / "app-logs")

    def test_defaults_apply_when_kirak_json_says_nothing(self, tmp_path):
        _kirak(tmp_path, {})
        assert base_module._hook_timeout_seconds == 5.0
        assert base_module._log_dir == "logs"
        assert base_module._log_output == "file"

    def test_log_output_from_kirak_json_is_applied(self, tmp_path):
        _kirak(tmp_path, {"log_output": "stdout"})
        assert base_module._log_output == "stdout"

    def test_log_level_from_kirak_json_is_applied_to_module_loggers(self, tmp_path):
        _kirak(tmp_path, {"log_level": "WARNING"})
        assert base_module._log_level == logging.WARNING
        assert BaseModule(slug="settings-level").logger.level == logging.WARNING

    def test_log_level_defaults_to_info(self, tmp_path):
        _kirak(tmp_path, {})
        assert base_module._log_level == logging.INFO

    def test_kirak_json_wins_over_environment_variables(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_HOOK_TIMEOUT", "99")
        monkeypatch.setenv("LOG_PATH", str(tmp_path / "from-env"))
        _kirak(tmp_path, {"hook_timeout_seconds": 0.7, "log_path": str(tmp_path / "from-config")})
        assert base_module._hook_timeout_seconds == 0.7
        assert base_module._log_dir == str(tmp_path / "from-config")

    def test_kirak_no_longer_writes_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KIRAK_HOOK_TIMEOUT", raising=False)
        monkeypatch.delenv("LOG_PATH", raising=False)
        _kirak(tmp_path, {"hook_timeout_seconds": 0.7})
        import os
        assert "KIRAK_HOOK_TIMEOUT" not in os.environ
        assert "LOG_PATH" not in os.environ
