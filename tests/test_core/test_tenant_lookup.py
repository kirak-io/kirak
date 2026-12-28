# SPDX-License-Identifier: Apache-2.0
"""Tenant plan step 4: dispatch looks up the caller's memberships, caches them per request
outside a transaction, reads through the model operations as system, reads the tenant
table in chunks and refuses a lookup started again from inside itself."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kirak.core.builtin_models import TENANT_MEMBERS_MODEL, tenant_models
from kirak.core.context import as_system, get_user_context, user_context
from kirak.core.exceptions import ConfigurationError, KirakException, PermissionDenied
from kirak.core.tenants import TOO_MANY_MEMBERSHIPS, TenantLookup, forget_memberships
from kirak.core.utils.db_conn import transaction
from tests.db_engines import sqlite_engine

PACKAGE = Path(__file__).parents[2] / "kirak"
APP = {
    "companies": {
        "table": "companies", "id_type": "integer", "soft_delete": True, "tenant": {"self": True, "creator_role": "owner"},
        "schema": {"name": {"type": "string", "required": True}},
        "access": {"fetch": [{"role": "*"}], "search": [{"role": "*"}], "create": [{"role": "user"}, {"role": "system"}],
                   "delete": [{"role": "system"}], "restore": [{"role": "system"}]},
    },
    "projects": {
        "table": "projects", "id_type": "integer", "tenant": "company_id",
        "schema": {"company_id": {"type": "integer", "required": True}, "name": {"type": "string", "required": True}},
        "indexes": [{"columns": ["company_id"]}],
        "access": {"fetch": [{"role": "*"}], "search": [{"role": "*"}], "create": [{"role": "*"}]},
    },
}
TASKS = {
    "table": "tasks", "id_type": "integer", "tenant": "company_id", "soft_delete": True,
    "schema": {"company_id": {"type": "integer", "required": True},
               "project_id": {"type": "integer", "relationship": {"model": "projects", "foreign_key": "id"}},
               "title": {"type": "string"}},
    "indexes": [{"columns": ["company_id"]}],
    "access": {op: [{"role": "*"}] for op in ("fetch", "create", "delete", "restore")},
}
MODELS = {
    "tasks": TASKS,
    "users": json.loads((PACKAGE / "auth" / "auth_models.json").read_text())["users"],
    **APP,
    **tenant_models(APP),
}
ALICE = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}
BOB = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    engine.tenant_lookup = TenantLookup(engine)
    with as_system():
        for uid, email in [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "alice@x.test"), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "bob@x.test")]:
            await engine.create("users", {"id": uid, "email": email, "password": "x", "role": "user"})
        for name in ("Acme", "Globex", "Initech"):
            await engine.create("companies", {"name": name})
        for company in (1, 2, 3):
            await engine.create("projects", {"company_id": company, "name": f"p{company}"})
        await _join(engine, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 1, "owner", True)
        await _join(engine, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 2, "member")
        await _join(engine, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", 3, "owner", True)
    yield engine
    await engine.db.disconnect()


async def _join(engine, user_id, company_id, role, is_default=False):
    with as_system():
        return await engine.create(TENANT_MEMBERS_MODEL, {
            "user_id": user_id, "tenant_id": company_id, "role": role, "is_default": is_default})


async def _companies_of_projects(engine, caller):
    with user_context(caller):
        rows = (await engine.fetch("projects", {})).get("data") or []
    return sorted(row["company_id"] for row in rows)


def _counting_reads(engine):
    """Count the lookup's reads of the membership table."""
    reads = []
    dispatch = engine.dispatch

    async def counted(model_name, operation, payload=None):
        if model_name == TENANT_MEMBERS_MODEL and operation == "fetch":
            reads.append(model_name)
        return await dispatch(model_name, operation, payload)
    engine.dispatch = counted
    return reads


async def test_a_user_reads_the_rows_of_their_tenants_only(kirak):
    assert await _companies_of_projects(kirak, ALICE) == [1, 2]
    assert await _companies_of_projects(kirak, BOB) == [3]


async def test_the_list_carries_role_and_default(kirak):
    memberships = await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")
    assert sorted((m["tenant_id"], m["role"], m["is_default"]) for m in memberships) == [
        (1, "owner", True), (2, "member", False)]


