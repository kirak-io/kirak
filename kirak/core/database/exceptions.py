# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Unified database exceptions for Kirak Framework.

These exceptions provide a consistent error interface regardless of the
underlying database driver (asyncmy, asyncpg, etc.).
"""


class DatabaseError(Exception):
    """Base exception for all database-related errors.

    The message is the whole text: every raiser already puts the driver's error in it, so str()
    does not repeat original_error, which stays available for code that inspects the cause.
    """

    def __init__(self, message: str, original_error: Exception = None):
        self.message = message
        self.original_error = original_error
        super().__init__(message)


class ConnectionError(DatabaseError):
    """Raised when database connection fails."""

    pass


class IntegrityError(DatabaseError):
    """
    Raised when a database integrity constraint is violated.

    Examples: unique constraint violation, foreign key violation, etc.
    """

    pass


class OperationalError(DatabaseError):
    """
    Raised for operational database errors.

    Examples: connection timeout, server gone away, etc.
    """

    pass


class QueryError(DatabaseError):
    """
    Raised when a query execution fails.

    Examples: syntax error, invalid column name, etc.
    """

    pass


class TransactionNotSupportedError(DatabaseError):
    """
    Raised when a transaction is opened on a database that has none (only a batch of
    statements is atomic). Raised instead of running the block without one, which
    would leave partial writes when it fails halfway.
    """

    pass


def wrap_database_error(error: Exception, db_type: str = "unknown") -> DatabaseError:
    """
    Convert driver-specific exceptions to unified DatabaseError subclasses.

    Args:
        error: The original exception from the database driver
        db_type: The database type ("mysql" or "postgres")

    Returns:
        Appropriate DatabaseError subclass
    """
    error_str = str(error).lower()
    error_type = type(error).__name__.lower()

    # Integrity errors (unique constraint, foreign key, etc.)
    if any(keyword in error_str for keyword in [
        "duplicate", "unique", "integrity", "foreign key",
        "constraint", "violates"
    ]):
        return IntegrityError(str(error), error)

    # Connection errors
    if any(keyword in error_str for keyword in [
        "connection", "connect", "refused", "timeout",
        "server", "gone away", "lost connection"
    ]) or "connection" in error_type:
        return ConnectionError(str(error), error)

    # Operational errors
    if any(keyword in error_str for keyword in [
        "operational", "timeout", "deadlock", "lock wait"
    ]) or "operational" in error_type:
        return OperationalError(str(error), error)

    # Query/syntax errors
    if any(keyword in error_str for keyword in [
        "syntax", "unknown column", "no such", "undefined",
        "invalid", "does not exist"
    ]):
        return QueryError(str(error), error)

    # Default to base DatabaseError
    return DatabaseError(str(error), error)
