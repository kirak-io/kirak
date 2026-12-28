# SPDX-License-Identifier: Apache-2.0
"""The membership table of tenant scoping (tenant plan step 3): built from a template
only for apps with tenant models, its tenant_id typed like the app's tenant columns."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.catalog import specs
from kirak.cli.diff import destructive_changes
from kirak.core.utils.ids import with_id_types
from kirak.core.builtin_models import (PACKAGE_DIR, TENANT_MEMBERS_MODEL, TENANT_MODELS_FILE,
                                       builtin_models_files, load_builtin_models, tenant_models)
from kirak.core.models_schema import validate_models_config

ALL_MODULES = [m.name for m in specs.MODULES]


def _resolved(app, modules=()):
    """The app's models plus Kirak's tables, each with its id_type written out, as a migration sees them."""
    return with_id_types({**app, **load_builtin_models(modules, app)})


def _companies(id_type="integer"):
    config = {"table": "companies", "tenant": {"self": True, "creator_role": "owner"},
              "schema": {"name": {"type": "string"}},
              "access": {"fetch": [{"role": "*"}], "create": [{"role": "user"}]}}
    if id_type:
        config["id_type"] = id_type
    return config


def _projects(column):
    return {"table": "projects", "tenant": "company_id", "schema": {"company_id": {"required": True, **column}},
            "indexes": [{"columns": ["company_id"]}], "access": {"fetch": [{"role": "*"}]}}


def _tenant_id(app_models):
    return tenant_models(app_models)[TENANT_MEMBERS_MODEL]["schema"]["tenant_id"]


def test_an_app_without_tenant_models_has_no_membership_table():
    assert tenant_models({}) == {}
    assert tenant_models({"notes": {"schema": {"title": {"type": "string"}}}}) == {}
    assert TENANT_MEMBERS_MODEL not in load_builtin_models(ALL_MODULES, {})


def test_the_membership_table_alone_does_not_count_as_a_tenant_model():
    assert tenant_models({TENANT_MEMBERS_MODEL: {"tenant": "tenant_id"}}) == {}


def test_integer_tenant_columns_without_a_tenant_table():
    field = _tenant_id({"projects": _projects({"type": "integer"})})
    assert field["type"] == "integer" and field["required"] is True
    assert "relationship" not in field and "foreign_key" not in field


def test_the_tenant_table_gives_a_relationship_for_graphql_joins():
    field = _tenant_id({"companies": _companies(), "projects": _projects({"type": "integer"})})
    assert field["type"] == "integer"
    assert field["foreign_key"] is True
    assert field["relationship"] == {"model": "companies", "foreign_key": "id"}


@pytest.mark.parametrize("id_type", ["uuid", "uuid7"])
def test_uuid_and_uuid7_ids_are_uuid(id_type):
    assert _tenant_id({"companies": _companies(id_type), "projects": _projects({"type": "uuid"})})["type"] == "uuid"


def test_string_tenant_ids_take_the_largest_length():
    app = {"a": _projects({"type": "string", "max_length": 40}), "b": _projects({"type": "string"})}
    assert _tenant_id(app) == {**_tenant_id(app), "type": "string", "max_length": 255}
    app = {"a": _projects({"type": "string", "max_length": 40}), "b": _projects({"type": "string", "max_length": 64})}
    assert _tenant_id(app)["max_length"] == 64


@pytest.mark.parametrize("app", [
    {"companies": _companies(), "projects": _projects({"type": "uuid"})},
    {"a": _projects({"type": "integer"}), "b": _projects({"type": "string"})},
    {"a": _projects({"type": "decimal"})},
])
def test_tenant_columns_of_different_or_unusable_types_fail_loudly(app):
    with pytest.raises(ValueError, match="tenant columns must all be integer, all uuid or all string"):
        tenant_models(app)


def test_each_call_builds_a_fresh_table():
    first = tenant_models({"projects": _projects({"type": "integer"})})
    first[TENANT_MEMBERS_MODEL]["schema"]["tenant_id"]["type"] = "changed"
    assert _tenant_id({"projects": _projects({"type": "integer"})})["type"] == "integer"


def test_it_overrides_an_app_model_of_the_same_name_like_every_kirak_table():
    app = {"projects": _projects({"type": "integer"}), TENANT_MEMBERS_MODEL: {"schema": {"x": {"type": "string"}}}}
    resolved = _resolved(app, [])
    assert "x" not in resolved[TENANT_MEMBERS_MODEL]["schema"]
    assert resolved[TENANT_MEMBERS_MODEL]["schema"]["tenant_id"]["type"] == "integer"


def test_only_tenant_models_reads_the_template():
    # A loader that skips tenant_models() cannot see a half-built table.
    assert TENANT_MODELS_FILE not in builtin_models_files(ALL_MODULES)
    for relative in builtin_models_files(ALL_MODULES):
        assert TENANT_MEMBERS_MODEL not in json.loads((PACKAGE_DIR / relative).read_text(encoding="utf-8-sig"))


def test_the_built_table_is_a_valid_model_with_the_planned_rules():
    app = {"companies": _companies(), "projects": _projects({"type": "integer"})}
    models = {**app, **tenant_models(app)}
    assert validate_models_config(models) == (True, "")
    table = models[TENANT_MEMBERS_MODEL]
    assert table["tenant"] == "tenant_id" and table["internal"] is False
    assert table["cache"] == {"enabled": False} and table["soft_delete"] is False
    assert table["indexes"][0] == {"columns": ["tenant_id", "user_id"], "unique": True}
    reads = {op: {r["role"] for r in table["access"][op]} for op in ("fetch", "search", "count", "exists")}
    assert all(roles == {"user", "admin", "system"} for roles in reads.values())
    writes = {op: {r["role"] for r in table["access"][op]} for op in ("create", "update", "upsert", "destroy")}
    assert all(roles == {"admin", "system"} for roles in writes.values())


def test_validation_sees_the_same_table_and_survives_a_type_mismatch():
    from kirak.validation import _builtin_model_configs, _builtin_models
    app = {"companies": _companies(), "projects": _projects({"type": "integer"})}
    assert with_id_types(_builtin_model_configs([], app))[TENANT_MEMBERS_MODEL] == _resolved(app, [])[TENANT_MEMBERS_MODEL]
    assert _builtin_models([], app)[TENANT_MEMBERS_MODEL] == TENANT_MODELS_FILE
    mismatch = {"companies": _companies(), "projects": _projects({"type": "uuid"})}
    assert TENANT_MEMBERS_MODEL not in _builtin_model_configs([], mismatch)


def test_removing_the_last_tenant_model_drops_the_table_as_a_destructive_change():
    app = {"projects": _projects({"type": "integer"})}
    old, new = _resolved(app, []), _resolved({"projects": {"schema": {"company_id": {"type": "integer"}}}}, [])
    assert {"type": "drop_table", "model": TENANT_MEMBERS_MODEL, "table": TENANT_MEMBERS_MODEL} in (
        destructive_changes(old, new))


@pytest.mark.parametrize("app, purged", [
    ({"projects": _projects({"type": "integer"})}, True),
    ({"notes": {"schema": {"title": {"type": "string"}}}}, False),
])
async def test_account_purge_deletes_memberships_only_with_tenant_models(app, purged):
    from kirak.auth.utils.account_purge import purge_account
    kirak = SimpleNamespace(models=app, enabled_modules=[],
                            fetch=AsyncMock(return_value={"data": [{"id": 5, "phone_number": None}]}),
                            destroy=AsyncMock())
    auth = SimpleNamespace(kirak=kirak, model_name="users", run_hooks=AsyncMock())
    await purge_account(auth, 5)
    tables = [call.args[0] for call in kirak.destroy.await_args_list]
    assert (TENANT_MEMBERS_MODEL in tables) is purged
    assert tables[-1] == "users"
