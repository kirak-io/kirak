# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
SQL query building utilities for Kirak Framework.

This module provides functions for building SQL conditions and clauses
in a database-agnostic way using the dialect system.
"""

import logging
import uuid
from decimal import Decimal, InvalidOperation
from typing import Tuple, List, Optional, Any

from ..exceptions import ValidationError
from .validators import ModelValidator
from .serializer import encode_json_value
from .ids import is_uuid_id

logger = logging.getLogger(__name__)

# Field types stored as DATE / TIMESTAMP. asyncpg refuses a string for them, and every
# HTTP client sends dates as strings, so a filter value is parsed before it reaches SQL.
_DATE_FIELD_TYPES = ("timestamp", "datetime", "date")
# TIMESTAMP columns Kirak adds to every table; models do not declare them.
_IMPLICIT_DATETIME_FIELDS = ("created_at", "updated_at", "deleted_at")
_NULL_CHECKS = ("IS NULL", "IS NOT NULL")
# Operators whose value is a pattern or a flag, not a value of the field's type.
_PATTERN_OPERATORS = ("LIKE", "ILIKE", *_NULL_CHECKS)
# Operators that take several values: a list, "1,3" or "[1,3]" from a query string.
_LIST_OPERATORS = ("IN", "NOT IN", "BETWEEN")
# Field types whose filter values are compared as text.
_TEXT_FIELD_TYPES = ("string", "text", "email", "file", "image")
_BOOLEAN_STRINGS = {"true": True, "1": True, "false": False, "0": False}
# Columns every table has, which a model's schema does not declare (see graphql._IMPLICIT_FIELDS).
_IMPLICIT_FILTER_FIELDS = ("id", "created_at", "updated_at")
# The most alternatives one "or" list may hold; each one adds a branch to the SQL.
OR_MAX_GROUPS = 10
# Keys that carry an "or" list. A model field with either name would collide with it, so
# model validation refuses them, and an "or" item may not contain them.
OR_RESERVED_NAMES = ("or", "or_groups")


# REST filter suffixes (field__op=value) -> SQL. /docs lists these, so they are defined once.
FILTER_OPERATORS = {
    '__gte': '>=', '__gt': '>', '__lte': '<=', '__lt': '<',
    '__ne': '!=', '__like': 'LIKE', '__ilike': 'ILIKE',
    '__in': 'IN', '__not_in': 'NOT IN', '__between': 'BETWEEN',
    '__is_null': 'IS NULL', '__is_not_null': 'IS NOT NULL'
}

def parse_field_operator(field_key: str) -> tuple:
    """
    Parse field name and operator from field key.

    Args:
        field_key: Field key with optional operator suffix (e.g., 'age__gte')

    Returns:
        Tuple of (field_name, operator)

    Examples:
        >>> parse_field_operator('name')
        ('name', '=')
        >>> parse_field_operator('age__gte')
        ('age', '>=')
        >>> parse_field_operator('email__like')
        ('email', 'LIKE')
    """
    operators = FILTER_OPERATORS

    for suffix, operator in operators.items():
        if field_key.endswith(suffix):
            field_name = field_key[:-len(suffix)]
            return field_name, operator

    return field_key, '='


def _field_type(model_config: dict, field_name: str) -> Optional[str]:
    spec = model_config.get("schema", {}).get(field_name)
    if isinstance(spec, dict):
        return spec.get("type", "string")
    if field_name in _IMPLICIT_DATETIME_FIELDS:
        return "datetime"
    if field_name == "id":
        # The implicit primary key (model_schemas.implicit_fields): PostgreSQL refuses "1" for it.
        return "uuid" if is_uuid_id(model_config) else "integer"
    return None


def _split_values(value: Any) -> List[Any]:
    """The values of an IN / NOT IN / BETWEEN filter: a list, or a query string "1,3" / "[1,3]"."""
    if isinstance(value, (list, tuple)):
        return list(value)
    if not isinstance(value, str):
        return [value]
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [item.strip().strip("\"'") for item in text.split(",") if item.strip()]


# Kirak integers are 64-bit; a wider value cannot be bound by the database driver.
INTEGER_MIN = -(2 ** 63)
INTEGER_MAX = 2 ** 63 - 1


def _filter_scalar(field_name: str, field_type: str, value: Any) -> Any:
    """One filter value as the column's type. Raises ValueError when it does not fit."""
    if field_type == "integer":
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError
        number = int(value.strip()) if isinstance(value, str) else int(value)
        if not INTEGER_MIN <= number <= INTEGER_MAX:
            raise ValueError
        return number
    if field_type == "float":
        if isinstance(value, bool):
            raise ValueError
        return float(value)
    if field_type == "decimal":
        if isinstance(value, bool):
            raise ValueError
        number = Decimal(str(value).strip())
        if not number.is_finite():
            raise ValueError
        return number
    if field_type == "boolean":
        if isinstance(value, bool):
            return value
        flag = _BOOLEAN_STRINGS.get(str(value).strip().lower())
        if flag is None:
            raise ValueError
        return flag
    if field_type in _DATE_FIELD_TYPES:
        return ModelValidator.validate_field_type(field_name, value, field_type)
    if field_type == "uuid":
        # PostgreSQL refuses a non-UUID for a UUID column; CHAR(36) columns hold the lower-case form.
        return str(uuid.UUID(str(value).strip()))
    if field_type in _TEXT_FIELD_TYPES and not isinstance(value, str):
        return str(value)
    if field_type == "json":
        # Compared with the JSON text the value is stored as.
        return encode_json_value(field_name, value)
    return value


