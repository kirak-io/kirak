# SPDX-License-Identifier: Apache-2.0
"""Tests for AccessPolicyEngine._SAFE_CONDITION_RE injection safety (VAL-02)."""
import pytest
from kirak.core.access import AccessPolicyEngine


# Safe grammar: one or more "<field> <op> {var}|number|NULL" joined by AND/OR.
# Ops: =, !=, <>, <=, >=, <, >, LIKE, IS NULL, IS NOT NULL
_VALID = [
    "user_id = {user_id}",
    "id = {id}",
    "status = {status}",
    "age > {min_age}",
    "score >= {threshold}",
    "price < {max_price}",
    "count <= {limit}",
    "name != {name}",
    "label <> {label}",
    "title LIKE {pattern}",
    "deleted_at IS NULL",
    "id IS NOT NULL",
    "user_id = {user_id} AND org_id = {org_id}",
    "role = {role} OR id = {id}",
    "count > 0",
    "price <= 99.99",
    "status = {status} AND deleted_at IS NULL",
    "id IS NOT NULL AND user_id = {user_id}",
    "amount >= {min} AND amount <= {max}",
    "is_active = TRUE",
    "is_active = false",
    "department_id = {department_id} AND is_active = TRUE",
]

_INVALID = [
    # Tautology injection
    "1=1",
    "1 = 1",
    "id = 1 OR 1=1",
    # UNION injection
    "id = {id} UNION SELECT * FROM users",
    "user_id = {user_id} UNION ALL SELECT 1,2,3",
    # Subquery injection
    "id = (SELECT id FROM users LIMIT 1)",
    "(SELECT COUNT(*) FROM users) > 0",
    "id IN (SELECT id FROM users)",
    # Stacked query injection
    "id = 1; DROP TABLE users; --",
    "id = {id}; DROP TABLE users",
    # Comment injection
    "id = 1 -- comment",
    "id = 1 /* comment */",
    # String literal injection
    "name LIKE '%admin%'",
    "email = '' OR ''=''",
    # Hex / encoded values
    "id = 0x1",
    # CAST
    "id = CAST(1 AS CHAR)",
    # Empty string
    "",
    # Bare keyword
    "SELECT",
    "DROP",
    # Newline-injected tautology
    "id = {id}\nAND 1=1",
    # Note: "NULL IS NULL" is a known grammar limitation -- SQL keywords are not
    # excluded from the column-identifier pattern. Conditions come from config,
    # not user input, so this edge case carries low practical risk.
]


class TestSafeConditionRegexValid:
    @pytest.mark.parametrize("condition", _VALID)
    def test_valid_condition_passes(self, condition):
        assert AccessPolicyEngine.validate_condition(condition), (
            f"Expected valid but rejected: {condition!r}"
        )


class TestSafeConditionRegexInjection:
    @pytest.mark.parametrize("condition", _INVALID)
    def test_injection_payload_rejected(self, condition):
        assert not AccessPolicyEngine.validate_condition(condition), (
            f"Expected rejected but passed: {condition!r}"
        )


class TestValidateAccessConfigs:
    def test_valid_config_returns_true(self):
        models = {
            "posts": {
                "access": {
                    "fetch": [{"role": "user", "condition": "user_id = {user_id}"}]
                }
            }
        }
        ok, msg = AccessPolicyEngine.validate_access_configs(models)
        assert ok
        assert msg == ""

    def test_unsafe_condition_returns_false(self):
        models = {
            "posts": {
                "access": {
                    "fetch": [{"role": "user", "condition": "1=1"}]
                }
            }
        }
        ok, msg = AccessPolicyEngine.validate_access_configs(models)
        assert not ok
        assert "Unsafe RLS condition" in msg

    def test_strict_mode_rejects_models_without_access(self):
        models = {"posts": {"fields": {"title": {"type": "string"}}}}
        ok, msg = AccessPolicyEngine.validate_access_configs(models, strict_mode=True)
        assert not ok
        assert "strict_access" in msg

    def test_non_strict_mode_warns_but_passes_for_missing_access(self):
        models = {"posts": {"fields": {"title": {"type": "string"}}}}
        ok, msg = AccessPolicyEngine.validate_access_configs(models, strict_mode=False)
        assert ok
        assert msg == ""


