# SPDX-License-Identifier: Apache-2.0
"""Plugging in a database driver with register_database_driver."""
from kirak.core.database import factory
from kirak.core.database.factory import create_database_driver, register_database_driver
from kirak.core.database.drivers.sqlite import SQLiteDriver


def test_a_registered_driver_replaces_kiraks_own(monkeypatch):
    monkeypatch.setattr(factory, "_registered", {})
    made = []
    register_database_driver("SQLite", lambda config: made.append(config) or "driver")
    assert create_database_driver("sqlite", {"database": "DB"}) == "driver"
    assert made == [{"database": "DB"}]


def test_without_one_kiraks_own_driver_is_used(monkeypatch):
    monkeypatch.setattr(factory, "_registered", {})
    assert isinstance(create_database_driver("sqlite", {"database": "x.db"}), SQLiteDriver)
