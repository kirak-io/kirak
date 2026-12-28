# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Writes on tenant models on live MySQL, PostgreSQL and SQLite: the tenant
a create gets, the read-only tenant column, relationships that stay inside the
tenant, and the tenant table's creator membership and destroy.

The caller dicts carry tenant_memberships as dispatch's lookup gives them; these tests call the
operations directly, so they do not depend on the lookup.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.builtin_models import TENANT_MEMBERS_MODEL, tenant_models
from kirak.core.context import SYSTEM_USER
from kirak.core.exceptions import KirakException, PermissionDenied, ValidationError
from kirak.core.operations.create import _create
from kirak.core.operations.delete import _delete
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.restore import _restore
from kirak.core.operations.update import _update
from kirak.core.operations.upsert import _upsert
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)


def _rules(*rules):
    return [rule if isinstance(rule, dict) else {"role": rule} for rule in rules]


_WRITES = ("fetch", "update", "upsert", "delete", "restore", "destroy")
APP_MODELS = {
    "companies": {
        "table": "tw_companies", "id_type": "integer",
        "tenant": {"self": True, "creator_role": "owner"},
        "soft_delete": True,
        "schema": {"name": {"type": "string", "max_length": 50, "required": True},
                   "user_id": {"type": "uuid"}},
        "access": {"fetch": _rules("user", "system"), "create": _rules("user", "system"),
                   "update": _rules("user", "system"), "delete": _rules("user", "system"),
                   "destroy": _rules("system"), "restore": _rules("system")},
    },
    "projects": {
        "table": "tw_projects", "id_type": "integer",
        "tenant": "company_id",
        "soft_delete": True,
        "schema": {
            "company_id": {"type": "integer", "required": True, "label": "Company",
                           "relationship": {"model": "companies", "foreign_key": "id"}},
            "name": {"type": "string", "max_length": 50, "label": "Name"},
            "code": {"type": "string", "max_length": 20, "unique": True},
            "title": {"type": "string", "max_length": 50},
        },
        "indexes": [{"columns": ["company_id", "name"], "unique": True}],
        "access": {**{op: _rules("user", "system") for op in _WRITES},
                   "create": _rules("user", "system", {"role": "lead", "tenant_roles": ["owner"]})},
    },
    "tasks": {
        "table": "tw_tasks", "id_type": "integer",
        "tenant": "company_id",
        "schema": {
            "company_id": {"type": "integer", "required": True,
                           "relationship": {"model": "companies", "foreign_key": "id"}},
            "project_id": {"type": "integer", "label": "Project",
                           "relationship": {"model": "projects", "foreign_key": "id"}},
            "billing_company_id": {"type": "integer", "label": "Billing company",
                                   "relationship": {"model": "companies", "foreign_key": "id"}},
            "owner_id": {"type": "uuid"},
            "title": {"type": "string", "max_length": 50},
        },
        "indexes": [{"columns": ["company_id"]}],
        "access": {**{op: _rules("user", "system") for op in _WRITES},
                   "create": _rules("user", "system", {"role": "owner_only", "condition": "owner_id = {user_id}"},
                                    {"role": "complex", "condition": "owner_id = {user_id} OR title IS NULL"})},
    },
}
MEMBERS = {**tenant_models(APP_MODELS)[TENANT_MEMBERS_MODEL], "table": "tw_members"}
MODELS = {**APP_MODELS, TENANT_MEMBERS_MODEL: MEMBERS}
TABLES = [config["table"] for config in MODELS.values()]


async def _sql(db, statement):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement)
            return await cur.fetchall() if statement.startswith("SELECT") else None


async def _drop_tables(db):
    for table in TABLES:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")


