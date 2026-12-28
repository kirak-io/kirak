# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Restore undeletes soft-deleted rows: PATCH /{model}/restore reads its JSON body, clears
deleted_at, changes only the fields sent (data is optional) and leaves live rows alone.

It used to pass the Request object instead of the body (every call: "No restore data
provided"), never cleared deleted_at, and filled every unsent field with its default."""
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from kirak.core.crud_router import get_router
from kirak.core.exceptions import ValidationError
from kirak.core.operations.restore import _restore
from kirak.kirak_instance import create_app

PRODUCTS = {
    "table": "products", "id_type": "integer",
    "soft_delete": True,
    "schema": {
        "name": {"type": "string"},
        "stock": {"type": "integer", "default": 0},
        "is_active": {"type": "boolean", "default": True},
    },
    "access": {"restore": [{"role": "admin"}]},
}
ADMIN = {"role": "admin", "user_id": 1}


class _RecordingKirak:
    def __init__(self):
        self.models = {"widgets": {}}
        self.db = None
        self.calls = []

    async def dispatch(self, model, operation, params):
        self.calls.append((model, params))
        return {"statusCode": 200, "status": "success", "message": "ok",
                "data": {"restored_count": 1}, "pagination": None}


def test_the_route_passes_the_json_body():
    kirak = _RecordingKirak()
    app = create_app(title="t")
    app.include_router(get_router(kirak))
    response = TestClient(app).patch("/widgets/restore", json={"where": {"id": 3}})
    assert response.status_code == 200
    assert kirak.calls == [("widgets", {"where": {"id": 3}})]


class _Cursor:
    def __init__(self, executed):
        self.executed = executed
        self.rowcount = 1

    async def execute(self, sql, params=None):
        self.executed.append((sql, params))


def _kirak(executed):
    @asynccontextmanager
    async def cursor():
        yield _Cursor(executed)

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(cursor=cursor)

    return SimpleNamespace(models={"products": PRODUCTS}, db=SimpleNamespace(dialect=None, acquire=acquire),
                           logger=logging.getLogger("test"), manifest=SimpleNamespace(cache=None))


async def _restore_sql(params):
    executed = []
    result = await _restore(_kirak(executed), "products", params, ADMIN)
    return executed[0], result


async def test_a_plain_restore_clears_deleted_at_on_deleted_rows_only():
    (sql, params), result = await _restore_sql({"where": {"id": 3}})
    assert sql.startswith('UPDATE "products" SET "deleted_at" = %s, "updated_at" = %s WHERE ')
    assert sql.endswith(" AND deleted_at IS NOT NULL")
    assert params[0] is None and params[-1] == 3
    assert result["data"] == {"restored_count": 1}


async def test_unsent_fields_keep_their_values():
    (sql, _), _ = await _restore_sql({"where": {"id": 3}})
    assert "stock" not in sql and "is_active" not in sql


async def test_fields_sent_in_data_are_changed_too():
    (sql, params), _ = await _restore_sql({"where": {"id": 3}, "data": {"stock": "45"}})
    assert '"stock" = %s' in sql and 45 in params


async def test_deleted_at_in_data_is_refused():
    # Restore clears deleted_at itself; it is not a field the caller writes.
    with pytest.raises(ValidationError, match="No valid fields to restore"):
        await _restore_sql({"where": {"id": 3}, "data": {"deleted_at": None}})


async def test_data_with_no_writable_field_is_refused():
    with pytest.raises(ValidationError, match="No valid fields to restore"):
        await _restore_sql({"where": {"id": 3}, "data": {"nope": 1}})


async def test_a_where_filter_is_required():
    with pytest.raises(ValidationError, match="requires 'where' filters"):
        await _restore_sql({"data": {"stock": 1}})
