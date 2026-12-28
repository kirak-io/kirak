# SPDX-License-Identifier: Apache-2.0
"""Validation of tenant-scoped models: the "tenant" key, tenant_roles and the tenant table, and the
one-rule-per-role check every model gets."""
import copy

import pytest

from kirak.core.access import TENANT_MEMBERSHIPS_PLACEHOLDER, TENANT_ROLES_MISPLACED
from kirak.core.models_schema import validate_models_config
from kirak.core.problems import ERROR, WARNING
from kirak.validation.models import (
    DUPLICATE_ACCESS_RULE,
    TENANT_COLUMN_INVALID,
    TENANT_TABLE_CREATE_RULE,
    TENANT_TABLE_DUPLICATE,
    TENANT_TABLE_RESTORE_RULE,
    TENANT_TABLE_SYSTEM_FETCH,
    TENANT_TABLE_UPSERT_RULE,
    TENANT_TYPE_MISMATCH,
    TENANT_UNIQUE_FIELD,
    check_models,
)

MODELS = {
    "companies": {
        "table": "companies",
        "tenant": {"self": True, "creator_role": "owner"},
        "soft_delete": True,
        "schema": {"name": {"type": "string", "required": True}, "slug": {"type": "string", "unique": True}},
        "indexes": [{"columns": ["created_at"]}],
        "access": {
            "fetch": [{"role": "*"}],
            "create": [{"role": "user"}],
            "update": [{"role": "*", "tenant_roles": ["owner"]}],
            "restore": [{"role": "system"}],
        },
    },
    "projects": {
        "table": "projects",
        "tenant": "company_id",
        "schema": {
            "company_id": {"type": "uuid", "required": True, "foreign_key": True,
                           "relationship": {"model": "companies", "foreign_key": "id"}},
            "name": {"type": "string", "required": True},
        },
        "indexes": [{"columns": ["company_id", "name"], "unique": True}],
        "access": {
            "fetch": [{"role": "*"}],
            "create": [{"role": "*"}],
            "delete": [{"role": "*", "tenant_roles": ["owner", "admin"]}, {"role": "system"}],
        },
    },
    "tasks": {
        "table": "tasks",
        "tenant": "company_id",
        "schema": {
            "company_id": {"type": "uuid", "required": True},
            "title": {"type": "string", "required": True},
        },
        "indexes": [{"columns": ["company_id"]}],
        "access": {"fetch": [{"role": "*", "condition": "company_id IS NOT NULL"}]},
    },
}


def _models():
    return copy.deepcopy(MODELS)


def _problems(models, strict_access=False):
    return check_models(models, strict_access, extra=True)


def _codes(models, strict_access=False):
    return [p.code for p in _problems(models, strict_access)]


def _tenant_codes(models, strict_access=False):
    return [c for c in _codes(models, strict_access) if c.startswith("tenant") or c == DUPLICATE_ACCESS_RULE]


def test_a_valid_tenant_app_has_no_problems():
    assert _problems(_models()) == []
    assert _problems(_models(), strict_access=True) == []


# -- schema -----------------------------------------------------------------------------------


@pytest.mark.parametrize("tenant", [
    {"self": True},
    {"self": True, "creator_role": ""},
    {"self": False, "creator_role": "owner"},
    {"self": True, "creator_role": "owner", "from": "x"},
    {"column": "company_id"},
    "1bad",
    7,
])
def test_a_malformed_tenant_key_is_a_schema_error(tenant):
    models = _models()
    models["companies"]["tenant"] = tenant
    assert any(c.startswith("schema_") for c in _codes(models))


@pytest.mark.parametrize("tenant_roles", [[], [""], "owner", [1]])
def test_malformed_tenant_roles_is_a_schema_error(tenant_roles):
    models = _models()
    models["projects"]["access"]["fetch"] = [{"role": "*", "tenant_roles": tenant_roles}]
    assert any(c.startswith("schema_") for c in _codes(models))


# -- startup ----------------------------------------------------------------------------------


def test_tenant_roles_on_a_model_without_tenant_fails_to_load():
    models = _models()
    del models["tasks"]["tenant"]
    models["tasks"]["access"]["fetch"][0]["tenant_roles"] = ["owner"]
    assert TENANT_ROLES_MISPLACED in _codes(models)
    valid, message = validate_models_config(models)
    assert not valid and "tenant_roles" in message


