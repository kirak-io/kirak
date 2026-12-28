# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
AccessPolicyEngine -- unified permission + row-level security for Kirak.

Every operation goes through the POLICY PATH:
  - model must have an "access" block; absent block = deny (no policy = no access)
  - Role must be listed in access[operation] array (deny-by-default)
  - Rule with condition = parameterized SQL WHERE fragment (row-level security)
  - Rule without condition = full unrestricted access for that role
  - Model with a "tenant" key: every rule of every role but system is also limited to the
    caller's tenants (<tenant column> IN (...)), whatever its condition says

The engine is stateless -- every call is self-contained, safe with connection pools.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from .access_levels import SYSTEM_ROLE
from .exceptions import PermissionDenied

_logger = logging.getLogger(__name__)

# Problem codes of access_config_problem (kirak/core/problem_codes.py).
ACCESS_CONDITION = "access_condition"
TENANT_ROLES_MISPLACED = "tenant_roles_misplaced"
TENANT_MEMBERSHIPS_PLACEHOLDER = "tenant_memberships_placeholder"


class AccessPolicyEngine:
    # The caller key holding the membership list; a list cannot fill a placeholder.
    _TENANT_MEMBERSHIPS_KEY = "tenant_memberships"

    # Matches {variable_name} placeholders in condition strings
    PLACEHOLDER_RE = re.compile(r'\{(\w+)\}')

    # Matches simple equality: "field = {variable}" -- used for CREATE injection
    SIMPLE_EQ_RE = re.compile(r'^\s*(\w+)\s*=\s*\{(\w+)\}\s*$')

    # Safe RLS condition grammar: one or more clauses joined by AND/OR.
    #
    # Each clause is one of:
    #   <col> IS [NOT] NULL                          -- nullability check, no right-hand value
    #   <col> <compare_op> {var}|number|NULL|TRUE|FALSE   -- equality / range comparison
    #
    # Column identifiers must start with a letter or underscore so that numeric
    # tautologies like "1=1" are rejected at the grammar level.
    # IS NOT NULL must precede IS NULL in the alternation to avoid a partial match.
    _SAFE_CLAUSE = (
        r'[a-zA-Z_]\w*'   # column identifier (letter/underscore start rejects "1=1")
        r'\s*'
        r'(?:'
        r'(?:IS\s+NOT\s+NULL|IS\s+NULL)'                                      # nullability -- no value
        r'|'
        r'(?:=|!=|<>|<=|>=|<|>|LIKE)\s*(?:\{\w+\}|\d[\d.]*|NULL|TRUE|FALSE)'  # comparison with value
        r')'
    )
    _SAFE_CONDITION_RE = re.compile(
        rf'^\s*{_SAFE_CLAUSE}(?:\s+(?:AND|OR)\s+{_SAFE_CLAUSE})*\s*$',
        re.IGNORECASE,
    )

    # ------------------------------------------------------------------ #
    # Field-level security (v2: access.fields)                           #
    # ------------------------------------------------------------------ #

    @classmethod
    def get_allowed_read_fields(cls, model_config: dict, role: str) -> Optional[List[str]]:
        """Return field names the role may read via access.fields.

        Returns None when no access.fields block is present, signalling the
        caller to apply its own fallback (typically: all fields).
        """
        return cls._get_allowed_fields(model_config, role, "read")

    @classmethod
    def get_allowed_write_fields(cls, model_config: dict, role: str) -> Optional[List[str]]:
        """Return field names the role may write via access.fields.

        Returns None when no access.fields block is present, signalling the
        caller to apply its own fallback (typically: all non-PK fields).
        """
        return cls._get_allowed_fields(model_config, role, "write")

    @classmethod
    def _get_allowed_fields(
        cls, model_config: dict, role: str, permission: str
    ) -> Optional[List[str]]:
        """Core field-level security logic.

        access.fields semantics:
          - Field listed, non-empty array  -> role must appear in it, or "*" (any role).
          - Field listed, empty array []   -> nobody can access it.
          - Field absent from access.fields -> unrestricted (all roles allowed).

        Returns None when no access.fields block exists -- callers interpret
        None as "no field restriction; return all fields".
        """
        access_fields = model_config.get("access", {}).get("fields", {})
        if not access_fields:
            return None

        # System is a trusted internal actor; it bypasses CLS so the auth module
        # can read restricted fields (e.g. password hash) through the CRUD engine.
        if role == "system":
            return list(model_config.get("schema", {}).keys())

        fields = model_config.get("schema", {})
        allowed: List[str] = []
        for field_name in fields:
            field_restriction = access_fields.get(field_name)
            if field_restriction is None:
                # Not listed in access.fields -> no restriction for this field
                allowed.append(field_name)
            else:
                perm_list = field_restriction.get(permission)
                if perm_list is None or role in perm_list or "*" in perm_list:
                    allowed.append(field_name)
                # perm_list == [] -> nobody -> skip
        return allowed

    # ------------------------------------------------------------------ #
    # Startup validation                                                   #
    # ------------------------------------------------------------------ #

    @classmethod
    def validate_condition(cls, condition: str) -> bool:
        """Return True only if the condition matches the safe grammar."""
        return bool(cls._SAFE_CONDITION_RE.match(condition))

    @classmethod
    def validate_access_configs(cls, models: dict, strict_mode: bool = False) -> Tuple[bool, str]:
        """Walk all access blocks and reject any condition outside the safe grammar.

        Called at startup by validate_models_config() so misconfigured conditions
        fail loudly rather than being injected silently into SQL at request time.

        Args:
            models: Model config dict.
            strict_mode: When True, models without an access block raise an error
                         instead of just logging a warning. Set via strict_access
                         in kirak.json.
        """
        code, message = cls.access_config_problem(models, strict_mode)
        return not code, message

    @classmethod
    def access_config_problem(cls, models: dict, strict_mode: bool = False) -> Tuple[str, str]:
        """The problem code and message of the first startup problem in the access blocks, or
        ("", "") when there is none. See validate_access_configs."""
        for model_name, model_config in models.items():
            access = model_config.get("access", {})
            schema = model_config.get("schema", {})
            is_tenant_model = cls._tenant_column(model_config) is not None
            for operation, rules in access.items():
                if not isinstance(rules, list):
                    continue
                for rule in rules:
                    condition = rule.get("condition", "")
                    if condition and not cls.validate_condition(condition):
                        return ACCESS_CONDITION, (
                            f"Unsafe RLS condition in model '{model_name}', "
                            f"operation '{operation}', role '{rule.get('role', '?')}': "
                            f"'{condition}'. Conditions must match: "
                            f"<field> <operator> {{variable}} [AND|OR ...]"
                        )
                    if condition:
                        bad_column = cls._boolean_literal_clause(condition, schema)
                        if bad_column:
                            return ACCESS_CONDITION, (
                                f"RLS condition in model '{model_name}', operation "
                                f"'{operation}', role '{rule.get('role', '?')}' compares "
                                f"boolean field '{bad_column}' to a numeric literal: "
                                f"'{condition}'. Use TRUE / FALSE instead -- PostgreSQL has "
                                f"no boolean = integer operator, so a numeric literal there "
                                f"fails at request time on that field."
                            )
                    tenant_code, tenant_message = cls._tenant_rule_problem(
                        model_name, operation, rule, is_tenant_model
                    )
                    if tenant_code:
                        return tenant_code, tenant_message
        unprotected = [name for name, cfg in models.items() if not cfg.get("access")]
        if unprotected:
            if strict_mode:
                return ACCESS_CONDITION, (
                    f"strict_access is enabled but these models have no access policy: "
                    f"{unprotected}. Add an 'access' block to each model."
                )
            _logger.warning("Models with no access policy (all operations will be denied): %s", unprotected)
        return "", ""

    @classmethod
    def _tenant_rule_problem(
        cls, model_name: str, operation: str, rule: dict, is_tenant_model: bool
    ) -> Tuple[str, str]:
        """A rule's tenant setting that Core would silently ignore, or ("", "")."""
        where = f"Model '{model_name}', operation '{operation}', role '{rule.get('role', '?')}'"
        if "tenant_roles" in rule and not is_tenant_model:
            return TENANT_ROLES_MISPLACED, (
                f"{where}: tenant_roles applies only to a model with a 'tenant' key; "
                f"this model has none, so it would be ignored."
            )
        if "tenant_roles" in rule and rule.get("role") == SYSTEM_ROLE:
            return TENANT_ROLES_MISPLACED, (
                f"{where}: tenant_roles on a system rule would be ignored: system is not "
                f"limited to tenants. Remove it."
            )
        if cls._TENANT_MEMBERSHIPS_KEY in cls.PLACEHOLDER_RE.findall(rule.get("condition") or ""):
            return TENANT_MEMBERSHIPS_PLACEHOLDER, (
                f"{where}: {{{cls._TENANT_MEMBERSHIPS_KEY}}} cannot be a placeholder: the caller's "
                f"memberships are a list. Core already limits a tenant model to the caller's "
                f"tenants; use tenant_roles to narrow them by membership role."
            )
        return "", ""

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    @classmethod
    def check_and_get_rls(
        cls,
        model_config: dict,
        operation: str,
        current_user: dict,
        dialect=None,
        param_index: int = 0,
        column_prefix: str = "",
    ) -> Tuple[bool, Optional[str], List[Any], int]:
        """Permission check + optional RLS WHERE fragment.

        Args:
            model_config:  The model's config dict from models.json
            operation:     Exact operation name -- "fetch", "search", "create", etc.
            current_user:  Dict with at least "role" and any claim fields
            dialect:       Database dialect for placeholder generation (None -> MySQL %s)
            param_index:   Starting placeholder index (PostgreSQL $N continuity)
            column_prefix: Prepended to each condition column, e.g. "main." or "rel_0.",
                            so the fragment is unambiguous once joined to other tables.

        Returns:
            (allowed, rls_fragment, rls_params, new_param_index)

            allowed         bool      -- False -> caller must return 403
            rls_fragment    str|None  -- SQL fragment to AND into WHERE, or None
            rls_params      list      -- values for the fragment's placeholders
            new_param_index int       -- continue building query from this index
        """
        if "access" in model_config:
            return cls._new_path(
                model_config["access"], operation, current_user, dialect, param_index, column_prefix,
                cls._tenant_column(model_config),
            )
        # No access block -> deny (no policy configured means no access)
        return False, None, [], param_index

    @classmethod
    def extract_create_fields(
        cls,
        model_config: dict,
        operation: str,
        current_user: dict,
    ) -> Dict[str, Any]:
        """Extract ownership fields to auto-inject into INSERT data for CREATE.

        Only works when model has an "access" block.
        Only injects fields whose condition is a simple equality: "field = {variable}".
        Complex conditions (subqueries, OR, AND) are skipped -- log a warning instead.

        Returns:
            Dict of {field_name: value} to merge into validated_data.
            Empty dict if nothing to inject.
        """
        if "access" not in model_config:
            return {}

        role = current_user.get("role", "guest")
        rules = model_config["access"].get(operation, [])
        rule = cls._find_rule(rules, role)

        if rule is None:
            return {}

        condition = rule.get("condition", "")
        if not condition:
            return {}

        match = cls.SIMPLE_EQ_RE.match(condition)
        if not match:
            # Complex condition -- cannot safely express as an INSERT field
            return {}

        field_name = match.group(1)
        var_name = match.group(2)
        value = current_user.get(var_name)
        return {field_name: value}

    @classmethod
    def check_owner_fields(cls, model_config: dict, operation: str, current_user: dict, data: dict) -> None:
        """Refuse new values that would move a row out of the caller's rows.

        The operation's row condition selects which rows an update may touch; a simple one
        ("owner_id = {user_id}") also pins that field, so it may only be set to the caller's
        own value -- otherwise a user could hand a row to another account. Compared as
        strings: the claim may be a string where the column holds an integer.
        """
        for field, value in cls.extract_create_fields(model_config, operation, current_user).items():
            if field in data and str(data[field]) != str(value):
                raise PermissionDenied(f"Cannot override '{field}': restricted by access policy")

    @classmethod
    def write_check_condition(cls, model_config: dict, operation: str, current_user: dict) -> Optional[str]:
        """The role's row condition for a write when the database must check the new values
        against it (utils/row_check.py): any condition but one simple equality, which
        extract_create_fields / check_owner_fields enforce without a query."""
        rules = model_config.get("access", {}).get(operation, [])
        rule = cls._find_rule(rules, current_user.get("role", "guest"))
        condition = rule.get("condition") if rule else None
        if not condition or cls.SIMPLE_EQ_RE.match(condition):
            return None
        return condition

    @classmethod
    def tenant_scope(cls, model_config: dict, operation: str, current_user: dict) -> Optional[Tuple[str, List[Any]]]:
        """(tenant column, the caller's tenant ids the operation's rule covers) when Core limits
        this caller to tenants on this model, else None: a model without "tenant", or system."""
        column = cls._tenant_column(model_config)
        role = current_user.get("role", "guest")
        if column is None or role == SYSTEM_ROLE:
            return None
        rule = cls._find_rule(model_config.get("access", {}).get(operation) or [], role)
        return column, cls._rule_tenants(rule, current_user) if rule else []

    @classmethod
    def allows_null_owner(cls, model_config: dict, field: str, role: str) -> bool:
        """Whether the model deliberately treats a NULL `field` as reachable for this
        role, rather than it being an orphan nobody can ever read back: true when the
        role's `fetch` or `search` rule has a bare `field IS NULL` clause (e.g. a guest's
        conversation, `user_id = {user_id} OR user_id IS NULL`). Used to tell that
        apart from a genuinely missing ownership claim, which must be refused
        instead of silently writing NULL."""
        access = model_config.get("access", {})
        null_clause = re.compile(rf'^\s*{re.escape(field)}\s+IS\s+NULL\s*$', re.IGNORECASE)
        for operation in ("fetch", "search"):
            rule = cls._find_rule(access.get(operation, []), role)
            condition = rule.get("condition") if rule else None
            if not condition:
                continue
            for clause in re.split(r'\s+(?:AND|OR)\s+', condition, flags=re.IGNORECASE):
                if null_clause.match(clause):
                    return True
        return False

    @classmethod
    def condition_columns(cls, condition: str) -> List[str]:
        """The column at the start of each AND/OR clause of a safe-grammar condition."""
        parts = re.split(r'\s+(?:AND|OR)\s+', condition, flags=re.IGNORECASE)
        return [re.match(r'\s*([a-zA-Z_]\w*)', part).group(1) for part in parts]

    # A clause comparing a column to a bare numeric literal (not {var}, NULL, TRUE or
    # FALSE): "is_active = 1", not "is_active = TRUE" or "department_id = {department_id}".
    _NUMERIC_LITERAL_CLAUSE_RE = re.compile(
        r'^\s*([a-zA-Z_]\w*)\s*(?:=|!=|<>|<=|>=|<|>|LIKE)\s*(\d[\d.]*)\s*$'
    )

    @classmethod
    def _boolean_literal_clause(cls, condition: str, schema: Dict) -> Optional[str]:
        """The column name of the first clause comparing a boolean-typed field to a bare
        numeric literal, or None. MySQL and SQLite store a boolean as an integer and accept
        "is_active = 1"; PostgreSQL has no boolean = integer operator and answers 500 at
        request time. TRUE / FALSE (also accepted by the grammar) work on every engine."""
        for part in re.split(r'\s+(?:AND|OR)\s+', condition, flags=re.IGNORECASE):
            match = cls._NUMERIC_LITERAL_CLAUSE_RE.match(part)
            if match and schema.get(match.group(1), {}).get("type") == "boolean":
                return match.group(1)
        return None

    @classmethod
    def refusal_test(
        cls,
        condition: str,
        current_user: dict,
        new_values: Dict[str, Any],
        dialect,
        param_index: int,
        column_prefix: str = "",
    ) -> Tuple[str, List[Any], int]:
        """SQL that is true when a row, with new_values written over its columns, does not
        satisfy condition (false or NULL, as WHERE treats NULL). A written column becomes
        CASE WHEN 1 = 1 THEN <value> ELSE <column> END: the column gives the value its type,
        which PostgreSQL cannot infer for a parameter compared with another parameter.

        Returns (sql, params, new_param_index)."""
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'

        def placeholder() -> str:
            nonlocal param_index
            param_index += 1
            return dialect.placeholder(param_index - 1) if dialect else "%s"

        params: List[Any] = []
        out: List[str] = []
        for i, part in enumerate(re.split(r'(\s+(?:AND|OR)\s+)', condition, flags=re.IGNORECASE)):
            if i % 2 == 1:
                out.append(part)
                continue
            match = re.match(r'(\s*)([a-zA-Z_]\w*)', part)
            column = f"{column_prefix}{qi(match.group(2))}"
            if match.group(2) in new_values:
                column = f"CASE WHEN 1 = 1 THEN {placeholder()} ELSE {column} END"
                params.append(new_values[match.group(2)])
            rest = part[match.end():]
            for var in cls.PLACEHOLDER_RE.finditer(rest):
                params.append(current_user.get(var.group(1)))
            rest = cls.PLACEHOLDER_RE.sub(lambda _: placeholder(), rest)
            out.append(f"{match.group(1)}{column}{rest}")
        return f"CASE WHEN ({''.join(out)}) THEN 0 ELSE 1 END = 1", params, param_index

    # ------------------------------------------------------------------ #
    # Internal: new access-block path                                     #
    # ------------------------------------------------------------------ #

    @classmethod
    def _new_path(
        cls,
        access_config: dict,
        operation: str,
        current_user: dict,
        dialect,
        param_index: int,
        column_prefix: str = "",
        tenant_column: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], List[Any], int]:
        role = current_user.get("role", "guest")
        rules = access_config.get(operation)

        if rules is None:
            # Operation not defined in access block -> denied
            return False, None, [], param_index

        rule = cls._find_rule(rules, role)
        if rule is None:
            # Role not listed, no wildcard -> denied
            return False, None, [], param_index

        if tenant_column is not None and role != SYSTEM_ROLE:
            return cls._tenant_path(rule, current_user, tenant_column, dialect, param_index, column_prefix)

        condition = rule.get("condition")
        if not condition:
            # Role listed with no condition -> unrestricted access
            return True, None, [], param_index

        fragment, params, new_index = cls._resolve_condition(
            condition, current_user, dialect, param_index, column_prefix
        )
        if role == SYSTEM_ROLE and operation != "create" and cls._never_met(condition, current_user):
            # System has no user_id or other claims, so the condition matches no row: refused like a
            # role with no rule rather than answering on zero rows. Create is left out: it pins
            # the condition's columns on the new row instead of filtering. The fragment is kept for
            # callers that read only it.
            _logger.warning(
                "Role system refused %s: the condition '%s' needs a claim system does not have. "
                "Add {\"role\": \"system\"} to the model's access.%s.", operation, condition, operation)
            return False, fragment, params, new_index
        return True, fragment, params, new_index

    @classmethod
    def _tenant_path(
        cls,
        rule: dict,
        current_user: dict,
        tenant_column: str,
        dialect,
        param_index: int,
        column_prefix: str,
    ) -> Tuple[bool, Optional[str], List[Any], int]:
        """A tenant model's rule for a caller other than system: the rule's own condition, if any,
        AND the tenant clause. The condition is parenthesized so an OR in it cannot reach rows
        outside the caller's tenants."""
        fragment, params = "", []
        condition = rule.get("condition")
        if condition:
            fragment, params, param_index = cls._resolve_condition(
                condition, current_user, dialect, param_index, column_prefix
            )
        tenant_sql, tenant_params, param_index = cls._tenant_clause(
            tenant_column, cls._rule_tenants(rule, current_user), dialect, param_index, column_prefix
        )
        if fragment:
            return True, f"({fragment}) AND {tenant_sql}", params + tenant_params, param_index
        return True, tenant_sql, tenant_params, param_index

    @staticmethod
    def _tenant_column(model_config: dict) -> Optional[str]:
        """The column a tenant model is scoped by: the "tenant" key's column name, or id on the
        tenant table ({"self": true, ...}). None for a model without "tenant"."""
        tenant = model_config.get("tenant")
        if isinstance(tenant, str):
            return tenant
        if isinstance(tenant, dict) and tenant.get("self"):
            return "id"
        return None

    @staticmethod
    def _rule_tenants(rule: dict, current_user: dict) -> List[Any]:
        """The caller's tenant ids this rule covers: those whose membership role is in the rule's
        tenant_roles, or all of them without tenant_roles."""
        roles = rule.get("tenant_roles")
        return [
            membership["tenant_id"]
            for membership in current_user.get("tenant_memberships") or []
            if roles is None or membership.get("role") in roles
        ]

    @staticmethod
    def _tenant_clause(
        column: str,
        tenant_ids: List[Any],
        dialect,
        param_index: int,
        column_prefix: str = "",
    ) -> Tuple[str, List[Any], int]:
        """<column> IN (<one placeholder per tenant>). With no tenants, 1 = 0: no row matches,
        and no query carries an empty IN list, which is a syntax error."""
        if not tenant_ids:
            return "1 = 0", [], param_index
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        placeholders = []
        for _ in tenant_ids:
            placeholders.append(dialect.placeholder(param_index) if dialect else "%s")
            param_index += 1
        sql = f"{column_prefix}{qi(column)} IN ({', '.join(placeholders)})"
        return sql, list(tenant_ids), param_index

    @classmethod
    def _never_met(cls, condition: str, current_user: dict) -> bool:
        """Whether the condition can match no row for this caller: every OR branch compares a column
        with a placeholder the caller has no value for (a comparison with NULL is never true). The
        grammar has no parentheses, so AND binds within each OR branch."""
        for branch in re.split(r'\s+OR\s+', condition, flags=re.IGNORECASE):
            names = cls.PLACEHOLDER_RE.findall(branch)
            if not any(current_user.get(name) is None for name in names):
                return False
        return True

    # ------------------------------------------------------------------ #
    # Internal: rule matching                                             #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _find_rule(rules: list, role: str) -> Optional[dict]:
        """Exact match first, wildcard fallback."""
        wildcard = None
        for r in rules:
            r_role = r.get("role")
            if r_role == role:
                return r
            if r_role == "*":
                wildcard = r
        return wildcard

    # ------------------------------------------------------------------ #
    # Internal: condition resolution                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _quote_condition_columns(condition: str, qi, column_prefix: str = "") -> str:
        """Quote the column identifier at the start of each AND/OR clause, qualified
        with column_prefix (e.g. "main." or "rel_0.") so the fragment stays unambiguous
        once the table it names is joined alongside others with the same column name.

        The safe grammar guarantees every clause begins with a column name
        followed by whitespace and an operator. Split on AND/OR connectors
        (preserving them), quote the leading identifier in each clause.
        """
        parts = re.split(r'(\s+(?:AND|OR)\s+)', condition, flags=re.IGNORECASE)
        quoted: List[str] = []
        for i, part in enumerate(parts):
            if i % 2 == 1:
                quoted.append(part)
            else:
                m = re.match(r'^(\s*)([a-zA-Z_]\w*)(\s+)', part)
                if m:
                    quoted.append(m.group(1) + column_prefix + qi(m.group(2)) + m.group(3) + part[m.end():])
                else:
                    quoted.append(part)
        return "".join(quoted)

    @classmethod
    def _resolve_condition(
        cls,
        condition: str,
        current_user: dict,
        dialect,
        param_index: int,
        column_prefix: str = "",
    ) -> Tuple[str, List[Any], int]:
        """Replace {variable} placeholders with parameterized SQL.

        Never embeds values into the SQL string -- always uses placeholders.
        Missing current_user key -> value None -> col = NULL -> 0 rows (safe-deny).
        """
        qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
        condition = cls._quote_condition_columns(condition, qi, column_prefix)

        params: List[Any] = []
        result_parts: List[str] = []
        last_end = 0

        for match in cls.PLACEHOLDER_RE.finditer(condition):
            result_parts.append(condition[last_end:match.start()])
            var_name = match.group(1)
            value = current_user.get(var_name)
            ph = dialect.placeholder(param_index) if dialect else "%s"
            result_parts.append(ph)
            params.append(value)
            param_index += 1
            last_end = match.end()

        result_parts.append(condition[last_end:])
        fragment = "".join(result_parts)
        return fragment, params, param_index
