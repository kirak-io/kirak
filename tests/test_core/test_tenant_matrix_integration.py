# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tenant plan step 8: reads and writes through dispatch, with the membership lookup, on live
MySQL, PostgreSQL and SQLite. Reads with no, one and several memberships, a client filter that
narrows but cannot widen, an OR condition that stays in the caller's tenants, writes to another
tenant's row that match nothing, tenant_roles, GraphQL queries and joins, and the
membership table's own rules.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import TENANT_MEMBERS_MODEL, tenant_models
from kirak.core.context import as_system, user_context
from kirak.core.exceptions import PermissionDenied
from kirak.core.tenants import TenantLookup
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

ANYONE = [{"role": "*"}]
APP_MODELS = {
    "companies": {
        "table": "tm_companies", "id_type": "integer", "tenant": {"self": True, "creator_role": "owner"},
        "schema": {"name": {"type": "string", "max_length": 50, "required": True}},
        "access": {"fetch": ANYONE, "search": ANYONE, "create": ANYONE},
    },
    "projects": {
        "table": "tm_projects", "id_type": "integer", "tenant": "company_id",
        "schema": {
            "company_id": {"type": "integer", "required": True, "foreign_key": True,
                           "relationship": {"model": "companies", "foreign_key": "id"}},
            "name": {"type": "string", "max_length": 50, "required": True},
            "owner_id": {"type": "uuid"},
            "is_public": {"type": "boolean", "default": False},
        },
        "indexes": [{"columns": ["company_id"]}],
        "access": {
            "fetch": [{"role": "system"}, {"role": "*", "condition": "owner_id = {user_id} OR is_public = TRUE"}],
            "search": ANYONE, "create": ANYONE, "update": ANYONE,
            "destroy": [{"role": "*", "tenant_roles": ["owner"]}],
        },
    },
}
MODELS = {**APP_MODELS, TENANT_MEMBERS_MODEL: {**tenant_models(APP_MODELS)[TENANT_MEMBERS_MODEL], "table": "tm_members"}}
TABLES = [config["table"] for config in MODELS.values()]

ALICE = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}   # owner of Acme (default), member of Globex
BOB = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}     # owner of Initech
CAROL = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}   # in no tenant
DAVE = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004"}    # member of Acme
GUEST = {"role": "guest"}


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)


async def _drop_tables(db):
    for table in TABLES:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")


@pytest_asyncio.fixture(params=ENGINES)
async def kirak(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _drop_tables(db)
    for name, config in MODELS.items():
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    engine.tenant_lookup = TenantLookup(engine)
    with as_system():
        for name in ("Acme", "Globex", "Initech"):
            await engine.create("companies", {"name": name})
        await engine.create("projects", {"company_id": 1, "name": "a1", "owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})
        await engine.create("projects", {"company_id": 2, "name": "g1", "owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "is_public": True})
        await engine.create("projects", {"company_id": 3, "name": "i1", "owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "is_public": True})
        await engine.create("projects", {"company_id": 2, "name": "g2", "owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"})
        for user_id, tenant_id, role, default in [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 1, "owner", True), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 2, "member", False),
                                                  ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", 3, "owner", True), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004", 1, "member", True)]:
            await engine.create(TENANT_MEMBERS_MODEL, {"user_id": user_id, "tenant_id": tenant_id,
                                                       "role": role, "is_default": default})
    yield engine
    await _drop_tables(db)
    await db.disconnect()


async def _fetch(engine, caller, model, where=None):
    with user_context(caller):
        return (await engine.fetch(model, where or {})).get("data") or []


async def _names(engine, caller, model="projects", where=None):
    return sorted(row["name"] for row in await _fetch(engine, caller, model, where))


async def _all_projects(engine):
    with as_system():
        return sorted(row["name"] for row in (await engine.fetch("projects", {})).get("data") or [])


async def test_reads_with_several_one_and_no_memberships(kirak):
    # The OR condition (own or public) is limited to the caller's tenants: Initech's public i1 is not Alice's.
    assert await _names(kirak, ALICE) == ["a1", "g1"]
    assert await _names(kirak, BOB) == ["i1"]
    assert await _names(kirak, CAROL) == []
    assert await _names(kirak, GUEST) == []


async def test_the_tenant_table_lists_the_callers_tenants(kirak):
    assert await _names(kirak, ALICE, "companies") == ["Acme", "Globex"]
    assert await _names(kirak, CAROL, "companies") == []


async def test_a_client_filter_narrows_but_cannot_widen(kirak):
    assert await _names(kirak, ALICE, where={"company_id": 1}) == ["a1"]
    assert await _names(kirak, ALICE, where={"company_id": 3}) == []
    assert await _names(kirak, ALICE, where={"company_id__in": [1, 3]}) == ["a1"]


async def test_writes_to_another_tenants_row_match_nothing(kirak):
    with user_context(ALICE):
        await kirak.update("projects", {"id": 3}, {"name": "taken"})
        await kirak.destroy("projects", {"id": 3})
    assert "i1" in await _all_projects(kirak)
    assert "taken" not in await _all_projects(kirak)


async def test_tenant_roles_limit_a_write_to_tenants_with_that_role(kirak):
    with user_context(ALICE):
        await kirak.destroy("projects", {"id": 2})   # Globex: Alice is a member, not an owner
        await kirak.destroy("projects", {"id": 1})   # Acme: Alice owns it
    assert await _all_projects(kirak) == ["g1", "g2", "i1"]


async def test_graphql_query_and_join_stay_in_the_callers_tenants(kirak):
    with user_context(ALICE):
        result = await kirak.graphql({"query": "{ projects { name company_id { name } } }"})
    assert "errors" not in result, result
    rows = sorted((row["name"], (row["company_id"] or {}).get("name")) for row in result["data"]["projects"])
    # g2 is in Globex but neither Alice's nor public: the OR rule applies inside her tenants too.
    assert rows == [("a1", "Acme"), ("g1", "Globex")]
    with user_context(BOB):
        result = await kirak.graphql({"query": "{ companies { name } }"})
    assert [row["name"] for row in result["data"]["companies"]] == ["Initech"]


async def test_members_read_their_tenants_memberships_and_write_none(kirak):
    rows = await _fetch(kirak, ALICE, TENANT_MEMBERS_MODEL)
    assert sorted((row["user_id"], row["tenant_id"]) for row in rows) == [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 1), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 2), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004", 1)]
    assert sorted((r["user_id"], r["tenant_id"]) for r in await _fetch(kirak, DAVE, TENANT_MEMBERS_MODEL)) == [
        ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 1), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0004", 1)]
    with user_context(ALICE):
        with pytest.raises(PermissionDenied):
            await kirak.create(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", "tenant_id": 1, "role": "member"})
    assert await _fetch(kirak, CAROL, TENANT_MEMBERS_MODEL) == []


async def test_a_removed_membership_stops_access_on_the_next_call(kirak):
    with as_system():
        await kirak.destroy(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_id": 2})
    assert await _names(kirak, ALICE) == ["a1"]