@pytest_asyncio.fixture(params=ENGINES)
async def engine(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    await _drop_tables(db)
    for name, config in MODELS.items():
        for statement in generate_create_table(name, config, request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)
    yield CrudEngine(models=MODELS, db_pool=db, auth=None)
    await _drop_tables(db)
    await db.disconnect()


async def _new(engine, model, data, caller=SYSTEM_USER):
    return (await _create(engine, model, {"data": data}, caller))["data"]["id"]


@pytest_asyncio.fixture
async def tenants(engine):
    """Companies A and B (Alice owns A, her default, and is a member of B) and C (not Alice's)."""
    return [await _new(engine, "companies", {"name": name}) for name in ("A", "B", "C")]


def _alice(a, b, role="user", default_a=True, default_b=False):
    return {"role": role, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_memberships": [
        {"tenant_id": a, "role": "owner", "is_default": default_a},
        {"tenant_id": b, "role": "member", "is_default": default_b},
    ]}


async def _company_of(engine, table, row_id):
    rows = await _sql(engine.db, f"SELECT company_id FROM {table} WHERE id = {int(row_id)}")
    return rows[0]["company_id"] if rows else None


async def _members(engine):
    rows = await _sql(engine.db, "SELECT user_id, tenant_id, role, is_default FROM tw_members ORDER BY id")
    return [(r["user_id"], r["tenant_id"], r["role"], bool(r["is_default"])) for r in rows]


async def _holders_of_code(engine, code):
    rows = await _sql(engine.db, f"SELECT company_id, name FROM {MODELS['projects']['table']} WHERE code = '{code}'")
    return [(r["company_id"], r["name"]) for r in rows]


async def _count(engine, table):
    return (await _sql(engine.db, f"SELECT COUNT(*) AS n FROM {table}"))[0]["n"]


class TestCreateTenant:
    """The tenant a create gets."""

    async def test_a_named_tenant_of_the_caller_is_kept(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"company_id": b, "title": "t"}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == b

    async def test_a_named_tenant_outside_the_callers_is_403(self, engine, tenants):
        a, b, c = tenants
        with pytest.raises(PermissionDenied):
            await _new(engine, "tasks", {"company_id": c, "title": "t"}, _alice(a, b))
        assert await _count(engine, "tw_tasks") == 0

    async def test_a_missing_tenant_is_the_default(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"title": "t"}, _alice(a, b, default_a=False, default_b=True))
        assert await _company_of(engine, "tw_tasks", task) == b

    async def test_without_a_default_the_only_tenant_is_used(self, engine, tenants):
        a, b, _ = tenants
        lead = _alice(a, b, role="lead", default_a=False)
        project = await _new(engine, "projects", {"name": "p"}, lead)
        assert await _company_of(engine, "tw_projects", project) == a

    async def test_a_default_the_rule_does_not_cover_is_not_used(self, engine, tenants):
        """tenant_roles ["owner"] covers A only: B, the default, is not the rule's."""
        a, b, _ = tenants
        lead = _alice(a, b, role="lead", default_a=False, default_b=True)
        project = await _new(engine, "projects", {"name": "p"}, lead)
        assert await _company_of(engine, "tw_projects", project) == a
        with pytest.raises(PermissionDenied):
            await _new(engine, "projects", {"name": "q", "company_id": b}, lead)

    async def test_without_a_default_and_several_tenants_is_400(self, engine, tenants):
        a, b, _ = tenants
        with pytest.raises(ValidationError, match="company_id"):
            await _new(engine, "tasks", {"title": "t"}, _alice(a, b, default_a=False))

    async def test_two_defaults_count_as_none(self, engine, tenants):
        a, b, _ = tenants
        with pytest.raises(ValidationError, match="company_id"):
            await _new(engine, "tasks", {"title": "t"}, _alice(a, b, default_a=True, default_b=True))

    async def test_a_caller_in_no_tenant_is_403(self, engine, tenants):
        for memberships in ([], None):
            caller = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "tenant_memberships": memberships}
            with pytest.raises(PermissionDenied):
                await _new(engine, "tasks", {"title": "t", "company_id": tenants[0]}, caller)

    async def test_system_writes_the_tenant_it_sends(self, engine, tenants):
        task = await _new(engine, "tasks", {"company_id": tenants[2], "title": "t"})
        assert await _company_of(engine, "tw_tasks", task) == tenants[2]
        with pytest.raises(ValidationError, match="Missing required"):
            await _new(engine, "tasks", {"title": "t"})