async def test_a_list_put_on_the_caller_by_code_does_not_widen_access(kirak):
    widened = {**ALICE, "tenant_memberships": [{"tenant_id": 3, "role": "owner", "is_default": True}]}
    assert await _companies_of_projects(kirak, widened) == [1, 2]
    assert await _companies_of_projects(kirak, {"role": "guest", "tenant_memberships": widened["tenant_memberships"]}) == []


async def test_system_reads_every_tenant_and_is_not_looked_up(kirak):
    reads = _counting_reads(kirak)
    assert await _companies_of_projects(kirak, {"role": "system"}) == [1, 2, 3]
    assert reads == []


async def test_a_guest_is_not_looked_up_and_reads_nothing(kirak):
    reads = _counting_reads(kirak)
    assert await _companies_of_projects(kirak, {"role": "guest"}) == []
    assert reads == []


async def test_without_a_request_every_call_looks_up_again(kirak):
    """A job or script acting as a user: no cache, so a removed membership is gone on the next call."""
    assert await _companies_of_projects(kirak, ALICE) == [1, 2]
    with as_system():
        await kirak.destroy(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_id": 2})
    assert await _companies_of_projects(kirak, ALICE) == [1]


async def test_a_hook_sees_the_memberships_on_the_caller(kirak):
    seen = []
    kirak.hooks["projects"]["before_fetch"].append(lambda payload: seen.append(get_user_context()))
    await _companies_of_projects(kirak, ALICE)
    assert sorted(m["tenant_id"] for m in seen[0]["tenant_memberships"]) == [1, 2]


async def test_a_soft_deleted_tenant_leaves_the_list_and_restore_brings_it_back(kirak):
    with as_system():
        await kirak.delete("companies", {"id": 2})
    assert await _companies_of_projects(kirak, ALICE) == [1]
    with as_system():
        await kirak.restore("companies", {"id": 2})
    assert await _companies_of_projects(kirak, ALICE) == [1, 2]


async def test_the_tenant_table_is_read_in_chunks_of_its_max_limit(kirak):
    await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 3, "member")
    kirak.tenant_lookup._tenant_limit = 2
    assert sorted(m["tenant_id"] for m in await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")) == [1, 2, 3]


async def test_a_full_membership_read_raises_instead_of_cutting_the_list(kirak):
    kirak.tenant_lookup._members_limit = 2
    with pytest.raises(KirakException) as exc:
        await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")
    assert exc.value.code == TOO_MANY_MEMBERSHIPS


async def test_a_lookup_started_again_from_its_own_hook_raises_naming_the_problem(kirak):
    async def nested(payload):
        await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "companies")
    kirak.hooks["companies"]["before_fetch"].append(nested)
    with pytest.raises(ConfigurationError, match="without as_system"):
        await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")


def _request():
    return SimpleNamespace(state=SimpleNamespace())


async def test_one_lookup_per_user_per_request(kirak):
    reads = _counting_reads(kirak)
    with patch("kirak.core.tenants.get_request_context", return_value=_request()):
        first = await kirak.tenant_lookup.memberships(ALICE, "projects")
        second = await kirak.tenant_lookup.memberships(ALICE, "projects")
    assert first == second and reads == [TENANT_MEMBERS_MODEL]


async def test_a_membership_write_clears_the_requests_cache(kirak):
    with patch("kirak.core.tenants.get_request_context", return_value=_request()):
        assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 2
        await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 3, "member")
        assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 3
        with as_system():
            await kirak.delete("companies", {"id": 3})
        assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 2


async def test_inside_a_transaction_nothing_is_cached_and_rows_of_the_block_are_seen(kirak):
    reads = _counting_reads(kirak)
    with patch("kirak.core.tenants.get_request_context", return_value=_request()):
        async with transaction(kirak.db):
            await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 3, "member")
            assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 3
            assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 3
    assert len(reads) == 2


