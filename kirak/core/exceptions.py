# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Custom exception hierarchy for the Kirak Framework

This module provides a standardized exception hierarchy for consistent
error handling across all framework modules. All exceptions extend
KirakException and include proper HTTP status codes.

Usage:
    from kirak.core.exceptions import ValidationError, DatabaseError

    # Raise validation error
    raise ValidationError("Invalid email format")

    # Raise database error (message is sanitized automatically)
    raise DatabaseError("create", "users")
"""
from typing import Optional, Dict, Any


class KirakException(Exception):
    """Base exception for all Kirak Framework errors

    All framework exceptions should inherit from this class.
    Provides consistent error structure with HTTP status codes.

    Attributes:
        message: Human-readable error message
        code: Machine-readable error code
        status_code: HTTP status code
        details: Additional error context (optional)
    """

    def __init__(
        self,
        message: str,
        code: str = "INTERNAL_ERROR",
        status_code: int = 500,
        details: Optional[Dict[str, Any]] = None
    ):
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}
        super().__init__(self.message)

    def to_dict(self) -> Dict[str, Any]:
        """Convert exception to dictionary for JSON responses"""
        return {
            "message": self.message,
            "code": self.code,
            "status_code": self.status_code,
            "details": self.details
        }


class ValidationError(KirakException):
    """Raised when user input validation fails

    Use this for client-side errors like invalid parameters,
    missing required fields, or malformed data.

    HTTP Status Code: 400 Bad Request
    """

    def __init__(self, message: str, field: Optional[str] = None, details: Optional[Dict[str, Any]] = None):
        code = "VALIDATION_ERROR"
        status_code = 400
        error_details = details or {}
        if field:
            error_details["field"] = field
        super().__init__(message, code, status_code, error_details)


class PermissionDenied(KirakException):
    """Raised when user lacks permission for requested operation

    Use this for authorization failures, insufficient privileges,
    or role-based access control violations.

    HTTP Status Code: 403 Forbidden
    """

    def __init__(self, message: str, resource: Optional[str] = None, role: Optional[str] = None):
        code = "PERMISSION_DENIED"
        status_code = 403
        details = {}
        if resource:
            details["resource"] = resource
        if role:
            details["role"] = role
        super().__init__(message, code, status_code, details)


class DatabaseError(KirakException):
    """Raised when database operations fail

    IMPORTANT: This exception SANITIZES error messages to prevent
    information disclosure. Internal database errors are logged
    separately with full details.

    HTTP Status Code: 500 Internal Server Error
    """

    def __init__(self, operation: str, model_name: str, sanitize: bool = True):
        """Initialize database error with sanitized message

        Args:
            operation: The database operation that failed (e.g., "create", "fetch")
            model_name: The model/table being accessed
            sanitize: Whether to use generic message (default: True for security)
        """
        code = "DATABASE_ERROR"
        status_code = 500

        # Always use sanitized message for security
        if sanitize:
            message = f"Database error during {operation} operation on {model_name}"
        else:
            # Only use unsanitized messages in development/testing
            message = f"Database operation '{operation}' failed for model '{model_name}'"

        details = {
            "operation": operation,
            "model": model_name
        }

        super().__init__(message, code, status_code, details)


class DatabaseReadOnlyError(KirakException):
    """Raised when the database refuses a write because it is read-only

    A hosting platform sets a database read-only when it is over its size quota. Reads
    still work; every write (including a login, which stores a refresh token) is refused.

    HTTP Status Code: 403 Forbidden
    """

    def __init__(self):
        message = "The database is read-only (its storage quota is used), so writes are refused. Reads still work."
        super().__init__(message, "DATABASE_READ_ONLY", 403)


class DatabaseWriteDeniedError(KirakException):
    """Raised when the database refuses a write because the app's role may not write

    A hosting platform can make an app read-only by revoking its database role's writes (behind
    a connection pooler, the only form that holds). Reads still work.

    HTTP Status Code: 403 Forbidden
    """

    def __init__(self):
        message = ("The database refused this write: the app's database role may not write (for example, "
                   "the app is read-only). Reads still work.")
        super().__init__(message, "DATABASE_WRITE_DENIED", 403)


class NotFoundError(KirakException):
    """Raised when requested resource is not found

    Use this when a specific record or resource cannot be located.

    HTTP Status Code: 404 Not Found
    """

    def __init__(self, message: str, resource_type: Optional[str] = None, resource_id: Optional[str] = None):
        code = "NOT_FOUND"
        status_code = 404
        details = {}
        if resource_type:
            details["resource_type"] = resource_type
        if resource_id:
            details["resource_id"] = resource_id
        super().__init__(message, code, status_code, details)


class AuthenticationError(KirakException):
    """Raised when authentication fails

    Use this for invalid credentials, expired tokens,
    or missing authentication.

    HTTP Status Code: 401 Unauthorized
    """

    def __init__(self, message: str = "Authentication required", code: str = "AUTHENTICATION_ERROR"):
        status_code = 401
        super().__init__(message, code, status_code)


class ConfigurationError(KirakException):
    """Raised when framework configuration is invalid

    Use this for startup-time errors like invalid models.json,
    missing environment variables, or misconfigured services.

    HTTP Status Code: 500 Internal Server Error
    """

    def __init__(self, message: str, config_key: Optional[str] = None):
        code = "CONFIGURATION_ERROR"
        status_code = 500
        details = {}
        if config_key:
            details["config_key"] = config_key
        super().__init__(message, code, status_code, details)


class TransactionHookWriteError(KirakException):
    """Raised when a hook writes while a transaction holds SQLite's write lock

    Hooks run outside the transaction, so the write would wait for the lock the
    transaction keeps until the hook returns, and could only time out.

    HTTP Status Code: 500 Internal Server Error
    """

    def __init__(self, hook_name: str):
        message = (
            f"Hook '{hook_name}' writes to the database while a transaction holds SQLite's "
            "write lock; hooks run outside the transaction, so the write cannot run until it "
            "ends. Make the write in the transaction's own function instead."
        )
        super().__init__(message, "TRANSACTION_HOOK_WRITE", 500, {"hook": hook_name})


class TransactionAbortedError(KirakException):
    """Raised when a PostgreSQL transaction is used after one of its statements failed

    PostgreSQL aborts the whole transaction when a statement fails: it refuses every later
    statement and turns the commit into a rollback. Raised for the next statement, and
    when the transaction ends as if it had succeeded, so a caught error cannot hide a
    rollback.

    HTTP Status Code: 500 Internal Server Error
    """

    def __init__(self):
        message = (
            "An earlier statement in this transaction failed, so PostgreSQL rolled the whole "
            "transaction back. Do not catch a failed write and go on in the same transaction: "
            "check first (exists) or use upsert."
        )
        super().__init__(message, "TRANSACTION_ABORTED", 500)


class TransactionConcurrentUseError(KirakException):
    """Raised when two operations use one transaction's connection at the same time

    A transaction has one connection, and a connection runs one statement at a time; tasks
    started inside a transaction (asyncio.gather) share it.

    HTTP Status Code: 500 Internal Server Error
    """

    def __init__(self):
        message = (
            "Two operations used this transaction's connection at the same time (asyncio.gather "
            "or tasks started inside a transaction). Await them one at a time."
        )
        super().__init__(message, "TRANSACTION_CONCURRENT_USE", 500)
