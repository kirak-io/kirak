# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A GraphQL mutation's where reaches SQL, and a write never falls back to the row
condition alone. The SQL is recorded from a fake database; the integration twin is
test_mutation_where_integration.py."""
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import ValidationError
from kirak.core.manifest import KirakManifest
from kirak.core.operations.delete import _delete
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.graphql import MutationExecutor
from kirak.core.operations.update import _update

_ACCESS = {op: [{"role": "user", "condition": "owner_id = {user_id}"}]
           for op in ("fetch", "update", "delete", "destroy", "restore")}
_SCHEMA = {"owner_id": {"type": "integer"}, "title": {"type": "string"}}
_MODELS = {
    "notes": {"table": "notes", "id_type": "integer", "soft_delete": True, "schema": _SCHEMA, "access": _ACCESS},
    "hard": {"table": "hard", "id_type": "integer", "schema": _SCHEMA, "access": _ACCESS},
}
_USER = {"id": 7, "user_id": 7, "role": "user", "token": None}


class _Cursor:
    rowcount = 1

    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=()):
        self.log.append((sql, tuple(params)))

    async def fetchone(self):
        return None

    async def fetchall(self):
        return [{"id": 42}]


class _Conn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _Cursor(self.log)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return self


class _Db:
    dialect = None

    def __init__(self):
        self.log = []

    def acquire(self):
        return _Conn(self.log)


def _kirak():
    k = MagicMock()
    k.models = _MODELS
    k.logger = MagicMock()
    k.db = _Db()
    k.manifest = KirakManifest()

    async def passthrough(model, hook, payload, user):
        return payload
    k.run_hooks = passthrough
    return k


def _writes(k):
    return [(sql, params) for sql, params in k.db.log if sql.startswith(("UPDATE", "DELETE"))]


@pytest.mark.asyncio
async def test_graphql_delete_where_filters_on_the_given_row():
    k = _kirak()
    await MutationExecutor(k, _USER)._do_delete("notes", {"where": {"id": 42}})
    [(sql, params)] = _writes(k)
    assert '"id" = %s' in sql and '"owner_id" = %s' in sql
    assert params[1:] == (7, 42)


@pytest.mark.asyncio
async def test_graphql_destroy_where_with_operator():
    k = _kirak()
    await MutationExecutor(k, _USER)._do_destroy("hard", {"where": {"id": {"in": [41, 42]}}})
    [(sql, params)] = _writes(k)
    # An id__in filter alone runs as a bulk destroy: the ids are bound first.
    assert 'id IN (%s, %s)' in sql and '"owner_id" = %s' in sql and sorted(params) == [7, 41, 42]


@pytest.mark.asyncio
async def test_graphql_update_where_with_operator():
    k = _kirak()
    await MutationExecutor(k, _USER)._do_update("notes", {"where": {"id": {"gt": 40}}, "input": {"title": "x"}}, [])
    sql, params = _writes(k)[0]
    assert '"id" > %s' in sql and params[-1] == 40


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [{"bogus": 1}, {"id": 42, "bogus": 1}, {"id": {"near": 42}}, "id=42"])
@pytest.mark.parametrize("operation", ["_do_delete", "_do_destroy"])
async def test_graphql_unknown_where_is_refused(operation, where):
    k = _kirak()
    model = "notes" if operation == "_do_delete" else "hard"
    with pytest.raises(ValidationError):
        await getattr(MutationExecutor(k, _USER), operation)(model, {"where": where})
    assert _writes(k) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,model,params", [
    (_delete, "notes", {"where": {"bogus": 1}}),
    (_destroy, "hard", {"where": {"bogus": 1}}),
    (_update, "notes", {"where": {"bogus": 1}, "data": {"title": "x"}}),
])
async def test_rest_unknown_filters_only_do_not_fall_back_to_the_row_condition(operation, model, params):
    k = _kirak()
    with pytest.raises(ValidationError):
        await operation(k, model, params, _USER)
    assert _writes(k) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,model", [(_delete, "notes"), (_destroy, "hard")])
async def test_bulk_ids_sql_order_matches_bound_values(operation, model):
    """MySQL binds %s by position: the ids are bound before the row condition's value."""
    k = _kirak()
    await operation(k, model, {"where": {"id__in": [42]}}, _USER)
    [(sql, params)] = _writes(k)
    assert sql.index("id IN") < sql.index('"owner_id"')
    assert params[-2:] == (42, 7)
