# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Dialect-aware DDL generator -- converts model configs to SQL CREATE TABLE statements.
Produces separate MySQL, PostgreSQL and SQLite DDL from a single model definition.

SQLite keeps only a type affinity, but the SQLite driver decodes values by the declared
type name: TIMESTAMP, DATE, BOOLEAN and DECIMAL columns read back as datetime, date,
bool and Decimal.

Expects the canonical external model JSON format: 'schema' for field definitions
and 'table' for the table name.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from kirak.core.utils.ids import UUID_ID_TYPES, id_type_of

_IMPLICIT = {"id", "created_at", "updated_at", "deleted_at"}
# The table a rebuild builds beside the old one, until it is renamed over it.
_REBUILD_SUFFIX = "__kirak_new"

# Every migration file has one block per dialect, in this order.
DIALECTS = ("mysql", "postgresql", "sqlite")


def dialect_of(db_type: str) -> str:
    """The DDL dialect of a kirak.json database.type."""
    if db_type in ("postgres", "postgresql"):
        return "postgresql"
    return db_type


def quote_ident(name: str, dialect: str) -> str:
    """
    Quote a table or column identifier so reserved words (e.g. 'key', 'order')
    are legal. MySQL uses backticks, PostgreSQL and SQLite use double quotes.
    """
    if dialect == "mysql":
        return "`" + name.replace("`", "``") + "`"
    return '"' + name.replace('"', '""') + '"'

_TYPE_MYSQL: Dict[str, str] = {
    "string":      "VARCHAR(255)",
    "text":        "TEXT",
    "integer":     "INT",
    "float":       "FLOAT",
    "decimal":     "DECIMAL(18,6)",
    "boolean":     "TINYINT(1)",
    "timestamp":   "TIMESTAMP",
    "datetime":    "DATETIME",
    "date":        "DATE",
    "json":        "TEXT",
    "email":       "VARCHAR(255)",
    "file":        "VARCHAR(500)",
    "image":       "VARCHAR(500)",
    "uuid":        "CHAR(36)",
    "multiselect": "TEXT",
}

_TYPE_POSTGRESQL: Dict[str, str] = {
    "string":      "VARCHAR(255)",
    "text":        "TEXT",
    "integer":     "INTEGER",
    "float":       "FLOAT",
    "decimal":     "NUMERIC",
    "boolean":     "BOOLEAN",
    "timestamp":   "TIMESTAMP",
    "datetime":    "TIMESTAMP",
    "date":        "DATE",
    "json":        "JSONB",
    "email":       "VARCHAR(255)",
    "file":        "VARCHAR(500)",
    "image":       "VARCHAR(500)",
    "uuid":        "UUID",  # as the id of a UUID-keyed model, so the two join
    "multiselect": "TEXT",
}

_TYPE_SQLITE: Dict[str, str] = {
    "string":      "VARCHAR(255)",
    "text":        "TEXT",
    "integer":     "INTEGER",
    "float":       "REAL",
    "decimal":     "DECIMAL",
    "boolean":     "BOOLEAN",
    "timestamp":   "TIMESTAMP",
    "datetime":    "TIMESTAMP",
    "date":        "DATE",
    "json":        "TEXT",
    "email":       "VARCHAR(255)",
    "file":        "VARCHAR(500)",
    "image":       "VARCHAR(500)",
    "uuid":        "CHAR(36)",
    "multiselect": "TEXT",
}

_TYPES = {"mysql": _TYPE_MYSQL, "postgresql": _TYPE_POSTGRESQL, "sqlite": _TYPE_SQLITE}


def resolve_sql_type(field_cfg: Dict[str, Any], dialect: str) -> str:
    ftype = field_cfg.get("type", "string")
    base = _TYPES.get(dialect, _TYPE_POSTGRESQL).get(ftype, "TEXT")
    if ftype == "string":
        max_len = field_cfg.get("max_length")
        if max_len:
            return f"VARCHAR({max_len})"
    elif ftype == "decimal":
        precision = field_cfg.get("precision")
        scale = field_cfg.get("scale")
        if precision is not None and scale is not None:
            return f"DECIMAL({precision},{scale})"
        if precision is not None:
            return f"DECIMAL({precision},2)"
    return base


def _default_clause(field_cfg: Dict[str, Any], dialect: str) -> str:
    default = field_cfg.get("default")
    if default is None:
        return ""
    ftype = field_cfg.get("type", "string")
    if ftype == "boolean":
        if dialect in ("mysql", "sqlite"):
            return " DEFAULT 1" if default else " DEFAULT 0"
        return " DEFAULT TRUE" if default else " DEFAULT FALSE"
    if ftype == "json" or isinstance(default, (dict, list)):
        # A json column holds JSON text: a scalar default too (Postgres JSONB refuses 0 or 'none').
        default = json.dumps(default)
    literal = f"'{default.replace(chr(39), chr(39)*2)}'" if isinstance(default, str) else str(default)
    # MySQL refuses a literal default on a TEXT column; it accepts an expression default (8.0.13+).
    if dialect == "mysql" and resolve_sql_type(field_cfg, dialect) == "TEXT":
        return f" DEFAULT ({literal})"
    return f" DEFAULT {literal}"


def _id_col(id_type: str, dialect: str) -> str:
    id_q = quote_ident("id", dialect)
    if id_type in UUID_ID_TYPES:
        return f"    {id_q} {resolve_sql_type({'type': 'uuid'}, dialect)} NOT NULL PRIMARY KEY"
    if dialect == "mysql":
        return f"    {id_q} INT NOT NULL AUTO_INCREMENT PRIMARY KEY"
    if dialect == "sqlite":
        # AUTOINCREMENT: ids of deleted rows are never reused, as on MySQL and PostgreSQL.
        return f"    {id_q} INTEGER PRIMARY KEY AUTOINCREMENT"
    return f"    {id_q} BIGSERIAL PRIMARY KEY"


