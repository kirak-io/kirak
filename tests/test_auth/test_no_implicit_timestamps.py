# SPDX-License-Identifier: Apache-2.0
"""The auth operations do not pass created_at / updated_at to create or update.

Kirak owns those columns: the database sets created_at, and update adds updated_at. They are read-only for
every role, so create and update skip them and log a WARNING for each, on every sign-up and password reset.
"""
import ast
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

import kirak.auth
from kirak.auth.operations.register import _register

IMPLICIT = {"created_at", "updated_at"}
WRITES = {"create", "update", "upsert"}


def _writes_of_implicit_columns():
    """(file, line, column) of every kirak.create / update / upsert call under kirak/auth whose "data" dict
    names created_at or updated_at."""
    found = []
    for path in sorted(Path(kirak.auth.__file__).parent.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in WRITES):
                continue
            for params in call.args[1:]:
                if not isinstance(params, ast.Dict):
                    continue
                for key, value in zip(params.keys, params.values):
                    if not (isinstance(key, ast.Constant) and key.value == "data" and isinstance(value, ast.Dict)):
                        continue
                    for column in value.keys:
                        if isinstance(column, ast.Constant) and column.value in IMPLICIT:
                            found.append((path.name, call.lineno, column.value))
    return found


def test_no_auth_operation_writes_the_timestamp_columns():
    assert _writes_of_implicit_columns() == []


@pytest.fixture(autouse=True)
def verification_key(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())


async def test_register_sends_no_timestamp_columns_and_logs_no_warning(mock_auth, caplog):
    mock_auth.kirak.configure("exists", {"data": {"exists": False}})
    created = AsyncMock(return_value={"statusCode": 200, "data": {"id": 9}})
    mock_auth.kirak.create = created
    mock_auth.logger = logging.getLogger("kirak.test.timestamps")

    with caplog.at_level(logging.WARNING, logger="kirak.test.timestamps"):
        await _register(mock_auth, "users", {"email": "ts@example.com", "password": "StrongPass123!"})

    data = created.await_args.args[1]
    assert IMPLICIT.isdisjoint(data)
    assert "email" in data and "is_active" in data
    assert [r for r in caplog.records if "not writable" in r.getMessage()] == []