def _filter_value_error(field_name: str, field_type: str, value: Any) -> ValidationError:
    expected = {
        "integer": "an integer", "float": "a number", "decimal": "a number",
        "boolean": "true, false, 1 or 0", "date": "an ISO-8601 date",
    }.get(field_type, "an ISO-8601 date-time" if field_type in _DATE_FIELD_TYPES else f"a {field_type}")
    return ValidationError(f"Invalid filter value for {field_name}: {value!r}. Expected {expected}")


def refuse_null_value(field_name: str, operator: str, value: Any) -> None:
    """Refuse None as a filter value, alone or in a list. SQL compares nothing equal to NULL,
    so the filter would match no row and hide a missing value in the caller's code."""
    if operator in _NULL_CHECKS:
        return
    has_null = value is None or (isinstance(value, (list, tuple)) and any(item is None for item in value))
    if not has_null:
        return
    suffix, flag = ("__is_not_null", "false") if operator in ("!=", "NOT IN") else ("__is_null", "true")
    raise ValidationError(
        f"Filter value for {field_name} cannot be null. To filter on empty values use "
        f"{field_name}{suffix} (GraphQL: is_null: {flag})"
    )


def coerce_filter_value(model_config: dict, field_name: str, operator: str, value: Any) -> Any:
    """A filter value converted to the field's declared type, so every database compares it
    the same way: query-string values arrive as text, which PostgreSQL refuses for a number
    or boolean column and MySQL silently casts ("abc" -> 0). IN / NOT IN / BETWEEN take a
    list, "1,3" or "[1,3]". A value that does not fit the type, or None, raises ValidationError
    (400). Patterns (LIKE) and null checks, and fields the model does not declare, are unchanged."""
    refuse_null_value(field_name, operator, value)
    field_type = _field_type(model_config, field_name)
    if field_type is None or operator in _PATTERN_OPERATORS:
        return value
    if operator in _LIST_OPERATORS:
        items = _split_values(value)
    else:
        items = None
    try:
        if items is not None:
            return [_filter_scalar(field_name, field_type, item) for item in items]
        return _filter_scalar(field_name, field_type, value)
    except (ValueError, TypeError, InvalidOperation):
        raise _filter_value_error(field_name, field_type, value) from None


def like_pattern(value: Any) -> str:
    """The LIKE pattern for a filter value: a value with no leading or trailing % is a
    contains match; otherwise it is used as given."""
    if not str(value).startswith('%') and not str(value).endswith('%'):
        return f"%{value}%"
    return str(value)