def generate_create_table(model_name: str, model_config: Dict[str, Any], dialect: str) -> str:
    """Return a CREATE TABLE IF NOT EXISTS statement for one model."""
    table = model_config.get("table") or model_name
    schema: Dict[str, Any] = model_config.get("schema") or {}
    soft_delete = model_config.get("soft_delete", False)
    timestamps = model_config.get("timestamps", True)
    id_type = id_type_of(model_config)

    cols: List[str] = [_id_col(id_type, dialect)]
    uniques: List[str] = []

    for fname, fcfg in schema.items():
        if fname in _IMPLICIT:
            continue
        sql_type = resolve_sql_type(fcfg, dialect)
        null_part = " NOT NULL" if fcfg.get("required") else ""
        default_part = _default_clause(fcfg, dialect)
        cols.append(f"    {quote_ident(fname, dialect)} {sql_type}{null_part}{default_part}")
        if fcfg.get("unique"):
            uniques.append(fname)

    ts_created = quote_ident("created_at", dialect)
    ts_updated = quote_ident("updated_at", dialect)
    if timestamps:
        if dialect == "mysql":
            cols.append(f"    {ts_created} DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP")
            cols.append(
                f"    {ts_updated} DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP"
                " ON UPDATE CURRENT_TIMESTAMP"
            )
        elif dialect == "sqlite":
            # SQLite's CURRENT_TIMESTAMP is UTC.
            cols.append(f"    {ts_created} TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP")
            cols.append(f"    {ts_updated} TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP")
        else:
            cols.append(f"    {ts_created} TIMESTAMP NOT NULL DEFAULT NOW()")
            cols.append(f"    {ts_updated} TIMESTAMP NOT NULL DEFAULT NOW()")

    if soft_delete:
        deleted_col = quote_ident("deleted_at", dialect)
        deleted_type = "DATETIME" if dialect == "mysql" else "TIMESTAMP"
        cols.append(f"    {deleted_col} {deleted_type}")

    for u in uniques:
        cols.append(f"    UNIQUE ({quote_ident(u, dialect)})")

    table_q = quote_ident(table, dialect)
    col_block = ",\n".join(cols)
    if dialect == "mysql":
        ddl = (
            f"CREATE TABLE IF NOT EXISTS {table_q} (\n{col_block}\n)"
            " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;"
        )
    else:
        ddl = f"CREATE TABLE IF NOT EXISTS {table_q} (\n{col_block}\n);"

    for statement in _index_statements(table, model_config, dialect):
        ddl += f"\n{statement}"

    return ddl


def _index_statements(table: str, model_config: Dict[str, Any], dialect: str) -> List[str]:
    """CREATE INDEX for each of a model's indexes. The names come from the table name, so they
    are free again once the table is dropped (a rebuild recreates them under the same names)."""
    table_q = quote_ident(table, dialect)
    statements = []
    for entry in (model_config.get("indexes") or []):
        columns = entry.get("columns") or []
        if not columns:
            continue
        unique = bool(entry.get("unique"))
        index_q = quote_ident(f"{'uq' if unique else 'idx'}_{table}_{'_'.join(columns)}", dialect)
        columns_q = ", ".join(quote_ident(c, dialect) for c in columns)
        statements.append(f"CREATE {'UNIQUE ' if unique else ''}INDEX {index_q} ON {table_q} ({columns_q});")
    return statements


def _own_columns(model_config: Dict[str, Any]) -> List[str]:
    """A model's columns, in the order generate_create_table writes them."""
    columns = ["id"]
    columns.extend(name for name in (model_config.get("schema") or {}) if name not in _IMPLICIT)
    if model_config.get("timestamps", True):
        columns.extend(("created_at", "updated_at"))
    if model_config.get("soft_delete", False):
        columns.append("deleted_at")
    return columns


def generate_table_rebuild(model_name: str, model_config: Dict[str, Any], dialect: str) -> str:
    """The statements that rebuild a table so a dropped column takes effect: create the new table,
    copy the rows, drop the old table, rename the new one (https://www.sqlite.org/lang_altertable.html).

    Every column the model keeps is copied, so a dropped column is left behind; a new column must
    already exist in the old table. No model generates a foreign key, so that page's PRAGMA
    foreign_keys steps are not needed. The indexes come last: their names are taken from the
    table name, which DROP TABLE frees along with the old indexes.
    """
    table = model_config.get("table") or model_name
    staged = f"{table}{_REBUILD_SUFFIX}"
    table_q, staged_q = quote_ident(table, dialect), quote_ident(staged, dialect)
    copied = ", ".join(quote_ident(c, dialect) for c in _own_columns(model_config))
    return "\n".join([
        generate_create_table(model_name, {**model_config, "table": staged, "indexes": []}, dialect),
        f"INSERT INTO {staged_q} ({copied}) SELECT {copied} FROM {table_q};",
        f"DROP TABLE {table_q};",
        f"ALTER TABLE {staged_q} RENAME TO {table_q};",
        *_index_statements(table, model_config, dialect),
    ])


def generate_migration_sql(all_models: Dict[str, Any]) -> Dict[str, str]:
    """The CREATE TABLE block for all models, per dialect (DIALECTS)."""
    return {
        dialect: "\n\n".join(
            generate_create_table(model_name, model_config, dialect)
            for model_name, model_config in all_models.items()
        )
        for dialect in DIALECTS
    }
