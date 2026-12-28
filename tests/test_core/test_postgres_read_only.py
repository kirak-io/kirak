# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
A write on a read-only PostgreSQL database (SQLSTATE 25006, set by a hosting
platform when the database is over its size quota) answers a clear 403, not a 500.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.database.drivers.postgres import PostgresCursor
from kirak.core.exceptions import DatabaseReadOnlyError, DatabaseWriteDeniedError, KirakException


class _ReadOnlyRefusal(Exception):
    sqlstate = "25006"


def _cursor(error: Exception) -> PostgresCursor:
    connection = MagicMock()
    connection.execute = AsyncMock(side_effect=error)
    connection.fetch = AsyncMock(side_effect=error)
    return PostgresCursor(connection)


async def test_a_write_on_a_read_only_database_raises_database_read_only():
    cursor = _cursor(_ReadOnlyRefusal("cannot execute INSERT in a read-only transaction"))
    with pytest.raises(DatabaseReadOnlyError) as caught:
        await cursor.execute("INSERT INTO notes (title) VALUES ($1)", ("a",))
    assert isinstance(caught.value, KirakException)
    assert caught.value.status_code == 403
    assert caught.value.code == "DATABASE_READ_ONLY"


async def test_a_returning_write_on_a_read_only_database_raises_database_read_only():
    cursor = _cursor(_ReadOnlyRefusal("cannot execute UPDATE in a read-only transaction"))
    with pytest.raises(DatabaseReadOnlyError):
        await cursor.execute("UPDATE notes SET title = $1 RETURNING id", ("a",))


class _PrivilegeRefusal(Exception):
    sqlstate = "42501"


async def test_a_write_the_role_may_not_make_raises_database_write_denied():
    """A host can make an app read-only by revoking its role's writes; behind a pooler
    that is the only form that holds (PgBouncer resets default_transaction_read_only)."""
    cursor = _cursor(_PrivilegeRefusal("permission denied for table notes"))
    with pytest.raises(DatabaseWriteDeniedError) as caught:
        await cursor.execute("INSERT INTO notes (title) VALUES ($1) RETURNING id", ("a",))
    assert (caught.value.status_code, caught.value.code) == (403, "DATABASE_WRITE_DENIED")


@pytest.mark.parametrize("query", ["UPDATE notes SET title = $1", "  delete FROM notes WHERE id = $1"])
async def test_every_write_verb_is_a_denied_write(query):
    with pytest.raises(DatabaseWriteDeniedError):
        await _cursor(_PrivilegeRefusal("permission denied for table notes")).execute(query, ("a",))


async def test_a_read_the_role_may_not_make_is_unchanged():
    """A missing SELECT grant is a setup error, not a refused write."""
    cursor = _cursor(_PrivilegeRefusal("permission denied for table notes"))
    with pytest.raises(Exception) as caught:
        await cursor.execute("SELECT * FROM notes", ())
    assert not isinstance(caught.value, (DatabaseWriteDeniedError, KirakException))


async def test_other_database_errors_are_unchanged():
    cursor = _cursor(RuntimeError("boom"))
    with pytest.raises(Exception) as caught:
        await cursor.execute("INSERT INTO notes (title) VALUES ($1)", ("a",))
    assert not isinstance(caught.value, DatabaseReadOnlyError)