def build_condition(
    field_name: str,
    operator: str,
    value: Any,
    dialect=None,
    param_index: int = 0
) -> Tuple[str, List[Any], int]:
    """
    Build SQL condition and return parameters.

    Args:
        field_name: Name of the database field
        operator: SQL operator (=, >, <, LIKE, IN, etc.)
        value: Value to compare against
        dialect: Database dialect for placeholder generation (optional, defaults to MySQL-style %s)
        param_index: Starting parameter index for numbered placeholders (PostgreSQL)

    Returns:
        Tuple of (condition_string, parameter_list, next_param_index)

    Examples:
        >>> build_condition('age', '>=', 18, dialect)
        ('"age" >= $1', [18], 1)  # PostgreSQL
        >>> build_condition('age', '>=', 18)
        ('"age" >= %s', [18], 1)  # MySQL (default)
    """
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    qf = qi(field_name)

    def get_placeholder(index: int) -> str:
        if dialect:
            return dialect.placeholder(index)
        return "%s"

    if operator == '=':
        ph = get_placeholder(param_index)
        return f"{qf} = {ph}", [value], param_index + 1

    elif operator in ['>', '<', '>=', '<=', '!=']:
        ph = get_placeholder(param_index)
        return f"{qf} {operator} {ph}", [value], param_index + 1

    elif operator == 'LIKE':
        # Case-sensitive LIKE
        value = like_pattern(value)
        ph = get_placeholder(param_index)
        if dialect:
            condition = dialect.like_condition(qf, ph)
        else:
            condition = f"{qf} LIKE {ph}"
        return condition, [value], param_index + 1

    elif operator == 'ILIKE':
        # Case-insensitive LIKE
        value = like_pattern(value)
        ph = get_placeholder(param_index)
        if dialect:
            condition = dialect.ilike_condition(qf, ph)
        else:
            condition = f"LOWER({qf}) LIKE LOWER({ph})"
        return condition, [value], param_index + 1

    elif operator == 'IN':
        if isinstance(value, str):
            value = [v.strip() for v in value.split(',') if v.strip()]

        if isinstance(value, (list, tuple)) and len(value) > 0:
            placeholders = ','.join([get_placeholder(param_index + i) for i in range(len(value))])
            return f"{qf} IN ({placeholders})", list(value), param_index + len(value)
        else:
            ph = get_placeholder(param_index)
            return f"{qf} = {ph}", [value], param_index + 1

    elif operator == 'NOT IN':
        if isinstance(value, str):
            value = [v.strip() for v in value.split(',') if v.strip()]

        if isinstance(value, (list, tuple)) and len(value) > 0:
            placeholders = ','.join([get_placeholder(param_index + i) for i in range(len(value))])
            return f"{qf} NOT IN ({placeholders})", list(value), param_index + len(value)
        else:
            ph = get_placeholder(param_index)
            return f"{qf} != {ph}", [value], param_index + 1
    elif operator == 'BETWEEN':
        if isinstance(value, (list, tuple)) and len(value) == 2:
            ph1 = get_placeholder(param_index)
            ph2 = get_placeholder(param_index + 1)
            return f"{qf} BETWEEN {ph1} AND {ph2}", list(value), param_index + 2
        else:
            raise ValueError(f"BETWEEN operator requires list with 2 values, got {value}")

    elif operator == 'IS NULL':
        return f"{qf} IS NULL", [], param_index

    elif operator == 'IS NOT NULL':
        return f"{qf} IS NOT NULL", [], param_index

    else:
        # Default to equality
        ph = get_placeholder(param_index)
        return f"{qf} = {ph}", [value], param_index + 1


def build_conditions(
    filters: dict,
    dialect=None,
    param_index: int = 0,
    allowed_fields: Optional[List[str]] = None
) -> Tuple[List[str], List[Any], int]:
    """
    Build multiple SQL conditions from a filter dictionary.

    Args:
        filters: Dictionary of field__operator: value pairs
        dialect: Database dialect for placeholder generation
        param_index: Starting parameter index
        allowed_fields: Optional list of allowed field names (for security)

    Returns:
        Tuple of (condition_list, parameter_list, next_param_index)

    Example:
        >>> build_conditions({'age__gte': 18, 'status': 'active'}, dialect)
        (['age >= $1', 'status = $2'], [18, 'active'], 2)
    """
    conditions = []
    params = []
    current_index = param_index

    for key, value in filters.items():
        field_name, operator = parse_field_operator(key)

        # Skip fields not in allowed list (if provided)
        if allowed_fields is not None and field_name not in allowed_fields:
            continue

        condition, param_values, current_index = build_condition(
            field_name, operator, value, dialect, current_index
        )
        conditions.append(condition)
        params.extend(param_values)

    return conditions, params, current_index


