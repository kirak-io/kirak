# SPDX-License-Identifier: Apache-2.0
"""Database errors name their cause once: the drivers already put it in the message."""
import asyncmy
import asyncpg
import pytest

from kirak.core.database.exceptions import ConnectionError, DatabaseError, wrap_database_error
from kirak.core.database.factory import create_database_driver

REFUSED = "[Errno 111] Connect call failed ('127.0.0.1', 1)"


def _refuse(*args, **kwargs):
    raise ConnectionRefusedError(111, "Connect call failed ('127.0.0.1', 1)")


@pytest.mark.parametrize("db_type, module", [("postgres", asyncpg), ("mysql", asyncmy)])
async def test_a_refused_connection_names_its_cause_once(monkeypatch, db_type, module):
    monkeypatch.setattr(module, "create_pool", _refuse)
    driver = create_database_driver(db_type, {"host": "127.0.0.1", "port": 1, "database": "app"})
    with pytest.raises(ConnectionError) as info:
        await driver.connect()
    assert str(info.value).count("Connect call failed") == 1
    assert REFUSED in str(info.value)
    assert isinstance(info.value.original_error, ConnectionRefusedError)


async def test_a_sqlite_file_that_cannot_be_opened_names_its_cause_once(tmp_path):
    driver = create_database_driver("sqlite", {"database": str(tmp_path / "missing" / "app.db")})
    with pytest.raises(ConnectionError) as info:
        await driver.connect()
    assert str(info.value).count("unable to open database file") == 1


def test_a_wrapped_driver_error_names_its_cause_once():
    error = wrap_database_error(ValueError("syntax error at or near \"FORM\""), "postgres")
    assert str(error) == "syntax error at or near \"FORM\""
    assert isinstance(error.original_error, ValueError)


def test_an_error_without_a_cause_is_its_message():
    assert str(DatabaseError("Database pool not initialized.")) == "Database pool not initialized."
