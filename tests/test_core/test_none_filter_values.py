# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A filter value of None is refused. In SQL "field = NULL" is true for no row, so
{"field": None} used to match nothing and say nothing; __is_null is how to ask for empty."""
import pytest

from kirak.core.context import set_user_context
from kirak.core.exceptions import ValidationError
from kirak.core.operations.graphql import _build_where_clauses
from kirak.core.utils.query_builder import build_or_clause, coerce_filter_value
from tests.db_engines import sqlite_engine

_ALL = [{"role": "*"}]
_OPERATIONS = ("fetch", "search", "count", "exists", "create", "update", "delete", "destroy", "restore")
MODELS = {"none_notes": {
    "table": "none_notes", "id_type": "integer", "soft_delete": True,
    "schema": {
        "name": {"type": "string", "searchable": True},
        "qty": {"type": "integer"},
        "due": {"type": "date"},
    },
    "access": {operation: _ALL for operation in _OPERATIONS},
}}
MODEL = MODELS["none_notes"]
REFUSED = "cannot be null"


@pytest.fixture
async def engine(tmp_path):
    engine = await sqlite_engine(tmp_path / "none.db", MODELS)
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    await engine.create("none_notes", {"name": "empty"})
    await engine.create("none_notes", {"name": "full", "qty": 1})
    yield engine
    await engine.db.disconnect()


@pytest.mark.parametrize("operator, value", [
    ("=", None), ("!=", None), (">", None), (">=", None), ("<", None), ("<=", None),
    ("LIKE", None), ("ILIKE", None), ("IN", None), ("IN", [1, None]), ("NOT IN", [1, None]),
    ("BETWEEN", [None, 5]), ("BETWEEN", (1, None)),
])
@pytest.mark.parametrize("field", ["name", "qty", "due", "id", "undeclared"])
def test_none_is_refused_for_every_operator(field, operator, value):
    with pytest.raises(ValidationError, match=REFUSED):
        coerce_filter_value(MODEL, field, operator, value)


@pytest.mark.parametrize("operator, suffix", [("=", "__is_null"), ("!=", "__is_not_null"), ("NOT IN", "__is_not_null")])
def test_the_message_names_the_null_filter_to_use(operator, suffix):
    with pytest.raises(ValidationError, match=f"qty{suffix}"):
        coerce_filter_value(MODEL, "qty", operator, None)


@pytest.mark.parametrize("operator", ["IS NULL", "IS NOT NULL"])
def test_the_null_checks_take_any_value(operator):
    assert coerce_filter_value(MODEL, "qty", operator, None) is None


@pytest.mark.parametrize("where", [{"qty": None}, {"qty": {"eq": None}}, {"qty": {"in": [1, None]}}])
def test_graphql_where_refuses_none(where):
    with pytest.raises(ValidationError, match=REFUSED):
        _build_where_clauses(where, MODEL, None, 0)


def test_an_or_group_refuses_none():
    with pytest.raises(ValidationError, match=REFUSED):
        build_or_clause([{"name": "full"}, {"qty": None}], MODEL, None, 0, ["name", "qty"])


@pytest.mark.parametrize("call", [
    lambda e, where: e.fetch("none_notes", where),
    lambda e, where: e.search("none_notes", "e", where),
    lambda e, where: e.count("none_notes", where),
    lambda e, where: e.exists("none_notes", where),
    lambda e, where: e.update("none_notes", where, {"name": "changed"}),
    lambda e, where: e.delete("none_notes", where),
    lambda e, where: e.restore("none_notes", where),
], ids=["fetch", "search", "count", "exists", "update", "delete", "restore"])
@pytest.mark.parametrize("where", [{"qty": None}, {"id": None}])
async def test_every_operation_refuses_none(engine, call, where):
    with pytest.raises(ValidationError, match=REFUSED):
        await call(engine, where)
    names = [row["name"] for row in (await engine.fetch("none_notes", order_by="id"))["data"]]
    assert names == ["empty", "full"]


@pytest.mark.parametrize("operation", ["delete", "destroy"])
async def test_the_chunked_id_path_refuses_none_and_removes_nothing(engine, operation):
    with pytest.raises(ValidationError, match=REFUSED):
        await getattr(engine, operation)("none_notes", {"id__in": [1, None]})
    assert (await engine.count("none_notes"))["data"]["count"] == 2


async def test_is_null_finds_the_empty_rows(engine):
    rows = (await engine.fetch("none_notes", {"qty__is_null": True}))["data"]
    assert [row["name"] for row in rows] == ["empty"]