class TestBooleanLiteralValidation:
    """'is_active = 1' passes the grammar but 500s on PostgreSQL, which has no
    boolean = integer operator (MySQL and SQLite store a boolean as an integer and accept
    it). TRUE / FALSE work on every engine, so a numeric literal against a boolean-typed
    field is refused at startup instead."""

    def _model(self, condition):
        return {
            "flags": {
                "schema": {"is_active": {"type": "boolean"}, "priority": {"type": "integer"}},
                "access": {"fetch": [{"role": "user", "condition": condition}]},
            }
        }

    def test_numeric_literal_on_boolean_field_is_rejected(self):
        ok, msg = AccessPolicyEngine.validate_access_configs(self._model("is_active = 1"))
        assert not ok
        assert "is_active" in msg and "TRUE" in msg

    def test_true_false_on_boolean_field_is_accepted(self):
        ok, _ = AccessPolicyEngine.validate_access_configs(self._model("is_active = TRUE"))
        assert ok

    def test_numeric_literal_on_a_non_boolean_field_is_unaffected(self):
        ok, _ = AccessPolicyEngine.validate_access_configs(self._model("priority = 1"))
        assert ok

    def test_numeric_literal_on_boolean_field_inside_a_compound_condition_is_rejected(self):
        ok, msg = AccessPolicyEngine.validate_access_configs(
            self._model("priority = {priority} AND is_active = 1")
        )
        assert not ok
        assert "is_active" in msg


class TestAllowsNullOwner:
    """The missing-claim refusal must not break a model that deliberately makes a
    NULL owner reachable (e.g. rows guests share,
    `fetch: "user_id = {user_id} OR user_id IS NULL"`)."""

    def test_fetch_rule_with_is_null_clause_allows_it(self):
        model = {"access": {"fetch": [{"role": "*", "condition": "user_id = {user_id} OR user_id IS NULL"}]}}
        assert AccessPolicyEngine.allows_null_owner(model, "user_id", "guest") is True

    def test_fetch_rule_without_is_null_clause_does_not_allow_it(self):
        model = {"access": {"fetch": [{"role": "user", "condition": "tenant_id = {tenant_id}"}]}}
        assert AccessPolicyEngine.allows_null_owner(model, "tenant_id", "user") is False

    def test_no_fetch_or_search_rule_at_all_does_not_allow_it(self):
        model = {"access": {"create": [{"role": "user", "condition": "tenant_id = {tenant_id}"}]}}
        assert AccessPolicyEngine.allows_null_owner(model, "tenant_id", "user") is False

    def test_search_rule_is_also_checked(self):
        model = {"access": {"search": [{"role": "*", "condition": "owner_id IS NULL OR owner_id = {user_id}"}]}}
        assert AccessPolicyEngine.allows_null_owner(model, "owner_id", "guest") is True

    def test_is_null_on_a_different_field_does_not_match(self):
        model = {"access": {"fetch": [{"role": "*", "condition": "deleted_at IS NULL"}]}}
        assert AccessPolicyEngine.allows_null_owner(model, "user_id", "guest") is False


class TestRLSColumnQuoting:
    def _make_dialect(self, name="mysql"):
        from unittest.mock import MagicMock
        d = MagicMock()
        if name == "mysql":
            d.quote_identifier.side_effect = lambda n: f"`{n}`"
            d.placeholder.side_effect = lambda i: "%s"
        else:
            d.quote_identifier.side_effect = lambda n: f'"{n}"'
            d.placeholder.side_effect = lambda i: f"${i + 1}"
        return d

    def test_mysql_single_clause_column_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, _, _ = AccessPolicyEngine._resolve_condition(
            "user_id = {user_id}", {"user_id": 42}, dialect, 0
        )
        assert fragment == "`user_id` = %s"

    def test_mysql_reserved_word_column_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, _, _ = AccessPolicyEngine._resolve_condition(
            "key = {key}", {"key": "abc"}, dialect, 0
        )
        assert fragment == "`key` = %s"

    def test_postgres_single_clause_column_quoted(self):
        dialect = self._make_dialect("postgres")
        fragment, _, _ = AccessPolicyEngine._resolve_condition(
            "user_id = {user_id}", {"user_id": 42}, dialect, 0
        )
        assert fragment == '"user_id" = $1'

    def test_multi_clause_and_all_columns_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, params, _ = AccessPolicyEngine._resolve_condition(
            "user_id = {user_id} AND org_id = {org_id}",
            {"user_id": 1, "org_id": 2}, dialect, 0
        )
        assert fragment == "`user_id` = %s AND `org_id` = %s"
        assert params == [1, 2]

    def test_multi_clause_or_all_columns_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, _, _ = AccessPolicyEngine._resolve_condition(
            "role = {role} OR id = {id}", {"role": "admin", "id": 5}, dialect, 0
        )
        assert fragment == "`role` = %s OR `id` = %s"

    def test_is_null_clause_column_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, params, _ = AccessPolicyEngine._resolve_condition(
            "deleted_at IS NULL", {}, dialect, 0
        )
        assert fragment == "`deleted_at` IS NULL"
        assert params == []

    def test_mixed_clauses_all_columns_quoted(self):
        dialect = self._make_dialect("mysql")
        fragment, _, _ = AccessPolicyEngine._resolve_condition(
            "status = {status} AND deleted_at IS NULL",
            {"status": "active"}, dialect, 0
        )
        assert fragment == "`status` = %s AND `deleted_at` IS NULL"