async def test_a_rolled_back_membership_grants_nothing_after_the_block(kirak):
    with patch("kirak.core.tenants.get_request_context", return_value=_request()):
        with pytest.raises(RuntimeError):
            async with transaction(kirak.db):
                await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 3, "member")
                assert await _companies_of_projects(kirak, ALICE) == [1, 2, 3]
                raise RuntimeError("roll back")
        assert await _companies_of_projects(kirak, ALICE) == [1, 2]


async def test_a_list_cached_before_the_commit_is_cleared_after_it(kirak):
    request = _request()
    with patch("kirak.core.tenants.get_request_context", return_value=request):
        async with transaction(kirak.db):
            await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 3, "member")
            # As a hook would, outside the transaction: the cache is filled with the old list.
            request.state.kirak_tenant_memberships = {1: [{"tenant_id": 1, "role": "owner", "is_default": True}]}
            await forget_memberships()
            request.state.kirak_tenant_memberships = {1: [{"tenant_id": 1, "role": "owner", "is_default": True}]}
        assert len(await kirak.tenant_lookup.memberships(ALICE, "projects")) == 3


async def test_an_app_without_tenant_models_does_no_lookup(tmp_path):
    models = {"users": MODELS["users"]}
    engine = await sqlite_engine(tmp_path / "plain.db", models)
    try:
        engine.tenant_lookup = TenantLookup(engine)
        assert engine.tenant_lookup.enabled is False
        with user_context(ALICE):
            assert (await engine.fetch("users", {})).get("data") is not None
    finally:
        await engine.db.disconnect()


async def _graphql(engine, caller, query):
    with user_context(caller):
        return await engine.graphql({"query": query})


async def test_graphql_reads_back_a_tenant_it_just_created(kirak):
    """The read-back after the create sees the creator's new membership."""
    result = await _graphql(kirak, BOB, 'mutation { createCompanies(input: { name: "Hooli" }) { id name } }')
    assert "errors" not in result, result
    assert result["data"]["createCompanies"]["name"] == "Hooli"


async def test_one_mutation_creates_a_tenant_then_a_row_in_it(kirak):
    query = ('mutation { createCompanies(input: { name: "Hooli" }) { id } '
             'createProjects(input: { company_id: 4, name: "launch" }) { company_id name } }')
    result = await _graphql(kirak, BOB, query)
    assert "errors" not in result, result
    assert result["data"]["createProjects"] == {"company_id": 4, "name": "launch"}
    assert await _companies_of_projects(kirak, BOB) == [3, 4]


async def test_a_failing_later_root_field_rolls_back_the_new_tenant(kirak):
    query = ('mutation { createCompanies(input: { name: "Hooli" }) { id } '
             'createProjects(input: { company_id: 1, name: "other" }) { id } }')
    with pytest.raises(PermissionDenied):
        await _graphql(kirak, BOB, query)
    with as_system():
        assert [c["name"] for c in (await kirak.fetch("companies", {})).get("data")] == ["Acme", "Globex", "Initech"]
    assert await _companies_of_projects(kirak, BOB) == [3]


