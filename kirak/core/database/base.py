# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Abstract base classes for database abstraction layer.

Defines the interfaces that all database drivers and dialects must implement.
"""

from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, AsyncIterator, Tuple


class Dialect(ABC):
    """
    Abstract base class for SQL dialect differences.

    Each database has different SQL syntax for placeholders, RETURNING clauses,
    case-insensitive matching, etc. Dialect classes encapsulate these differences.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the dialect name (e.g., 'mysql', 'postgres')."""
        pass

    @property
    @abstractmethod
    def default_port(self) -> int:
        """Return the default port for this database."""
        pass

    @abstractmethod
    def placeholder(self, index: int) -> str:
        """
        Return the placeholder for a parameter at the given index.

        Args:
            index: 0-based parameter index

        Returns:
            Placeholder string (e.g., '%s' for MySQL, '$1' for PostgreSQL)
        """
        pass

    def placeholders(self, count: int) -> List[str]:
        """
        Return a list of placeholders for the given count.

        Args:
            count: Number of placeholders needed

        Returns:
            List of placeholder strings
        """
        return [self.placeholder(i) for i in range(count)]

    def quote_identifier(self, name: str) -> str:
        """
        Quote a table or column identifier so reserved words (e.g. 'key') are
        legal. Defaults to the SQL-standard double quote; MySQL overrides with
        backticks.
        """
        return '"' + name.replace('"', '""') + '"'

    def placeholders_str(self, count: int) -> str:
        """
        Return comma-separated placeholders string.

        Args:
            count: Number of placeholders needed

        Returns:
            Comma-separated placeholder string (e.g., '%s, %s, %s' or '$1, $2, $3')
        """
        return ", ".join(self.placeholders(count))

    @property
    @abstractmethod
    def supports_returning(self) -> bool:
        """Return True if this database supports RETURNING clause."""
        pass

    @abstractmethod
    def insert_returning(self, table: str, columns: List[str], returning: str = "id") -> str:
        """
        Build an INSERT query with RETURNING clause (if supported).

        Args:
            table: Table name
            columns: List of column names
            returning: Column to return (default: 'id')

        Returns:
            SQL INSERT query string
        """
        pass

    @abstractmethod
    def ilike_condition(self, column: str, placeholder: str) -> str:
        """
        Build a case-insensitive LIKE condition.

        Args:
            column: Column name
            placeholder: The placeholder to use for the value

        Returns:
            SQL condition string (e.g., 'column ILIKE $1' or 'LOWER(column) LIKE LOWER(%s)')
        """
        pass

    @abstractmethod
    def like_condition(self, column: str, placeholder: str) -> str:
        """
        Build a case-sensitive LIKE condition.

        Args:
            column: Column name
            placeholder: The placeholder to use for the value

        Returns:
            SQL condition string
        """
        pass

    @abstractmethod
    def upsert_query(
        self,
        table: str,
        columns: List[str],
        conflict_columns: List[str],
        update_columns: List[str],
    ) -> str:
        """
        Build an UPSERT (INSERT ... ON CONFLICT/DUPLICATE KEY) query.

        Args:
            table: Table name
            columns: All columns for INSERT
            conflict_columns: Columns that define the conflict (unique key)
            update_columns: Columns to update on conflict

        Returns:
            SQL UPSERT query string
        """
        pass

    @abstractmethod
    def json_merge(self, column: str, placeholder: str) -> str:
        """
        Build a JSON merge expression for updating JSON columns.

        Args:
            column: The JSON column name
            placeholder: The placeholder for the new JSON value

        Returns:
            SQL expression that merges the new value into the existing column
            (e.g., 'JSON_MERGE_PATCH(col, %s)' for MySQL, 'col || $1::jsonb' for PostgreSQL)
        """
        pass

    @abstractmethod
    def json_extract_text(self, column: str, path: str) -> str:
        """
        Build a JSON text extraction expression.

        Args:
            column: The JSON column name
            path: The JSON path to extract (e.g., '$.payment_id' or 'payment_id')

        Returns:
            SQL expression that extracts text from the JSON column
            (e.g., "JSON_EXTRACT(col, '$.key')" for MySQL, "col->>'key'" for PostgreSQL)
        """
        pass

    @abstractmethod
    def epoch_now(self) -> str:
        """Return SQL expression for current Unix epoch seconds (UTC, timezone-agnostic).

        Used by the scheduler's hot-path dequeue query to compare run_at BIGINT
        against the current time without timezone conversion issues.

        Returns:
            SQL expression string (e.g., 'UNIX_TIMESTAMP()' or 'EXTRACT(EPOCH FROM NOW())::BIGINT')
        """
        pass

    @property
    def supports_ilike(self) -> bool:
        """Return True if this database supports native ILIKE operator."""
        return False

    @property
    def supports_jsonb(self) -> bool:
        """Return True if this database supports JSONB type."""
        return False

    @property
    def supports_arrays(self) -> bool:
        """Return True if this database supports native array types."""
        return False

    @property
    def supports_transactions(self) -> bool:
        """Return False if the database refuses transactions: code that needs
        several writes to apply together then takes a path without one."""
        return True

    @property
    def max_params(self) -> Optional[int]:
        """The most bound parameters one statement may have; None when there is no limit
        Kirak can reach. Bulk operations split their batches to stay under it."""
        return None

    @property
    def max_or_terms(self) -> Optional[int]:
        """The most terms one WHERE may join with OR; None when there is no limit Kirak can reach."""
        return None

    def min_max_operand(self, column: str, field_type: Optional[str]) -> str:
        """The expression MIN / MAX of a field of field_type is taken over: the column itself
        where the database orders that type."""
        return column

    def typed_alias(self, alias: str, field_type: Optional[str]) -> str:
        """The quoted alias of a computed column (e.g. MAX(created_at)) whose values are those of
        a field of field_type, so the driver can decode them as it decodes the field's column."""
        return self.quote_identifier(alias)

    def last_insert_id(self) -> str:
        """SQL for the id the connection's last INSERT generated, so a later statement of the
        same batch() can refer to that row. Needed only on a database without transactions."""
        raise NotImplementedError(f"The {self.name} dialect has no last-insert id expression")

    def lock_rows(self, skip_locked: bool = False) -> str:
        """The clause that ends a SELECT to lock the rows it reads until the transaction ends."""
        return "FOR UPDATE SKIP LOCKED" if skip_locked else "FOR UPDATE"