class TestCheckOwnerFields:
    """New values may not move a row out of the caller's rows."""

    _MODEL = {"access": {"update": [
        {"role": "user", "condition": "owner_id = {user_id}"},
        {"role": "editor", "condition": "owner_id = {user_id} OR team_id = {team_id}"},
        {"role": "admin"},
    ]}}
    _USER = {"role": "user", "user_id": "7"}

    def test_another_owner_is_refused(self):
        from kirak.core.exceptions import PermissionDenied
        with pytest.raises(PermissionDenied, match="owner_id"):
            AccessPolicyEngine.check_owner_fields(self._MODEL, "update", self._USER, {"owner_id": 8})

    def test_own_value_passes_when_the_claim_is_a_string(self):
        AccessPolicyEngine.check_owner_fields(self._MODEL, "update", self._USER, {"owner_id": 7, "title": "x"})

    def test_data_without_the_field_passes(self):
        AccessPolicyEngine.check_owner_fields(self._MODEL, "update", self._USER, {"title": "x"})

    @pytest.mark.parametrize("user", [{"role": "admin", "user_id": "1"}, {"role": "editor", "user_id": "7"}])
    def test_no_simple_condition_means_no_pinned_field(self, user):
        AccessPolicyEngine.check_owner_fields(self._MODEL, "update", user, {"owner_id": 8})


class TestRefusalTest:
    """The database checks a write's new values against any other row condition."""

    def test_only_a_condition_other_than_a_simple_equality_is_checked_by_query(self):
        model = TestCheckOwnerFields._MODEL
        assert AccessPolicyEngine.write_check_condition(model, "update", {"role": "user"}) is None
        assert AccessPolicyEngine.write_check_condition(model, "update", {"role": "admin"}) is None
        assert AccessPolicyEngine.write_check_condition(model, "update", {"role": "editor"}) == (
            "owner_id = {user_id} OR team_id = {team_id}")

    def test_written_columns_take_the_new_values_in_placeholder_order(self):
        from kirak.core.database.dialects.postgres import PostgresDialect
        sql, params, next_index = AccessPolicyEngine.refusal_test(
            "owner_id = {user_id} OR team_id = {team_id}", {"user_id": 7, "team_id": 3},
            {"owner_id": 8}, PostgresDialect(), 2)
        assert sql == ('CASE WHEN (CASE WHEN 1 = 1 THEN $3 ELSE "owner_id" END = $4 '
                       'OR "team_id" = $5) THEN 0 ELSE 1 END = 1')
        assert params == [8, 7, 3] and next_index == 5

    def test_a_clause_without_spaces_and_a_null_check(self):
        sql, params, _ = AccessPolicyEngine.refusal_test(
            "status<2 AND owner_id IS NOT NULL", {}, {"status": 5}, None, 0, '"t".')
        assert sql == ('CASE WHEN (CASE WHEN 1 = 1 THEN %s ELSE "t"."status" END<2 '
                       'AND "t"."owner_id" IS NOT NULL) THEN 0 ELSE 1 END = 1')
        assert params == [5]
        assert AccessPolicyEngine.condition_columns("status<2 AND owner_id IS NOT NULL") == ["status", "owner_id"]