async def test_the_query_cache_never_serves_a_list_of_other_tenants(kirak):
    """The tenant ids are query parameters, so they are part of the cache key: a removed member
    misses the entry they filled, and another user never hits it."""
    store = {}

    async def get_cached(model_name, sql, params):
        return store.get((model_name, sql, params))

    async def set_cached(model_name, sql, params, response, ttl):
        store[(model_name, sql, params)] = response

    def resolve_cache_config(kirak, model_name):
        # The membership table opts out of the cache ("cache": {"enabled": false}).
        return {"ttl_seconds": 60} if model_name == "projects" else None

    with patch("kirak.core.operations.fetch.resolve_cache_config", resolve_cache_config), \
            patch("kirak.core.operations.fetch.get_cached", get_cached), \
            patch("kirak.core.operations.fetch.set_cached", set_cached):
        assert await _companies_of_projects(kirak, ALICE) == [1, 2]
        assert await _companies_of_projects(kirak, BOB) == [3]
        with as_system():
            await kirak.destroy(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_id": 2})
        assert await _companies_of_projects(kirak, ALICE) == [1]
    assert len(store) >= 3


async def test_a_restore_cannot_move_a_row_under_another_tenants_parent(kirak):
    """Step 7 on restore: data that points the row at a parent keeps it in the parent's tenant."""
    from kirak.core.exceptions import ValidationError
    with as_system():
        await kirak.create("tasks", {"company_id": 1, "project_id": 1, "title": "t"})
    with user_context(ALICE):
        await kirak.delete("tasks", {"id": 1})
        with pytest.raises(ValidationError, match="no record '3' in your tenants"):
            await kirak.restore("tasks", {"id": 1}, {"project_id": 3})
        await kirak.restore("tasks", {"id": 1}, {"project_id": 2})   # Globex's project: no Acme row matches
    with as_system():
        rows = (await kirak.fetch("tasks", {})).get("data") or []
    assert rows == []
    with user_context(ALICE):
        await kirak.restore("tasks", {"id": 1}, {"project_id": 1})
    with as_system():
        assert [r["project_id"] for r in (await kirak.fetch("tasks", {})).get("data")] == [1]


class TestRequestPath:
    """dispatch as REST calls it: the caller comes from the request's credential, the memberships
    are cached on the request, and a write to the tenant table clears them (step 5)."""

    @staticmethod
    def _signed_in(caller, request):
        async def dependency(model_name, req):
            return {"data": dict(caller)}
        return (patch("kirak.auth.operations.get_current_user.get_auth_dependency", return_value=dependency),
                patch("kirak.core.base_module.get_request_context", return_value=request),
                patch("kirak.core.tenants.get_request_context", return_value=request))

    async def test_one_lookup_for_several_calls_and_a_new_tenant_is_seen_next(self, kirak):
        reads = _counting_reads(kirak)
        request = _request()
        auth, base, tenants = self._signed_in(BOB, request)
        with auth, base, tenants:
            first = await kirak.dispatch("projects", "fetch", {})
            second = await kirak.dispatch("projects", "fetch", {})
            assert [r["company_id"] for r in first["data"]] == [3] == [r["company_id"] for r in second["data"]]
            assert reads == [TENANT_MEMBERS_MODEL]
            await kirak.dispatch("companies", "create", {"data": {"name": "Hooli"}})
            companies = await kirak.dispatch("companies", "fetch", {})
        assert sorted(c["name"] for c in companies["data"]) == ["Hooli", "Initech"]
        assert len(reads) == 2

    async def test_a_list_added_with_user_context_is_replaced_on_the_request_path(self, kirak):
        widened = {**BOB, "tenant_memberships": [{"tenant_id": 1, "role": "owner", "is_default": True}]}
        auth, base, tenants = self._signed_in(BOB, _request())
        with auth, base, tenants, user_context(widened):
            rows = (await kirak.dispatch("projects", "fetch", {}))["data"]
        assert [r["company_id"] for r in rows] == [3]


async def test_graphql_reads_memberships_of_the_callers_tenants_with_one_lookup(kirak):
    """Step 3 over GraphQL, and step 4: one request touching several tenant models looks up once."""
    await _join(kirak, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", 1, "member")   # a teammate of Alice in Acme
    reads = _counting_reads(kirak)
    query = "{ auth_tenant_members { user_id tenant_id } projects { company_id } companies { name } }"
    result = await _graphql(kirak, ALICE, query)
    assert "errors" not in result, result
    members = sorted((r["user_id"], r["tenant_id"]) for r in result["data"]["auth_tenant_members"])
    assert members == [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 1), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", 2), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", 1)]
    assert sorted(r["company_id"] for r in result["data"]["projects"]) == [1, 2]
    assert reads == [TENANT_MEMBERS_MODEL]


async def test_an_admin_writes_memberships_of_its_own_tenants_only(kirak):
    """Admin may write memberships, limited to its tenants like any role."""
    admin = {"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}   # Alice's memberships: Acme and Globex
    with user_context(admin):
        await kirak.create(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "tenant_id": 1, "role": "member"})
        with pytest.raises(PermissionDenied):
            await kirak.create(TENANT_MEMBERS_MODEL, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "tenant_id": 3, "role": "owner"})
    assert sorted(m["tenant_id"] for m in await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002")) == [1, 3]
    assert sorted(m["tenant_id"] for m in await kirak.tenant_lookup.load("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")) == [1, 2]