class TestBulkCreate:
    async def test_each_record_gets_its_tenant(self, engine, tenants):
        a, b, _ = tenants
        project_b = await _new(engine, "projects", {"company_id": b, "name": "p"})
        result = await _create(engine, "tasks", {"data": [
            {"title": "default"}, {"title": "named", "company_id": b}, {"title": "parent", "project_id": project_b},
        ]}, _alice(a, b))
        ids = result["data"]["inserted_ids"]
        assert [await _company_of(engine, "tw_tasks", i) for i in ids] == [a, b, b]

    async def test_one_bad_record_inserts_nothing(self, engine, tenants):
        a, b, c = tenants
        with pytest.raises(PermissionDenied):
            await _create(engine, "tasks", {"data": [{"title": "ok"}, {"title": "bad", "company_id": c}]}, _alice(a, b))
        project_c = await _new(engine, "projects", {"company_id": c, "name": "p"})
        with pytest.raises(ValidationError, match="Project"):
            await _create(engine, "tasks", {"data": [{"title": "ok"}, {"project_id": project_c}]}, _alice(a, b))
        assert await _count(engine, "tw_tasks") == 0

    async def test_allowed_without_a_condition_and_with_an_owner_condition(self, engine, tenants):
        a, b, _ = tenants
        owner = _alice(a, b, role="owner_only")
        result = await _create(engine, "tasks", {"data": [{"title": "x"}, {"title": "y"}]}, owner)
        assert result["data"]["inserted_count"] == 2
        rows = await _sql(engine.db, "SELECT owner_id, company_id FROM tw_tasks")
        assert {(r["owner_id"], r["company_id"]) for r in rows} == {("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", a)}

    async def test_refused_with_any_other_condition(self, engine, tenants):
        a, b, _ = tenants
        with pytest.raises(PermissionDenied, match="Bulk create"):
            await _create(engine, "tasks", {"data": [{"title": "x"}]}, _alice(a, b, role="complex"))

    async def test_a_duplicate_on_a_unique_index_is_a_failed_record(self, engine, tenants):
        """The pre-check covers unique indexes, not only unique fields."""
        a, b, _ = tenants
        await _new(engine, "projects", {"company_id": a, "name": "p"})
        result = await _create(engine, "projects", {"data": [
            {"company_id": a, "name": "p"}, {"company_id": b, "name": "p"},
        ]}, _alice(a, b))
        assert result["data"]["inserted_count"] == 1
        assert result["data"]["failed_records"][0]["error"] == "Validation failed for Name: Name 'p' already exists"


