# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
PostgreSQL SQL dialect implementation.
"""

import re
from typing import List, Optional
from ..base import Dialect

_SAFE_JSON_PATH_RE = re.compile(r'^[\w.$]+$')


class PostgresDialect(Dialect):
    """
    PostgreSQL-specific SQL dialect.

    Characteristics:
    - Uses $1, $2, $3 for parameter placeholders
    - Supports RETURNING clause for INSERT/UPDATE/DELETE
    - Native ILIKE operator for case-insensitive matching
    - Uses ON CONFLICT for upserts
    - Supports JSONB and native array types
    """

    @property
    def name(self) -> str:
        return "postgres"

    @property
    def default_port(self) -> int:
        return 5432

    def placeholder(self, index: int) -> str:
        """PostgreSQL uses $1, $2, $3, etc. (1-indexed)."""
        return f"${index + 1}"

    @property
    def supports_returning(self) -> bool:
        """PostgreSQL supports RETURNING clause."""
        return True

    def insert_returning(self, table: str, columns: List[str], returning: str = "id") -> str:
        """
        Build INSERT query with RETURNING clause.

        The returned ID will be in the query result, not cursor.lastrowid.
        """
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)
        return f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) VALUES ({placeholders}) RETURNING {returning}"

    def ilike_condition(self, column: str, placeholder: str) -> str:
        """Build case-insensitive LIKE condition using native ILIKE, on the column as text (see like_condition)."""
        return f"{column}::text ILIKE {placeholder}"

    def like_condition(self, column: str, placeholder: str) -> str:
        """Build case-sensitive LIKE condition for PostgreSQL. The column is compared as text, so a
        pattern also matches a UUID column, which has no LIKE of its own."""
        return f"{column}::text LIKE {placeholder}"

    def min_max_operand(self, column: str, field_type: Optional[str]) -> str:
        """PostgreSQL has no min / max of a UUID: compare it as text, the way MySQL and SQLite
        store it. A UUIDv7 in text sorts by creation time, so max of an id is the newest row's."""
        return f"{column}::text" if field_type == "uuid" else column

    def upsert_query(
        self,
        table: str,
        columns: List[str],
        conflict_columns: List[str],
        update_columns: List[str],
    ) -> str:
        """
        Build PostgreSQL UPSERT using ON CONFLICT.

        Args:
            table: Table name
            columns: All columns for INSERT
            conflict_columns: Columns that define the conflict (unique constraint)
            update_columns: Columns to update on conflict

        Returns:
            SQL UPSERT query string
        """
        placeholders = self.placeholders_str(len(columns))
        columns_str = ", ".join(self.quote_identifier(c) for c in columns)
        conflict_str = ", ".join(self.quote_identifier(c) for c in conflict_columns)

        # Build UPDATE SET clause using EXCLUDED pseudo-table
        update_parts = [
            f"{self.quote_identifier(col)} = EXCLUDED.{self.quote_identifier(col)}"
            for col in update_columns
        ]
        update_str = ", ".join(update_parts)

        return (
            f"INSERT INTO {self.quote_identifier(table)} ({columns_str}) VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_str}) DO UPDATE SET {update_str}"
        )

    def json_merge(self, column: str, placeholder: str) -> str:
        """
        Build JSON merge expression for PostgreSQL using || operator.

        PostgreSQL's || operator concatenates JSONB objects, with the right
        operand's values taking precedence for duplicate keys.
        """
        return f"{column} || {placeholder}::jsonb"

    def json_extract_text(self, column: str, path: str) -> str:
        """
        Build JSON text extraction expression for PostgreSQL.

        Uses ->> operator to get text value from JSONB.
        Path should be the key name (e.g., 'payment_id').
        """
        if path.startswith('$.'):
            path = path[2:]
        if not _SAFE_JSON_PATH_RE.match(path):
            raise ValueError(f"Unsafe JSON path: {path!r}")
        return f"{column}->>'{path}'"

    def epoch_now(self) -> str:
        """PostgreSQL: current Unix epoch seconds, truncated to BIGINT.

        FLOOR() is required because PostgreSQL's float-to-BIGINT cast rounds to
        nearest rather than truncates. Without it, EXTRACT returns e.g. T+1 at
        wall-clock time T+0.5, allowing jobs with run_at=T+1 to start 0.5 s early.
        """
        return "FLOOR(EXTRACT(EPOCH FROM NOW()))::BIGINT"

    @property
    def supports_ilike(self) -> bool:
        """PostgreSQL has native ILIKE operator."""
        return True

    @property
    def supports_jsonb(self) -> bool:
        """PostgreSQL supports JSONB type."""
        return True

    @property
    def supports_arrays(self) -> bool:
        """PostgreSQL supports native array types."""
        return True

    @property
    def max_params(self) -> int:
        """The wire protocol numbers bind parameters with a 16-bit integer."""
        return 32767
