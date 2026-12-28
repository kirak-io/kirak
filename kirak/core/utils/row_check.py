# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The new-values half of a row rule (PostgreSQL's WITH CHECK), run before the write.

A row condition selects the rows a write may touch (the WHERE clause); the values written
must also satisfy it, or a user could hand a row to another account. A simple equality
(owner_id = {user_id}) is pinned without a query (AccessPolicyEngine.check_owner_fields).
Any other condition is evaluated by the database, on the new values, before the write: a
refused write changes nothing and uses no id.

    create        SELECT 1 FROM (SELECT 1) LEFT JOIN t ON 1 = 0 WHERE <refused on new values>
    update ...    SELECT id FROM t WHERE <write's WHERE> AND <refused on new values> FOR UPDATE

Without transactions nothing holds the rows between that read and the write,
so the update check is a condition of the write itself (changed_rows_guard):

    UPDATE t SET ... WHERE <write's WHERE>
      AND NOT EXISTS (SELECT 1 FROM t AS kirak_check WHERE <write's WHERE> AND <refused>)
"""
from typing import Any, Dict, List, Optional, Tuple

from ..access import AccessPolicyEngine
from ..exceptions import PermissionDenied


def _refused(model_name: str) -> PermissionDenied:
    return PermissionDenied(f"The new values are outside your rows of {model_name}: restricted by access policy")


async def check_new_row(cur, model_config: dict, model_name: str, table_name: str, operation: str,
                        current_user: dict, values: Dict[str, Any], dialect) -> None:
    """Refuse a row about to be inserted whose values fail the operation's row condition.
    A column not in values has the model's default, as the database will give it."""
    condition = AccessPolicyEngine.write_check_condition(model_config, operation, current_user)
    if condition is None:
        return
    schema = model_config.get("schema", {})
    row = {column: values.get(column, schema.get(column, {}).get("default"))
           for column in AccessPolicyEngine.condition_columns(condition)}
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    qt = qi(table_name)
    # The LEFT JOIN on no row puts the table's columns in scope (all NULL) for their types.
    test, params, _ = AccessPolicyEngine.refusal_test(condition, current_user, row, dialect, 0, f"{qt}.")
    await cur.execute(f"SELECT 1 AS refused FROM (SELECT 1 AS kirak_one) AS kirak_one "
                      f"LEFT JOIN {qt} ON 1 = 0 WHERE {test}", tuple(params))
    if await cur.fetchone():
        raise _refused(model_name)


async def check_changed_rows(cur, model_config: dict, model_name: str, table_name: str, operation: str,
                             current_user: dict, values: Dict[str, Any], dialect,
                             where_clause: str, where_params: List[Any]) -> None:
    """Refuse a write when a row it reaches (where_clause, numbered from the first
    placeholder) would fail the operation's row condition with values written over it.
    The rows are locked until the write, in the caller's transaction."""
    condition = AccessPolicyEngine.write_check_condition(model_config, operation, current_user)
    if condition is None or not set(values) & set(AccessPolicyEngine.condition_columns(condition)):
        return
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    test, params, _ = AccessPolicyEngine.refusal_test(
        condition, current_user, values, dialect, len(where_params))
    lock = dialect.lock_rows() if dialect else ""
    await cur.execute(f"SELECT id FROM {qi(table_name)} WHERE ({where_clause}) AND {test} LIMIT 1 {lock}",
                      tuple(where_params + params))
    if await cur.fetchone():
        raise _refused(model_name)


def changed_rows_guard(model_config: dict, operation: str, current_user: dict, values: Dict[str, Any],
                       dialect, table_name: str, where_clause: str, where_params: List[Any],
                       param_index: int) -> Tuple[str, List[Any]]:
    """check_changed_rows as a condition to AND into the write's WHERE: false when a row the
    write reaches would fail the row condition with values written over it, so the write
    then changes no row. where_clause is the write's WHERE numbered from param_index, the
    guard's first placeholder. Returns (sql, params); ("", []) when there is nothing to check.
    The caller runs check_changed_rows when the write changed nothing, to tell a refusal from
    no row matching."""
    if not needs_transaction(model_config, operation, current_user, values):
        return "", []
    condition = AccessPolicyEngine.write_check_condition(model_config, operation, current_user)
    qi = dialect.quote_identifier
    # Unqualified, the subquery's columns are kirak_check's (the innermost table).
    test, params, _ = AccessPolicyEngine.refusal_test(
        condition, current_user, values, dialect, param_index + len(where_params), "kirak_check.")
    return (f"NOT EXISTS (SELECT 1 FROM {qi(table_name)} AS kirak_check WHERE ({where_clause}) AND {test})",
            where_params + params)


def needs_transaction(model_config: dict, operation: str, current_user: dict, values: Dict[str, Any]) -> bool:
    """Whether check_changed_rows will read rows, which must not change before the write."""
    condition: Optional[str] = AccessPolicyEngine.write_check_condition(model_config, operation, current_user)
    return condition is not None and bool(set(values) & set(AccessPolicyEngine.condition_columns(condition)))