def test_tenant_roles_on_a_system_rule_fails_to_load():
    models = _models()
    models["projects"]["access"]["delete"][1]["tenant_roles"] = ["owner"]
    assert TENANT_ROLES_MISPLACED in _codes(models)
    valid, message = validate_models_config(models)
    assert not valid and "system" in message


def test_tenant_memberships_placeholder_fails_to_load():
    models = _models()
    models["tasks"]["access"]["fetch"][0]["condition"] = "company_id = {tenant_memberships}"
    assert TENANT_MEMBERSHIPS_PLACEHOLDER in _codes(models)
    valid, message = validate_models_config(models)
    assert not valid and "{tenant_memberships}" in message


def test_tenant_memberships_placeholder_is_refused_on_any_model():
    models = _models()
    del models["tasks"]["tenant"]
    models["tasks"]["access"]["fetch"][0]["condition"] = "company_id = {tenant_memberships}"
    assert TENANT_MEMBERSHIPS_PLACEHOLDER in _codes(models)


def test_the_validate_only_checks_do_not_fail_startup():
    models = _models()
    models["projects"]["schema"]["company_id"]["required"] = False
    assert TENANT_COLUMN_INVALID in _codes(models)
    assert validate_models_config(models) == (True, "")


# -- tenant column ----------------------------------------------------------------------------


def test_a_tenant_column_that_is_not_a_field():
    models = _models()
    models["tasks"]["tenant"] = "org_id"
    assert _tenant_codes(models) == [TENANT_COLUMN_INVALID]


def test_a_tenant_column_that_is_not_required():
    models = _models()
    del models["tasks"]["schema"]["company_id"]["required"]
    assert _tenant_codes(models) == [TENANT_COLUMN_INVALID]


def test_a_tenant_column_that_is_not_indexed():
    models = _models()
    models["tasks"]["indexes"] = [{"columns": ["title", "company_id"]}]
    assert _tenant_codes(models) == [TENANT_COLUMN_INVALID]


def test_a_foreign_key_tenant_column_needs_no_index():
    models = _models()
    models["projects"]["indexes"] = [{"columns": ["name"]}]
    assert _tenant_codes(models) == []


# -- one type for all tenant columns ----------------------------------------------------------


def test_tenant_columns_of_different_types():
    models = _models()
    models["tasks"]["schema"]["company_id"]["type"] = "string"
    problems = [p for p in _problems(models) if p.code == TENANT_TYPE_MISMATCH]
    assert len(problems) == 1
    assert "companies (uuid)" in problems[0].message and "tasks (string)" in problems[0].message


def test_a_uuid7_tenant_table_matches_uuid_columns():
    models = _models()
    models["companies"]["id_type"] = "uuid7"
    for name in ("projects", "tasks"):
        models[name]["schema"]["company_id"]["type"] = "uuid"
    assert TENANT_TYPE_MISMATCH not in _codes(models)


def test_a_uuid_tenant_table_with_integer_columns():
    models = _models()
    models["companies"]["id_type"] = "uuid"
    for name in ("projects", "tasks"):
        models[name]["schema"]["company_id"]["type"] = "integer"
    assert TENANT_TYPE_MISMATCH in _codes(models)


def test_a_tenant_column_of_another_type():
    models = _models()
    del models["companies"]
    models["projects"]["schema"]["company_id"] = {"type": "text", "required": True}
    models["tasks"]["schema"]["company_id"]["type"] = "text"
    assert _codes(models).count(TENANT_TYPE_MISMATCH) == 2


def test_string_tenant_columns_without_a_tenant_table():
    models = _models()
    del models["companies"]
    models["projects"]["schema"]["company_id"] = {"type": "string", "required": True}
    models["tasks"]["schema"]["company_id"]["type"] = "string"
    assert TENANT_TYPE_MISMATCH not in _codes(models)


def test_the_membership_table_is_not_compared():
    models = _models()
    models["auth_tenant_members"] = {
        "table": "auth_tenant_members",
        "tenant": "tenant_id",
        "schema": {"tenant_id": {"type": "string", "required": True}},
        "indexes": [{"columns": ["tenant_id"]}],
        "access": {"fetch": [{"role": "admin"}]},
    }
    assert TENANT_TYPE_MISMATCH not in _codes(models)


# -- one rule per role (any model) ------------------------------------------------------------