def build_or_clause(
    groups: Any,
    model_config: dict,
    dialect=None,
    param_index: int = 0,
    allowed_fields: Optional[List[str]] = None,
) -> Tuple[str, List[Any], int]:
    """
    Build the WHERE fragment for an "or" list: each item is an AND of its keys, the items are ORed.

    Refuses rather than skips: dropping one alternative would change which rows match, so
    an unknown, unreadable or nested field is a ValidationError.

    Returns:
        Tuple of (condition_string, parameter_list, next_param_index)
    """
    if not isinstance(groups, list) or not groups:
        raise ValidationError("'or' takes a non-empty list of filter objects")
    if len(groups) > OR_MAX_GROUPS:
        raise ValidationError(f"'or' takes at most {OR_MAX_GROUPS} filter objects")

    alternatives: List[str] = []
    params: List[Any] = []
    for group in groups:
        if not isinstance(group, dict) or not group:
            raise ValidationError("Each 'or' item must be a non-empty filter object")
        conditions: List[str] = []
        for key, value in group.items():
            field_name, operator = parse_field_operator(key)
            if field_name in OR_RESERVED_NAMES:
                raise ValidationError(f"'{field_name}' cannot be nested inside 'or'")
            if allowed_fields is None or field_name not in allowed_fields:
                raise ValidationError(f"Field not readable in 'or': {field_name}")
            condition, values, param_index = build_condition(
                field_name, operator, coerce_filter_value(model_config, field_name, operator, value),
                dialect, param_index,
            )
            conditions.append(condition)
            params.extend(values)
        alternatives.append(f"({' AND '.join(conditions)})")
    return f"({' OR '.join(alternatives)})", params, param_index


def refuse_unknown_filters(model_config: dict, filters: Any) -> None:
    """Refuse a write's filter on a key that is not a field of the model. Dropping an unknown
    condition would let the write match more rows than the caller asked for."""
    if not isinstance(filters, dict):
        return
    known = set(model_config.get("schema", {})) | set(_IMPLICIT_FILTER_FIELDS)
    if model_config.get("soft_delete"):
        known.add("deleted_at")
    unknown = sorted({parse_field_operator(key)[0] for key in filters} - known)
    if unknown:
        raise ValidationError(f"Unknown filter field(s): {', '.join(unknown)}")


def or_group_field_names(groups: Any) -> List[str]:
    """The field names used across an "or" list, for the readability check. Malformed input
    yields nothing here; build_or_clause refuses it with the proper message."""
    if not isinstance(groups, list):
        return []
    return [parse_field_operator(key)[0] for group in groups if isinstance(group, dict) for key in group]


def order_by_field_names(order_by) -> List[str]:
    """The field names in an order_by value: "name,-created_at", "name DESC" or a list."""
    if not order_by:
        return []
    specs = order_by.split(',') if isinstance(order_by, str) else order_by if isinstance(order_by, list) else [order_by]
    names = []
    for spec in specs:
        words = str(spec).strip().lstrip('-').split()
        if words:
            names.append(words[0])
    return names


def require_sortable(model_config: dict, field_names: List[str]) -> None:
    """Refuse (400) a requested sort on a field the model marks "sortable": false."""
    schema = model_config.get("schema", {})
    unsortable = [name for name in field_names
                  if isinstance(schema.get(name), dict) and schema[name].get("sortable") is False]
    if unsortable:
        raise ValidationError(f"Field(s) not sortable: {', '.join(unsortable)}")


