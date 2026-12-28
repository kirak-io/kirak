# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The tenant table's writes on a database without transactions (tests/no_transaction_db.py): a
user's create inserts the tenant and the creator's membership in one batch(), the membership taking
the tenant's id from the engine's last-insert id (or from the id generated in Python for a uuid
table); a destroy deletes the tenants' memberships in the same batch(). Both apply or neither."""
from __future__ import annotations

import pytest

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import TENANT_MEMBERS_MODEL, tenant_models
from kirak.core.context import SYSTEM_USER
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import KirakException, PermissionDenied
from kirak.core.operations.create import _create
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.update import _update
from tests import no_transaction_db

ALICE = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_memberships": []}
_TASK_RULE = [{"role": "system"}, {"role": "user", "condition": "owner_id = {user_id} OR title = 'shared'"}]


def _models(id_type):
    companies = {
        "table": "companies",
        "tenant": {"self": True, "creator_role": "owner"},
        "schema": {"name": {"type": "string", "required": True}},
        "access": {op: [{"role": "user"}, {"role": "system"}] for op in ("fetch", "create", "destroy")},
    }
    companies["id_type"] = id_type
    key_type = "integer" if id_type == "integer" else "uuid"
    tasks = {
        "table": "tasks",
        "id_type": id_type,
        "tenant": "company_id",
        "schema": {
            "company_id": {"type": key_type, "required": True,
                           "relationship": {"model": "companies", "foreign_key": "id"}},
            "project_id": {"type": key_type, "relationship": {"model": "tasks", "foreign_key": "id"}},
            "owner_id": {"type": "uuid"},
            "title": {"type": "string"},
        },
        "indexes": [{"columns": ["company_id"]}],
        "access": {"fetch": _TASK_RULE, "update": _TASK_RULE, "create": [{"role": "system"}]},
    }
    app = {"companies": companies, "tasks": tasks}
    return {**app, **tenant_models(app)}


@pytest.fixture(params=["integer", "uuid"], ids=["integer", "uuid"])
async def engine(request, tmp_path):
    models = _models(request.param)
    db = no_transaction_db.driver(tmp_path / "db.sqlite")
    await db.connect()
    async with db.acquire() as conn:
        for name, config in models.items():
            for statement in generate_create_table(name, config, "sqlite").split(";\n"):
                if statement.strip():
                    await conn.execute(statement)
    yield CrudEngine(models=models, db_pool=db, auth=None)
    await db.disconnect()


async def _sql(engine, statement):
    async with engine.db.acquire() as conn:
        return await (await conn.execute(statement)).fetchall()


async def _new_company(engine, name, caller=ALICE):
    return (await _create(engine, "companies", {"data": {"name": name}}, caller))["data"]["id"]


async def test_a_user_create_writes_the_tenant_and_the_membership(engine):
    first = await _new_company(engine, "A")
    second = await _new_company(engine, "B", {**ALICE, "tenant_memberships": [
        {"tenant_id": first, "role": "owner", "is_default": True}]})
    rows = await _sql(engine, "SELECT user_id, tenant_id, role, is_default FROM auth_tenant_members ORDER BY is_default DESC")
    assert [(r["user_id"], r["tenant_id"], r["role"], bool(r["is_default"])) for r in rows] == [
        (ALICE["user_id"], first, "owner", True), (ALICE["user_id"], second, "owner", False)]


async def test_a_failing_membership_insert_leaves_no_tenant(engine):
    await _sql(engine, "DROP TABLE auth_tenant_members")
    with pytest.raises(KirakException):
        await _new_company(engine, "A")
    assert await _sql(engine, "SELECT id FROM companies") == []


async def test_destroy_deletes_the_memberships_in_the_same_batch(engine):
    kept = await _new_company(engine, "A")
    gone = [await _new_company(engine, name) for name in ("B", "C")]
    await _destroy(engine, "companies", {"where": {"id": gone[0]}}, SYSTEM_USER)
    await _destroy(engine, "companies", {"where": {"id__in": [gone[1]]}}, SYSTEM_USER)
    rows = await _sql(engine, "SELECT tenant_id FROM auth_tenant_members")
    assert [r["tenant_id"] for r in rows] == [kept]


async def test_a_failing_membership_delete_leaves_the_tenant(engine):
    company = await _new_company(engine, "A")
    await _sql(engine, "DROP TABLE auth_tenant_members")
    with pytest.raises(KirakException):
        await _destroy(engine, "companies", {"where": {"id__in": [company]}}, SYSTEM_USER)
    assert len(await _sql(engine, "SELECT id FROM companies")) == 1


async def test_a_guarded_update_keeps_a_row_with_its_parents_tenant(engine):
    """The parent's tenant and the row rule are both conditions of the one UPDATE."""
    a, b = [await _new_company(engine, name, SYSTEM_USER) for name in ("A", "B")]
    parent_b = (await _create(engine, "tasks", {"data": {"company_id": b, "title": "p"}}, SYSTEM_USER))["data"]["id"]
    task = (await _create(engine, "tasks", {"data": {"company_id": a, "owner_id": ALICE["user_id"]}}, SYSTEM_USER))["data"]["id"]
    alice = {**ALICE, "tenant_memberships": [{"tenant_id": a, "role": "owner", "is_default": True},
                                             {"tenant_id": b, "role": "member", "is_default": False}]}
    moved = await _update(engine, "tasks", {"where": {"id": task}, "data": {"project_id": parent_b}}, alice)
    assert moved["data"]["updated_count"] == 0
    with pytest.raises(PermissionDenied, match="outside your rows"):
        await _update(engine, "tasks", {"where": {"id": task}, "data": {"owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}}, alice)
