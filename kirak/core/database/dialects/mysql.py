# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
MySQL SQL dialect implementation.
"""

import re
from typing import List
from ..base import Dialect

_SAFE_JSON_PATH_RE = re.compile(r'^[\w.$]+$')


class MySQLDialect(Dialect):
    """
    MySQL-specific SQL dialect.

    Characteristics:
    - Uses %s for parameter placeholders
    - No native RETURNING clause (uses lastrowid instead)
    - Case-insensitive LIKE requires LOWER() wrapping
    - Uses ON DUPLICATE KEY UPDATE for upserts
    """

    @property
    def name(self) -> str:
        return "mysql"

    @property
    def default_port(self) -> int:
        return 3306

    def placeholder(self, index: int) -> str:
        """MySQL uses %s for all placeholders (index is ignored)."""
        return "%s"

    def quote_identifier(self, name: str) -> str:
        """MySQL quotes identifiers with backticks."""
        return "`" + name.replace("`", "``") + "`"

    @property
    def supports_returning(self) -> bool:
        """MySQL does not support RETURNING clause (use lastrowid)."""
        return False

    def insert_returning(self, table: str, columns: List[str], returning: str = "id") -> str:
        """
        Build INSERT query. MySQL doesn't support RETURNING.

        Note: After executing, use cursor.lastrowid to get the inserted ID.
        """
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)
        return f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) VALUES ({placeholders})"

    def ilike_condition(self, column: str, placeholder: str) -> str:
        """
        Build case-insensitive LIKE condition for MySQL.

        MySQL's LIKE is case-insensitive by default for non-binary strings,
        but we use LOWER() for explicit case-insensitivity.
        """
        return f"LOWER({column}) LIKE LOWER({placeholder})"

    def like_condition(self, column: str, placeholder: str) -> str:
        """Build case-sensitive LIKE condition for MySQL."""
        return f"{column} LIKE {placeholder}"

    def upsert_query(
        self,
        table: str,
        columns: List[str],
        conflict_columns: List[str],
        update_columns: List[str],
    ) -> str:
        """
        Build MySQL UPSERT using ON DUPLICATE KEY UPDATE.

        Args:
            table: Table name
            columns: All columns for INSERT
            conflict_columns: Ignored for MySQL (uses primary/unique key automatically)
            update_columns: Columns to update on duplicate

        Returns:
            SQL UPSERT query string
        """
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)

        # Build UPDATE SET clause
        update_parts = [
            f"{self.quote_identifier(col)} = VALUES({self.quote_identifier(col)})"
            for col in update_columns
        ]
        update_str = ", ".join(update_parts)

        return (
            f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {update_str}"
        )

    def json_merge(self, column: str, placeholder: str) -> str:
        """
        Build JSON merge expression for MySQL using JSON_MERGE_PATCH.

        MySQL's JSON_MERGE_PATCH replaces values for duplicate keys.
        """
        return f"JSON_MERGE_PATCH({column}, {placeholder})"

    def json_extract_text(self, column: str, path: str) -> str:
        """
        Build JSON text extraction expression for MySQL.

        Uses JSON_EXTRACT with JSON_UNQUOTE to get text value.
        Path should be in MySQL JSON path format (e.g., '$.key').
        """
        if not path.startswith('$.'):
            path = f'$.{path}'
        if not _SAFE_JSON_PATH_RE.match(path):
            raise ValueError(f"Unsafe JSON path: {path!r}")
        return f"JSON_UNQUOTE(JSON_EXTRACT({column}, '{path}'))"

    def epoch_now(self) -> str:
        """MySQL: current Unix epoch seconds via UNIX_TIMESTAMP()."""
        return "UNIX_TIMESTAMP()"

    @property
    def supports_ilike(self) -> bool:
        """MySQL does not have native ILIKE operator."""
        return False

    @property
    def supports_jsonb(self) -> bool:
        """MySQL has JSON type but not JSONB."""
        return False

    @property
    def supports_arrays(self) -> bool:
        """MySQL does not support native array types."""
        return False
