# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A database driver that is not installed names the step that fixes it, the project's own
install when its pyproject.toml already asks for the driver."""
import builtins

import pytest

from kirak.core.database.factory import blocked_driver_message, create_database_driver, missing_driver_message


def _project(tmp_path, monkeypatch, dependencies):
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "app"\ndependencies = {dependencies!r}\n'.replace("'", '"'), encoding="utf-8")
    monkeypatch.chdir(tmp_path)


def test_a_project_that_asks_for_the_driver_is_told_to_install_itself(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, ["kirak[ai, mysql]>=0.1"])
    message = missing_driver_message("MySQL", "asyncmy", "mysql")
    assert "asyncmy" in message
    assert "pip install -e ." in message and "kirak[mysql]" in message


def test_without_it_the_extra_is_named(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, ["kirak[ai]"])
    assert missing_driver_message("PostgreSQL", "asyncpg", "postgres").endswith('pip install "kirak[postgres]"')


def test_no_pyproject_names_the_extra(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert 'pip install "kirak[mysql]"' in missing_driver_message("MySQL", "asyncmy", "mysql")


def test_an_unreadable_pyproject_names_the_extra(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("[project\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert 'pip install "kirak[mysql]"' in missing_driver_message("MySQL", "asyncmy", "mysql")


@pytest.mark.parametrize("db_type,module,extra", [("mysql", "mysql", "mysql"), ("postgres", "postgres", "postgres")])
def test_the_factory_raises_it(tmp_path, monkeypatch, db_type, module, extra):
    _project(tmp_path, monkeypatch, [f"kirak[{extra}]"])
    real_import = builtins.__import__

    def no_driver(name, *args, **kwargs):
        if name.endswith(f"drivers.{module}"):
            raise ImportError(f"No module named '{module}'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_driver)
    with pytest.raises(ImportError, match=r"pip install -e \."):
        create_database_driver(db_type, {})


@pytest.mark.parametrize("db_type,module,engine,package", [
    ("mysql", "mysql", "MySQL", "asyncmy"),
    ("postgres", "postgres", "PostgreSQL", "asyncpg"),
])
def test_a_windows_dll_block_names_application_control(tmp_path, monkeypatch, db_type, module, engine, package):
    _project(tmp_path, monkeypatch, [f"kirak[{db_type}]"])
    real_import = builtins.__import__

    def dll_blocked(name, *args, **kwargs):
        if name.endswith(f"drivers.{module}"):
            raise ImportError("DLL load failed while importing protocol: An Application Control policy has blocked this file.")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", dll_blocked)
    with pytest.raises(ImportError, match="Application Control"):
        create_database_driver(db_type, {})


def test_blocked_driver_message_names_package_and_fix():
    msg = blocked_driver_message("MySQL", "asyncmy")
    assert "asyncmy" in msg
    assert "Application Control" in msg
    assert "user-profile" in msg
