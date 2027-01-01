# SPDX-License-Identifier: Apache-2.0
"""A field the caller may not write (access.fields) is still written when a before_create or
before_update hook sets it -- a computed total, a status the app sets. The caller's own value
for such a field is refused as before. On a real database (SQLite)."""
import pytest

from kirak.core.context import as_system, user_context
from kirak.core.exceptions import KirakException, ValidationError
from kirak.core.hook_fields import hook_written_fields, written_fields
from tests.db_engines import sqlite_engine

_ANYONE = [{"role": "system"}, {"role": "user"}]
MODELS = {
    "orders": {
        "table": "orders",
        "schema": {
            "quantity": {"type": "integer", "required": True},
            "total_price": {"type": "integer", "required": True},
            "status": {"type": "string", "default": "pending"},
        },
        "access": {
            **{op: _ANYONE for op in ("fetch", "search", "count", "create", "update", "upsert")},
            "fields": {"total_price": {"write": []}, "status": {"write": ["admin", "system"]}},
        },
    },
}
USER = {"user_id": 1, "role": "user", "token": None}


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    yield engine
    await engine.db.disconnect()


async def _order(kirak, order_id):
    with as_system():
        return (await kirak.fetch("orders", {"id": order_id}))["data"][0]


def _priced(payload):
    data = payload["data"]
    payload["data"] = {**data, "total_price": data["quantity"] * 10}
    return payload


async def test_a_before_create_hook_writes_a_field_the_caller_may_not(kirak):
    kirak.on("orders").hook("before_create")(_priced)
    with user_context(USER):
        created = await kirak.create("orders", {"quantity": 2})
    assert (await _order(kirak, created["data"]["id"]))["total_price"] == 20


async def test_the_hook_value_wins_over_one_the_caller_sent(kirak):
    kirak.on("orders").hook("before_create")(_priced)
    with user_context(USER):
        created = await kirak.create("orders", {"quantity": 3, "total_price": 1})
    assert (await _order(kirak, created["data"]["id"]))["total_price"] == 30


async def test_without_a_hook_the_callers_value_is_still_refused(kirak):
    kirak.on("orders").hook("before_create")(lambda payload: payload)  # leaves total_price alone
    with user_context(USER), pytest.raises(KirakException):
        await kirak.create("orders", {"quantity": 1, "total_price": 5})


async def test_a_before_update_hook_writes_a_locked_status(kirak):
    with as_system():
        created = await kirak.create("orders", {"quantity": 1, "total_price": 10})

    def confirmed(payload):
        payload["data"] = {**payload["data"], "status": "confirmed"}
        return payload

    kirak.on("orders").hook("before_update")(confirmed)
    with user_context(USER):
        await kirak.update("orders", {"id": created["data"]["id"]}, {"quantity": 4})
    order = await _order(kirak, created["data"]["id"])
    assert (order["quantity"], order["status"]) == (4, "confirmed")
    assert hook_written_fields() == frozenset()


def test_written_fields_are_the_ones_the_hooks_added_or_changed():
    before = {"a": 1, "b": 2}
    assert written_fields(before, {"data": {"a": 1, "b": 3, "c": 4}}) == {"b", "c"}
    assert written_fields([{"a": 1}], {"data": [{"a": 1, "t": 2}]}) == {"t"}
    assert written_fields(None, {"data": {"a": 1}}) == frozenset()


def _reads_data(payload):
    payload["data"].get("quantity")
    return payload


@pytest.mark.parametrize("body", [{}, {"data": None}, {"quantity": 1}], ids=["no body", "null", "fields outside data"])
@pytest.mark.parametrize("operation", ["create", "update", "upsert"])
async def test_a_write_without_data_is_a_400_when_a_hook_reads_the_data(kirak, operation, body):
    kirak.on("orders").hook("before_" + operation)(_reads_data)
    with as_system(), pytest.raises(ValidationError):
        await kirak._run_operation("orders", operation, body, {"role": "system"})


@pytest.mark.parametrize("operation", ["create", "update", "upsert"])
async def test_data_that_is_not_a_record_is_refused_before_the_hooks(kirak, operation):
    kirak.on("orders").hook("before_" + operation)(_reads_data)
    with as_system(), pytest.raises(ValidationError, match="'data' must be"):
        await kirak._run_operation("orders", operation, {"data": "text"}, {"role": "system"})


async def test_a_hook_can_fill_in_a_create_sent_without_data(kirak):
    def filled(payload):
        payload["data"].update(quantity=1, total_price=10)
        return payload

    kirak.on("orders").hook("before_create")(filled)
    body = {}
    created = await kirak._run_operation("orders", "create", body, USER)
    assert (await _order(kirak, created["data"]["id"]))["total_price"] == 10
    assert body == {}