class UnifiedCursor(ABC):
    """
    Abstract base class for a unified cursor interface.

    Wraps database-specific cursor objects to provide a consistent API
    regardless of the underlying driver.
    """

    @abstractmethod
    async def execute(self, query: str, params: Tuple = None) -> None:
        """
        Execute a query with optional parameters.

        Args:
            query: SQL query string
            params: Query parameters as a tuple
        """
        pass

    @abstractmethod
    async def fetchone(self) -> Optional[Dict[str, Any]]:
        """
        Fetch a single row as a dictionary.

        Returns:
            Dictionary mapping column names to values, or None if no more rows
        """
        pass

    @abstractmethod
    async def fetchall(self) -> List[Dict[str, Any]]:
        """
        Fetch all remaining rows as dictionaries.

        Returns:
            List of dictionaries mapping column names to values
        """
        pass

    @abstractmethod
    async def fetchmany(self, size: int) -> List[Dict[str, Any]]:
        """
        Fetch up to `size` rows as dictionaries.

        Args:
            size: Maximum number of rows to fetch

        Returns:
            List of dictionaries mapping column names to values
        """
        pass

    @property
    @abstractmethod
    def lastrowid(self) -> Optional[int]:
        """
        Return the ID of the last inserted row.

        Note: For PostgreSQL, this returns None. Use INSERT...RETURNING instead.
        """
        pass

    @property
    @abstractmethod
    def rowcount(self) -> int:
        """Return the number of rows affected by the last operation."""
        pass


class UnifiedConnection(ABC):
    """
    Abstract base class for a unified connection interface.

    Wraps database-specific connection objects to provide a consistent API.
    """

    @abstractmethod
    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[UnifiedCursor]:
        """
        Create a cursor context manager.

        Yields:
            UnifiedCursor instance
        """
        pass

    @abstractmethod
    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """
        Create a transaction context manager.

        The transaction is committed if the block completes successfully,
        or rolled back if an exception is raised.

        Yields:
            None (the connection itself is used within the context)
        """
        pass

    @abstractmethod
    async def execute(self, query: str, params: Tuple = None) -> Any:
        """
        Execute a query directly on the connection.

        Args:
            query: SQL query string
            params: Query parameters as a tuple

        Returns:
            Query result (implementation-specific)
        """
        pass


class DatabaseDriver(ABC):
    """
    Abstract base class for database drivers.

    Handles connection pooling and provides access to the dialect.
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize the driver with configuration.

        Args:
            config: Database configuration dictionary containing:
                - host: Database host
                - port: Database port (optional, uses dialect default)
                - user: Database user
                - password: Database password
                - database: Database name
                - pool_min: Minimum pool size (optional)
                - pool_max: Maximum pool size (optional)
                - pool_recycle: Connection recycle time in seconds (optional)
        """
        self._config = config
        self._pool = None

    @property
    @abstractmethod
    def dialect(self) -> Dialect:
        """Return the dialect for this database."""
        pass

    @abstractmethod
    async def connect(self) -> None:
        """
        Establish connection pool to the database.

        Raises:
            ConnectionError: If connection fails
        """
        pass

    @abstractmethod
    async def disconnect(self) -> None:
        """Close all connections in the pool."""
        pass

    @abstractmethod
    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[UnifiedConnection]:
        """
        Acquire a connection from the pool.

        Yields:
            UnifiedConnection instance
        """
        pass

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[UnifiedConnection]:
        """
        Acquire a connection and start a transaction.

        Yields:
            UnifiedConnection instance with active transaction
        """
        async with self.acquire() as conn:
            async with conn.transaction():
                yield conn

    @property
    def is_connected(self) -> bool:
        """Return True if the connection pool is established."""
        return self._pool is not None

    def get_config(self, key: str, default: Any = None) -> Any:
        """Get a configuration value."""
        return self._config.get(key, default)