def build_order_by_clause(order_by, order_direction, allowed_fields, model_config, dialect=None):
    """
    Build ORDER BY clause with validation.

    Args:
        order_by: Field name(s) to order by (string or list)
        order_direction: Default direction ('ASC' or 'DESC')
        allowed_fields: List of fields the user can access
        model_config: Model configuration dictionary

    Returns:
        ORDER BY clause string or None if no valid ordering
    """
    if not order_by:
        # Check for default ordering in model
        default_order = model_config.get("default_order")
        if default_order and isinstance(default_order, str):
            order_by = default_order
        else:
            return None  # No ordering specified

    # Validate order direction
    order_direction = order_direction.upper()
    if order_direction not in ["ASC", "DESC"]:
        order_direction = "ASC"

    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    order_clauses = []

    # Handle multiple fields: "name,created_at" or ["name", "created_at"]
    if isinstance(order_by, str):
        order_fields = [field.strip() for field in order_by.split(',')]
    elif isinstance(order_by, list):
        order_fields = order_by
    else:
        order_fields = [str(order_by)]

    for field_spec in order_fields:
        field_name = field_spec
        field_direction = order_direction

        # Handle field-specific direction: "-created_at" or "name DESC"
        if field_spec.startswith('-'):
            field_name = field_spec[1:]
            field_direction = "DESC"
        elif ' ' in field_spec:
            parts = field_spec.split()
            field_name = parts[0]
            if len(parts) > 1 and parts[1].upper() in ["ASC", "DESC"]:
                field_direction = parts[1].upper()

        # Validate field is readable and sortable
        if field_name in allowed_fields:
            field_config = model_config.get("schema", {}).get(field_name, {})
            if field_config.get("sortable", True):  # Default to sortable unless explicitly False
                order_clauses.append(f"{qi(field_name)} {field_direction}")
            else:
                # Log warning but don't fail
                logger.warning("Field %s is not sortable", field_name)
        else:
            raise ValidationError(f"Unknown or unreadable order_by field: {field_name}")

    if order_clauses:
        return f"ORDER BY {', '.join(order_clauses)}"

    return None


def build_insert_query(
    table: str,
    columns: List[str],
    dialect=None,
    returning: Optional[str] = None,
    row_count: int = 1
) -> str:
    """
    Build an INSERT query.

    Args:
        table: Table name
        columns: List of column names
        dialect: Database dialect
        returning: Column to return (for databases that support RETURNING)
        row_count: Number of rows to insert (default 1); when > 1 builds a
                   multi-row VALUES clause with correctly offset placeholders

    Returns:
        INSERT query string
    """
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    qt = qi(table)

    if row_count > 1:
        # Multi-row insert: bypass dialect.insert_returning() which always
        # starts at $1 and instead build each row's placeholders manually
        # using offset indices so they don't collide across rows.
        num_cols = len(columns)
        columns_str = ", ".join(qi(c) for c in columns)
        row_placeholders = []
        for i in range(row_count):
            if dialect:
                phs = ", ".join(dialect.placeholder(i * num_cols + j) for j in range(num_cols))
            else:
                phs = ", ".join(["%s"] * num_cols)
            row_placeholders.append(f"({phs})")
        values_clause = ", ".join(row_placeholders)
        sql = f"INSERT INTO {qt} ({columns_str}) VALUES {values_clause}"
        if returning and dialect and dialect.supports_returning:
            sql += f" RETURNING {returning}"
        return sql

    if dialect:
        if returning and dialect.supports_returning:
            return dialect.insert_returning(table, columns, returning)
        else:
            placeholders = dialect.placeholders_str(len(columns))
            columns_str = ", ".join(qi(c) for c in columns)
            return f"INSERT INTO {qt} ({columns_str}) VALUES ({placeholders})"
    else:
        # MySQL-style fallback
        placeholders = ", ".join(["%s"] * len(columns))
        columns_str = ", ".join(qi(c) for c in columns)
        return f"INSERT INTO {qt} ({columns_str}) VALUES ({placeholders})"


def build_update_query(
    table: str,
    columns: List[str],
    dialect=None,
    param_index: int = 0
) -> Tuple[str, int]:
    """
    Build the SET clause for an UPDATE query.

    Args:
        table: Table name
        columns: List of column names to update
        dialect: Database dialect
        param_index: Starting parameter index

    Returns:
        Tuple of (SET clause string, next_param_index)

    Note: This only builds the SET clause. WHERE clause should be built separately.
    """
    qi = dialect.quote_identifier if dialect else lambda n: '"' + n.replace('"', '""') + '"'
    set_parts = []

    for i, col in enumerate(columns):
        if dialect:
            ph = dialect.placeholder(param_index + i)
        else:
            ph = "%s"
        set_parts.append(f"{qi(col)} = {ph}")

    set_clause = ", ".join(set_parts)
    return set_clause, param_index + len(columns)