class TestTenantTable:
    async def test_a_user_create_adds_the_creators_membership(self, engine, tenants):
        a, b, _ = tenants
        first = await _new(engine, "companies", {"name": "D", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"},
                           {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "tenant_memberships": []})
        second = await _new(engine, "companies", {"name": "E"}, _alice(a, b))
        assert await _members(engine) == [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", first, "owner", True), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", second, "owner", False)]

    async def test_a_failing_membership_insert_leaves_no_tenant(self, engine, tenants):
        await _sql(engine.db, "DROP TABLE tw_members")
        with pytest.raises(KirakException):
            await _new(engine, "companies", {"name": "D"}, {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"})
        assert await _count(engine, "tw_companies") == 3

    async def test_a_system_create_adds_no_membership(self, engine, tenants):
        assert await _members(engine) == []

    async def test_a_role_without_a_create_rule_is_403(self, engine, tenants):
        with pytest.raises(PermissionDenied):
            await _new(engine, "companies", {"name": "D"}, {"role": "viewer", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"})

    async def test_bulk_create_is_400_but_for_system(self, engine, tenants):
        with pytest.raises(ValidationError, match="one tenant at a time"):
            await _create(engine, "companies", {"data": [{"name": "D"}]}, {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"})
        result = await _create(engine, "companies", {"data": [{"name": "D"}, {"name": "E"}]}, SYSTEM_USER)
        assert result["data"]["inserted_count"] == 2

    async def test_a_soft_delete_keeps_the_memberships_and_restore_is_systems(self, engine, tenants):
        a, b, _ = tenants
        company = await _new(engine, "companies", {"name": "D"}, _alice(a, b))
        owner = {**_alice(a, b), "tenant_memberships": [{"tenant_id": company, "role": "owner", "is_default": False}]}
        await _delete(engine, "companies", {"where": {"id": company}}, owner)
        assert len(await _members(engine)) == 1
        restored = await _restore(engine, "companies", {"where": {"id": company}}, SYSTEM_USER)
        assert restored["data"]["restored_count"] == 1

    async def test_destroy_deletes_the_tenants_memberships(self, engine, tenants):
        a, b, _ = tenants
        kept = await _new(engine, "companies", {"name": "D"}, _alice(a, b))
        gone = await _new(engine, "companies", {"name": "E"}, _alice(a, b))
        result = await _destroy(engine, "companies", {"where": {"id": gone}}, SYSTEM_USER)
        assert result["data"]["deleted_count"] == 1
        assert [m[1] for m in await _members(engine)] == [kept]

    async def test_bulk_destroy_deletes_every_destroyed_tenants_memberships(self, engine, tenants):
        a, b, _ = tenants
        made = [await _new(engine, "companies", {"name": n}, _alice(a, b)) for n in ("D", "E", "F")]
        result = await _destroy(engine, "companies", {"where": {"id__in": made[:2]}}, SYSTEM_USER)
        assert result["data"]["deleted_count"] == 2
        assert [m[1] for m in await _members(engine)] == [made[2]]

    async def test_a_failing_membership_delete_leaves_the_tenant(self, engine, tenants):
        await _sql(engine.db, "DROP TABLE tw_members")
        with pytest.raises(KirakException):
            await _destroy(engine, "companies", {"where": {"id": tenants[0]}}, SYSTEM_USER)
        assert await _count(engine, "tw_companies") == 3


class TestReadOnlyTenant:
    async def test_an_update_of_the_tenant_is_400_even_into_another_of_the_callers(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"company_id": a, "title": "t"})
        with pytest.raises(ValidationError, match="company_id"):
            await _update(engine, "tasks", {"where": {"id": task}, "data": {"company_id": b}}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == a

    async def test_system_may_move_a_row(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"company_id": a, "title": "t"})
        await _update(engine, "tasks", {"where": {"id": task}, "data": {"company_id": b}}, SYSTEM_USER)
        assert await _company_of(engine, "tw_tasks", task) == b

    async def test_a_restore_naming_the_tenant_is_400(self, engine, tenants):
        a, b, _ = tenants
        project = await _new(engine, "projects", {"company_id": a, "name": "p"})
        with pytest.raises(ValidationError, match="company_id"):
            await _restore(engine, "projects", {"where": {"id": project}, "data": {"company_id": b}}, _alice(a, b))

    async def test_an_upsert_keyed_on_the_tenant_and_a_field_inserts_and_updates(self, engine, tenants):
        a, b, _ = tenants
        key = {"company_id": b, "name": "p"}
        first = await _upsert(engine, "projects", {"where": key, "data": {"title": "one"}}, _alice(a, b))
        second = await _upsert(engine, "projects", {"where": key, "data": {"title": "two"}}, _alice(a, b))
        assert first["data"]["id"] == second["data"]["id"]
        rows = await _sql(engine.db, "SELECT company_id, title FROM tw_projects")
        assert [(r["company_id"], r["title"]) for r in rows] == [(b, "two")]

    async def test_an_upsert_naming_another_tenant_than_the_rows_is_403(self, engine, tenants):
        a, b, _ = tenants
        project = await _new(engine, "projects", {"company_id": b, "name": "p", "title": "one"})
        with pytest.raises(PermissionDenied):
            await _upsert(engine, "projects", {"where": {"id": project}, "data": {"company_id": a, "title": "x"}},
                          _alice(a, b))
        rows = await _sql(engine.db, "SELECT company_id, title FROM tw_projects")
        assert [(r["company_id"], r["title"]) for r in rows] == [(b, "one")]

    async def test_an_upsert_without_a_tenant_keeps_the_rows(self, engine, tenants):
        """The default (A) is the insert case's only: the update leaves the row in B."""
        a, b, _ = tenants
        project = await _new(engine, "projects", {"company_id": b, "name": "p", "title": "one"})
        await _upsert(engine, "projects", {"where": {"id": project}, "data": {"title": "two"}}, _alice(a, b))
        rows = await _sql(engine.db, "SELECT company_id, title FROM tw_projects")
        assert [(r["company_id"], r["title"]) for r in rows] == [(b, "two")]

    async def test_an_upsert_on_another_tenants_row_is_403(self, engine, tenants):
        a, b, c = tenants
        project = await _new(engine, "projects", {"company_id": c, "name": "p", "title": "one"})
        with pytest.raises(PermissionDenied):
            await _upsert(engine, "projects", {"where": {"id": project}, "data": {"title": "x"}}, _alice(a, b))
        rows = await _sql(engine.db, "SELECT company_id, title FROM tw_projects")
        assert [(r["company_id"], r["title"]) for r in rows] == [(c, "one")]


class TestRelationships:
    async def test_a_parent_of_another_tenant_and_a_missing_one_get_the_same_400(self, engine, tenants):
        a, b, c = tenants
        project_c = await _new(engine, "projects", {"company_id": c, "name": "p"})
        missing = project_c + 1000
        messages = []
        for project in (project_c, missing):
            with pytest.raises(ValidationError) as exc_info:
                await _new(engine, "tasks", {"project_id": project}, _alice(a, b))
            messages.append(exc_info.value.message.replace(str(project), "<id>"))
        assert messages[0] == messages[1] == "Validation failed for Project: no record '<id>' in your tenants"

    async def test_a_row_without_a_tenant_takes_its_parents(self, engine, tenants):
        a, b, _ = tenants
        project_b = await _new(engine, "projects", {"company_id": b, "name": "p"})
        task = await _new(engine, "tasks", {"project_id": project_b}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == b

    async def test_a_parent_in_another_of_the_callers_tenants_is_400(self, engine, tenants):
        a, b, _ = tenants
        project_b = await _new(engine, "projects", {"company_id": b, "name": "p"})
        with pytest.raises(ValidationError, match="must point at rows of tenant"):
            await _new(engine, "tasks", {"project_id": project_b, "company_id": a}, _alice(a, b))

    async def test_parents_in_different_tenants_are_400(self, engine, tenants):
        a, b, _ = tenants
        project_b = await _new(engine, "projects", {"company_id": b, "name": "p"})
        with pytest.raises(ValidationError, match="different tenants"):
            await _new(engine, "tasks", {"project_id": project_b, "billing_company_id": a}, _alice(a, b))

    async def test_a_relationship_to_the_tenant_table_counts(self, engine, tenants):
        a, b, c = tenants
        with pytest.raises(ValidationError, match="Billing company: no record"):
            await _new(engine, "tasks", {"billing_company_id": c}, _alice(a, b))
        task = await _new(engine, "tasks", {"billing_company_id": b}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == b

    async def test_a_null_relationship_is_not_checked(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"project_id": None, "title": "t"}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == a

    async def test_moving_a_row_to_another_tenants_or_a_missing_parent_gets_the_same_400(self, engine, tenants):
        a, b, c = tenants
        task = await _new(engine, "tasks", {"company_id": a, "title": "t"})
        project_c = await _new(engine, "projects", {"company_id": c, "name": "p"})
        messages = []
        for project in (project_c, project_c + 1000):
            with pytest.raises(ValidationError) as exc_info:
                await _update(engine, "tasks", {"where": {"id": task}, "data": {"project_id": project}}, _alice(a, b))
            messages.append(exc_info.value.message.replace(str(project), "<id>"))
        assert messages[0] == messages[1]

    async def test_moving_a_row_under_a_parent_of_another_of_the_callers_tenants_changes_nothing(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"company_id": a, "title": "t"})
        project_a = await _new(engine, "projects", {"company_id": a, "name": "pa"})
        project_b = await _new(engine, "projects", {"company_id": b, "name": "pb"})
        moved = await _update(engine, "tasks", {"where": {"id": task}, "data": {"project_id": project_b}}, _alice(a, b))
        assert moved["data"]["updated_count"] == 0
        moved = await _update(engine, "tasks", {"where": {"id": task}, "data": {"project_id": project_a}}, _alice(a, b))
        assert moved["data"]["updated_count"] == 1

    async def test_an_upsert_update_under_a_parent_of_another_tenant_is_403(self, engine, tenants):
        a, b, _ = tenants
        task = await _new(engine, "tasks", {"company_id": a, "title": "t"})
        project_b = await _new(engine, "projects", {"company_id": b, "name": "pb"})
        with pytest.raises(PermissionDenied):
            await _upsert(engine, "tasks", {"where": {"id": task}, "data": {"project_id": project_b}}, _alice(a, b))
        assert await _company_of(engine, "tw_tasks", task) == a

    async def test_system_creates_across_tenants(self, engine, tenants):
        a, _, c = tenants
        project_a = await _new(engine, "projects", {"company_id": a, "name": "p"})
        task = await _new(engine, "tasks", {"company_id": c, "project_id": project_a})
        assert await _company_of(engine, "tw_tasks", task) == c


class TestUniqueMessages:
    """Gaps (a) and (c): composite keys on upsert, and upsert's other unique keys."""

    async def test_an_upsert_on_a_soft_deleted_composite_key_names_it(self, engine, tenants):
        a, b, _ = tenants
        project = await _new(engine, "projects", {"company_id": a, "name": "p"})
        await _delete(engine, "projects", {"where": {"id": project}}, SYSTEM_USER)
        with pytest.raises(ValidationError) as exc_info:
            await _upsert(engine, "projects", {"where": {"company_id": a, "name": "p"}, "data": {"title": "x"}},
                          _alice(a, b))
        assert exc_info.value.message == "Validation failed for Name: Name 'p' already exists"

    async def test_an_upsert_taking_another_rows_unique_value_is_400(self, engine, tenants):
        # MySQL's ON DUPLICATE KEY UPDATE fires on any unique key, so it updated row p.
        a, b, _ = tenants
        await _new(engine, "projects", {"company_id": a, "name": "p", "code": "X1"})
        with pytest.raises(ValidationError) as exc_info:
            await _upsert(engine, "projects", {"where": {"company_id": a, "name": "q"}, "data": {"code": "X1"}},
                          _alice(a, b))
        assert exc_info.value.message == "Validation failed for code: code 'X1' already exists"
        assert await _holders_of_code(engine, "X1") == [(a, "p")]

    async def test_an_upsert_of_its_own_row_keeps_its_unique_value(self, engine, tenants):
        a, b, _ = tenants
        await _new(engine, "projects", {"company_id": a, "name": "p", "code": "X1"})
        await _upsert(engine, "projects", {"where": {"company_id": a, "name": "p"}, "data": {"code": "X1"}},
                      _alice(a, b))
        assert await _holders_of_code(engine, "X1") == [(a, "p")]
