# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Database abstraction layer for Kirak Framework.

Provides database-agnostic interfaces for MySQL, PostgreSQL and SQLite support.
"""

from .base import DatabaseDriver, Dialect, UnifiedConnection, UnifiedCursor
from .factory import create_database_driver, get_database_config, register_database_driver
from .exceptions import (
    DatabaseError,
    ConnectionError,
    IntegrityError,
    OperationalError,
    QueryError,
    TransactionNotSupportedError,
)

__all__ = [
    # Core abstractions
    "DatabaseDriver",
    "Dialect",
    "UnifiedConnection",
    "UnifiedCursor",
    # Factory
    "create_database_driver",
    "get_database_config",
    "register_database_driver",
    # Exceptions
    "DatabaseError",
    "ConnectionError",
    "IntegrityError",
    "OperationalError",
    "QueryError",
    "TransactionNotSupportedError",
]