@pytest.mark.parametrize("role", ["user", "*"])
def test_two_rules_for_one_role_is_an_error(role):
    models = _models()
    del models["tasks"]["tenant"]
    models["tasks"]["access"]["update"] = [{"role": role, "condition": "title IS NOT NULL"}, {"role": "admin"},
                                           {"role": role}]
    problems = [p for p in _problems(models) if p.code == DUPLICATE_ACCESS_RULE]
    assert len(problems) == 1 and problems[0].severity == ERROR
    assert f"role '{role}'" in problems[0].message and "operation 'update'" in problems[0].message


@pytest.mark.parametrize("role", ["user", "*"])
def test_two_rules_for_one_role_stop_the_app_at_startup(role):
    models = _models()
    del models["tasks"]["tenant"]
    models["tasks"]["access"]["update"] = [{"role": role, "condition": "title IS NOT NULL"}, {"role": role}]
    valid, message = validate_models_config(models)
    assert not valid
    assert f"2 rules for role '{role}'" in message and "operation 'update'" in message


def test_one_rule_per_role_on_each_operation_is_fine():
    models = _models()
    models["tasks"]["access"]["update"] = [{"role": "user"}, {"role": "*"}]
    assert DUPLICATE_ACCESS_RULE not in _codes(models)


# -- unique fields on tenant models -----------------------------------------------------------


def test_a_unique_field_on_a_tenant_model_is_a_warning():
    models = _models()
    models["tasks"]["schema"]["title"]["unique"] = True
    problems = [p for p in _problems(models) if p.code == TENANT_UNIQUE_FIELD]
    assert [p.severity for p in problems] == [WARNING]
    assert '["company_id", "title"]' in problems[0].message


def test_a_unique_field_on_a_tenant_model_is_an_error_under_strict_access():
    models = _models()
    models["tasks"]["schema"]["title"]["unique"] = True
    problems = [p for p in _problems(models, strict_access=True) if p.code == TENANT_UNIQUE_FIELD]
    assert [p.severity for p in problems] == [ERROR]


def test_a_unique_field_on_the_tenant_table_is_not_reported():
    assert MODELS["companies"]["schema"]["slug"]["unique"] is True
    assert TENANT_UNIQUE_FIELD not in _codes(_models(), strict_access=True)


# -- the tenant table -------------------------------------------------------------------------


def test_two_tenant_tables():
    models = _models()
    models["orgs"] = copy.deepcopy(models["companies"])
    models["orgs"]["table"] = "orgs"
    assert _tenant_codes(models) == [TENANT_TABLE_DUPLICATE]


@pytest.mark.parametrize("rule", [
    {"role": "user", "condition": "name IS NOT NULL"},
    {"role": "user", "tenant_roles": ["owner"]},
])
def test_a_create_rule_with_a_condition_or_tenant_roles(rule):
    models = _models()
    models["companies"]["access"]["create"] = [rule]
    assert _tenant_codes(models) == [TENANT_TABLE_CREATE_RULE]


@pytest.mark.parametrize("role", ["user", "*"])
def test_an_upsert_rule_for_a_role_but_system(role):
    models = _models()
    models["companies"]["access"]["upsert"] = [{"role": "system"}, {"role": role}]
    assert _tenant_codes(models) == [TENANT_TABLE_UPSERT_RULE]


def test_a_system_upsert_rule_is_fine():
    models = _models()
    models["companies"]["access"]["upsert"] = [{"role": "system"}]
    assert _tenant_codes(models) == []


@pytest.mark.parametrize("fetch", [
    None, [], [{"role": "user"}],
    [{"role": "*", "condition": "owner_id = {user_id}"}],
    [{"role": "*"}, {"role": "system", "condition": "owner_id = {user_id}"}],
])
def test_system_cannot_fetch_the_tenant_table(fetch):
    models = _models()
    if fetch is None:
        del models["companies"]["access"]["fetch"]
    else:
        models["companies"]["access"]["fetch"] = fetch
    assert _tenant_codes(models) == [TENANT_TABLE_SYSTEM_FETCH]


def test_a_system_fetch_rule_is_enough():
    models = _models()
    models["companies"]["access"]["fetch"] = [{"role": "user"}, {"role": "system"}]
    assert _tenant_codes(models) == []


def test_a_restore_rule_for_a_named_role_is_a_warning():
    models = _models()
    models["companies"]["access"]["restore"] = [{"role": "system"}, {"role": "user"}, {"role": "*"}]
    problems = [p for p in _problems(models) if p.code.startswith("tenant")]
    assert [(p.code, p.severity) for p in problems] == [(TENANT_TABLE_RESTORE_RULE, WARNING)]
    assert "role 'user'" in problems[0].message
