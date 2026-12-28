# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
SQLite SQL dialect implementation.
"""

import re
from typing import List, Optional

from ..base import Dialect

_SAFE_JSON_PATH_RE = re.compile(r'^[\w.$]+$')

# Field type -> the declared column type the SQLite driver decodes (see kirak/cli/ddl.py).
_DECLARED_TYPES = {
    "timestamp": "TIMESTAMP",
    "datetime": "TIMESTAMP",
    "date": "DATE",
    "boolean": "BOOLEAN",
    "decimal": "DECIMAL",
}

# LIKE wildcards -> GLOB wildcards, after GLOB's own wildcards are escaped as literals.
_LIKE_TO_GLOB = (("[", "[[]"), ("*", "[*]"), ("?", "[?]"), ("%", "*"), ("_", "?"))


class SQLiteDialect(Dialect):
    """
    SQLite-specific SQL dialect (SQLite 3.35+ for RETURNING).

    Characteristics:
    - Uses ?1, ?2, ?3 for parameter placeholders (numbered, as PostgreSQL's $1)
    - Supports RETURNING clause for INSERT/UPDATE/DELETE
    - No ILIKE; LIKE ignores case (ASCII only), GLOB is case-sensitive
    - Uses ON CONFLICT for upserts
    - JSON is TEXT, handled by the built-in JSON functions
    - One writer at a time: the driver's transactions take the write lock when they begin
    """

    @property
    def name(self) -> str:
        return "sqlite"

    @property
    def default_port(self) -> int:
        # A file database has no port; the base class requires a value.
        return 0

    def placeholder(self, index: int) -> str:
        """SQLite numbered parameters: ?1, ?2, ... (1-indexed)."""
        return f"?{index + 1}"

    @property
    def supports_returning(self) -> bool:
        return True

    def insert_returning(self, table: str, columns: List[str], returning: str = "id") -> str:
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)
        return (
            f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) "
            f"VALUES ({placeholders}) RETURNING {returning}"
        )

    def last_insert_id(self) -> str:
        return "last_insert_rowid()"

    def ilike_condition(self, column: str, placeholder: str) -> str:
        # The driver replaces LOWER with a Unicode-aware one; SQLite's own folds ASCII only.
        return f"LOWER({column}) LIKE LOWER({placeholder})"

    def like_condition(self, column: str, placeholder: str) -> str:
        # SQLite's LIKE ignores case, so the LIKE pattern becomes a case-sensitive GLOB
        # pattern in SQL, as PostgreSQL's LIKE matches.
        glob = placeholder
        for old, new in _LIKE_TO_GLOB:
            glob = f"replace({glob}, '{old}', '{new}')"
        return f"{column} GLOB {glob}"

    def upsert_query(
        self,
        table: str,
        columns: List[str],
        conflict_columns: List[str],
        update_columns: List[str],
    ) -> str:
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)
        conflict_str = ", ".join(self.quote_identifier(c) for c in conflict_columns)
        update_str = ", ".join(
            f"{self.quote_identifier(col)} = excluded.{self.quote_identifier(col)}"
            for col in update_columns
        )
        return (
            f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_str}) DO UPDATE SET {update_str}"
        )

    def json_merge(self, column: str, placeholder: str) -> str:
        """RFC 7396 merge patch, as MySQL's JSON_MERGE_PATCH."""
        return f"json_patch(COALESCE({column}, '{{}}'), {placeholder})"

    def json_extract_text(self, column: str, path: str) -> str:
        if not path.startswith('$.'):
            path = f"$.{path}"
        if not _SAFE_JSON_PATH_RE.match(path):
            raise ValueError(f"Unsafe JSON path: {path!r}")
        return f"json_extract({column}, '{path}')"

    def epoch_now(self) -> str:
        return "CAST(strftime('%s', 'now') AS INTEGER)"

    @property
    def max_params(self) -> int:
        """SQLITE_MAX_VARIABLE_NUMBER's default since SQLite 3.32."""
        return 32766

    @property
    def max_or_terms(self) -> int:
        """Half of SQLITE_MAX_EXPR_DEPTH's default (1000): each OR nests one level deeper, and
        the terms themselves add a few."""
        return 500

    def typed_alias(self, alias: str, field_type: Optional[str]) -> str:
        # A computed column has no declared type; the driver decodes "alias [TYPE]" by TYPE
        # (sqlite3 PARSE_COLNAMES) and names the column alias.
        declared = _DECLARED_TYPES.get(field_type)
        if declared is None:
            return self.quote_identifier(alias)
        return self.quote_identifier(f"{alias} [{declared}]")

    def lock_rows(self, skip_locked: bool = False) -> str:
        # No row locks: a transaction holds the database write lock from BEGIN IMMEDIATE,
        # so the rows it reads cannot change before it ends.
        return ""
