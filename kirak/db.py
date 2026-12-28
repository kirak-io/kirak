# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Database connection management for Kirak Framework.

This module provides the main entry point for database connections.
It supports MySQL, PostgreSQL and SQLite through a unified interface.

Configuration is the "database" block of kirak.json:
    type: Database type ('mysql', 'postgres' or 'sqlite'). Default: 'mysql'
    host: Database host. Default: 'localhost'
    port: Database port. Default: 3306 (MySQL) or 5432 (PostgreSQL)
    user: Database user. Default: 'root'
    name: Database name. Required.
    pool_min: Minimum pool size. Default: 1
    pool_max: Maximum pool size. Default: 10
    pool_recycle_seconds: Connection recycle time in seconds (MySQL only). Default: 3600

The password is a secret and is read from the DB_PASSWORD environment variable.
"""

from typing import Any, Dict, Optional

from .core.database import (
    DatabaseDriver,
    create_database_driver,
    get_database_config,
)


async def connect_to_db(database: Optional[Any] = None, models: Optional[Dict[str, Any]] = None) -> DatabaseDriver:
    """
    Create and connect a database driver.

    Pure factory -- callers own the returned instance and are responsible for
    calling close_db() (or driver.disconnect()) during shutdown.  No module-level
    state is retained; use app.state.db to share the instance across requests.

    Args:
        database: The manifest's DatabaseManifest. When omitted, kirak.json is loaded from
            the current working directory.
        models: Every model of the app, built-in ones included, for a driver that decodes
            values by them (a database that returns no column types); Kirak's own ignore them.

    Returns:
        DatabaseDriver instance with active connection pool

    Example:
        db = await connect_to_db()
        app.state.db = db
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT * FROM users")
                rows = await cur.fetchall()
    """
    driver = create_db(database, models)
    await driver.connect()
    return driver


def create_db(database: Optional[Any] = None, models: Optional[Dict[str, Any]] = None) -> DatabaseDriver:
    """The database driver of connect_to_db(), not connected yet: creating it does no I/O,
    so an app can be built before it connects (kirak.core.runtime.build_at_import)."""
    config = get_database_config(database)
    config["models"] = models or {}
    return create_database_driver(config["type"], config)


async def close_db(driver: Optional[DatabaseDriver] = None) -> None:
    """
    Close database connections for the given driver.

    Args:
        driver: DatabaseDriver instance returned by connect_to_db().
                If None, this is a no-op.
    """
    if driver is not None:
        await driver.disconnect()


def get_dialect(driver: Optional[DatabaseDriver] = None):
    """
    Get the SQL dialect for the given driver.

    Args:
        driver: DatabaseDriver instance.  Returns None if driver is None.
    """
    if driver is not None:
        return driver.dialect
    return None