class TestTenantFilter:
    """On a model with a "tenant" key Core limits every rule of every role but system to the
    caller's tenants, outside the rule's own condition."""

    _MODEL = {"tenant": "company_id", "access": {
        "fetch": [{"role": "*"}],
        "update": [{"role": "*", "condition": "owner_id = {user_id}"}],
        "search": [{"role": "*", "condition": "owner_id = {user_id} OR is_public = TRUE"}],
        "delete": [{"role": "*", "tenant_roles": ["owner"]}],
        "count": [{"role": "admin"}],
    }}
    _USER = {"role": "user", "user_id": 7, "tenant_memberships": [
        {"tenant_id": 1, "role": "owner", "is_default": True},
        {"tenant_id": 2, "role": "member", "is_default": False},
    ]}

    @staticmethod
    def _rls(model, operation, user, dialect=None, param_index=0, column_prefix=""):
        from kirak.core.database.dialects.postgres import PostgresDialect
        return AccessPolicyEngine.check_and_get_rls(
            model, operation, user, dialect or PostgresDialect(), param_index, column_prefix)

    def test_a_rule_without_condition_is_limited_to_the_callers_tenants(self):
        assert self._rls(self._MODEL, "fetch", self._USER) == (True, '"company_id" IN ($1, $2)', [1, 2], 2)

    def test_a_condition_is_anded_with_the_tenant_clause(self):
        assert self._rls(self._MODEL, "update", self._USER) == (
            True, '("owner_id" = $1) AND "company_id" IN ($2, $3)', [7, 1, 2], 3)

    def test_an_or_condition_cannot_reach_another_tenant(self):
        allowed, fragment, params, _ = self._rls(self._MODEL, "search", self._USER)
        assert fragment == '("owner_id" = $1 OR "is_public" = TRUE) AND "company_id" IN ($2, $3)'
        assert params == [7, 1, 2]

    def test_tenant_roles_narrow_the_list(self):
        assert self._rls(self._MODEL, "delete", self._USER) == (True, '"company_id" IN ($1)', [1], 1)

    @pytest.mark.parametrize("user", [
        {"role": "user", "user_id": 7, "tenant_memberships": []},
        {"role": "user", "user_id": 7},
        {"role": "guest"},
    ])
    def test_no_memberships_match_no_row(self, user):
        assert self._rls(self._MODEL, "fetch", user, param_index=4) == (True, "1 = 0", [], 4)

    def test_three_tenants_continue_the_param_index_with_a_column_prefix(self):
        user = {**self._USER, "tenant_memberships": [{"tenant_id": t, "role": "member"} for t in (5, 6, 7)]}
        assert self._rls(self._MODEL, "fetch", user, param_index=3, column_prefix="rel_0.") == (
            True, 'rel_0."company_id" IN ($4, $5, $6)', [5, 6, 7], 6)

    def test_mysql_placeholders(self):
        from kirak.core.database.dialects.mysql import MySQLDialect
        assert self._rls(self._MODEL, "update", self._USER, MySQLDialect()) == (
            True, "(`owner_id` = %s) AND `company_id` IN (%s, %s)", [7, 1, 2], 3)

    def test_system_is_not_filtered(self):
        assert self._rls(self._MODEL, "fetch", {"role": "system"}) == (True, None, [], 0)

    def test_admin_is_filtered_under_its_own_rule_and_under_star(self):
        admin = {**self._USER, "role": "admin"}
        assert self._rls(self._MODEL, "count", admin)[1] == '"company_id" IN ($1, $2)'
        assert self._rls(self._MODEL, "fetch", admin)[1] == '"company_id" IN ($1, $2)'

    def test_a_role_without_a_rule_is_still_denied(self):
        assert self._rls(self._MODEL, "count", self._USER) == (False, None, [], 0)

    def test_the_tenant_table_filters_on_id(self):
        model = {"tenant": {"self": True, "creator_role": "owner"}, "access": {"fetch": [{"role": "*"}]}}
        assert self._rls(model, "fetch", self._USER) == (True, '"id" IN ($1, $2)', [1, 2], 2)

    def test_a_model_without_tenant_is_unchanged(self):
        model = {"access": self._MODEL["access"]}
        assert self._rls(model, "fetch", self._USER) == (True, None, [], 0)
        assert self._rls(model, "update", self._USER) == (True, '"owner_id" = $1', [7], 1)

    def test_the_pinning_helpers_see_only_the_rules_own_condition(self):
        assert AccessPolicyEngine.write_check_condition(self._MODEL, "fetch", self._USER) is None
        assert AccessPolicyEngine.extract_create_fields(
            {**self._MODEL, "access": {"create": [{"role": "*"}]}}, "create", self._USER) == {}

    def test_tenant_scope_is_the_column_and_the_rules_tenants(self):
        assert AccessPolicyEngine.tenant_scope(self._MODEL, "fetch", self._USER) == ("company_id", [1, 2])
        assert AccessPolicyEngine.tenant_scope(self._MODEL, "delete", self._USER) == ("company_id", [1])
        assert AccessPolicyEngine.tenant_scope(self._MODEL, "count", self._USER) == ("company_id", [])

    def test_tenant_scope_is_none_for_system_and_a_model_without_tenant(self):
        assert AccessPolicyEngine.tenant_scope(self._MODEL, "fetch", {"role": "system"}) is None
        assert AccessPolicyEngine.tenant_scope({"access": self._MODEL["access"]}, "fetch", self._USER) is None
