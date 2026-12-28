# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak.graphql() with admin_models, as the admin GraphQL route runs it: only the internal
models the key's admin:models scopes open as root fields, queries only, at most
ADMIN_LIMIT_CAP rows per root field, and no join into an internal model the scopes do not
open. Counts and charts on Kirak's internal models need their search rule (admin, system)."""
import json
from pathlib import Path

import pytest

from kirak.core.context import as_system, user_context
from kirak.core.exceptions import NotFoundError, PermissionDenied, ValidationError
from kirak.core.operations.graphql import ADMIN_LIMIT_CAP
from tests.db_engines import sqlite_engine

PACKAGE = Path(__file__).parents[2] / "kirak"
_AUTH = json.loads((PACKAGE / "auth" / "auth_models.json").read_text())
_PAYMENTS = json.loads((PACKAGE / "payments" / "payments_models.json").read_text())
_ADMIN_FETCH = {"fetch": [{"role": "admin"}], "search": [{"role": "admin"}], "create": [{"role": "system"}]}
MODELS = {
    "users": _AUTH["users"],
    "auth_tokens": _AUTH["auth_tokens"],
    "transactions": _PAYMENTS["transactions"],
    # A project's internal model joining another internal model.
    "secrets": {"table": "secrets", "internal": True, "schema": {"body": {"type": "string"}},
                "access": _ADMIN_FETCH},
    "notes": {"table": "notes", "internal": True, "access": _ADMIN_FETCH, "schema": {
        "title": {"type": "string"},
        "secret_id": {"type": "uuid", "foreign_key": True,
                      "relationship": {"model": "secrets", "foreign_key": "id"}},
    }},
    "orders": {"table": "orders", "schema": {"total": {"type": "integer"}},
               "access": {"fetch": [{"role": "*"}], "create": [{"role": "system"}]}},
}
ADMIN = {"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}
USER_ID = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    with as_system():
        await engine.create("users", {"email": "a@x.test", "password": "x", "role": "user"})
        for status in ("paid", "paid", "failed"):
            await engine.create("transactions", {
                "user_id": USER_ID, "payment_status": status, "transaction_type": "one_time",
                "amount": 10, "net_amount": 10, "payment_service": "stripe",
            })
        secret = (await engine.create("secrets", {"body": "hidden"}))["data"]["id"]
        await engine.create("notes", {"title": "n1", "secret_id": secret})
        await engine.create("orders", {"total": 5})
    yield engine
    await engine.db.disconnect()


async def _query(kirak, query, admin_models, caller=ADMIN):
    with user_context(caller):
        return (await kirak.graphql({"query": query, "admin_models": admin_models}))["data"]


async def test_a_scoped_model_is_readable(kirak):
    data = await _query(kirak, "{ transactions(limit: 5) { payment_status } }", ["transactions"])
    assert len(data["transactions"]) == 3


@pytest.mark.parametrize("root", ["users", "orders", "auth_tokens", "nope"])
async def test_a_model_outside_the_scopes_is_not_found(kirak, root):
    with pytest.raises(NotFoundError):
        await _query(kirak, f"{{ {root} {{ id }} }}", ["transactions"])


async def test_mutations_are_refused(kirak):
    with pytest.raises(PermissionDenied, match="queries only"):
        await _query(kirak, 'mutation { createTransactions(input: {amount: 1}) { id } }', ["transactions"])


async def test_the_limit_is_capped(kirak):
    ok = f"{{ transactions(limit: {ADMIN_LIMIT_CAP}) {{ id }} }}"
    assert len((await _query(kirak, ok, ["transactions"]))["transactions"]) == 3
    with pytest.raises(ValidationError, match="at most"):
        await _query(kirak, f"{{ transactions(limit: {ADMIN_LIMIT_CAP + 1}) {{ id }} }}", ["transactions"])


async def test_counts_and_groups_on_an_internal_model(kirak):
    data = await _query(kirak, "{ transactions_aggregate { count } users_aggregate { count } }",
                        ["transactions", "users"])
    assert data["transactions_aggregate"]["count"] == 3
    assert data["users_aggregate"]["count"] == 1
    groups = (await _query(kirak, '{ transactions_aggregate(groupBy: ["payment_status"]) { count } }',
                           ["transactions"]))["transactions_aggregate"]
    assert {g["payment_status"]: g["count"] for g in groups} == {"paid": 2, "failed": 1}


async def test_a_join_into_an_unscoped_internal_model_is_dropped(kirak):
    query = "{ notes { title secret_id { body } } }"
    closed = (await _query(kirak, query, ["notes"]))["notes"][0]
    assert not isinstance(closed["secret_id"], dict)
    opened = (await _query(kirak, query, ["notes", "secrets"]))["notes"][0]
    assert opened["secret_id"]["body"] == "hidden"


async def test_without_admin_models_python_callers_reach_every_model(kirak):
    with user_context(ADMIN):
        data = (await kirak.graphql({"query": "{ users { id } orders { id } }"}))["data"]
    assert len(data["users"]) == 1 and len(data["orders"]) == 1


async def test_the_public_route_still_hides_internal_models(kirak):
    with user_context(ADMIN), pytest.raises(NotFoundError):
        await kirak.graphql({"query": "{ transactions { id } }", "public_only": True})
