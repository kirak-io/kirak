# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Factory for creating database drivers with lazy imports.
"""

import os
import re
import tomllib
from pathlib import Path
from typing import Callable, Dict, Any, Optional

from dotenv import find_dotenv, load_dotenv

from .base import DatabaseDriver

# Drivers Kirak does not ship, by database.type (register_database_driver)
_registered: Dict[str, Callable[[Dict[str, Any]], DatabaseDriver]] = {}


def register_database_driver(db_type: str, create: Callable[[Dict[str, Any]], DatabaseDriver]) -> None:
    """Use `create(config)` for database.type `db_type`, in place of Kirak's own driver for it.
    Register before the app connects, for a host that reaches the database another way."""
    _registered[db_type.lower()] = create


def missing_driver_message(engine: str, package: str, extra: str) -> str:
    """The error for a database driver that is not installed, naming the step that fixes it: the
    project's own install when its pyproject.toml already asks for the driver."""
    message = f"{engine} support requires the {package} package. "
    if extra in _project_kirak_extras():
        return message + (f"This project's pyproject.toml asks for kirak[{extra}]: run "
                          f"`pip install -e .` in the project directory.")
    return message + f'Install it with: pip install "kirak[{extra}]"'


def blocked_driver_message(engine: str, package: str) -> str:
    """Error when a driver's compiled extension (.pyd) is blocked by Windows Application Control."""
    return (
        f"{engine} support requires {package}, which is installed but its compiled extension "
        f"(.pyd) was blocked by Windows Application Control (AppLocker or WDAC). "
        f"Move your virtual environment to a user-profile path that the policy trusts "
        f"(e.g. C:\\Users\\<name>\\venvs\\<project>), then run `pip install -e .` there."
    )


def _is_dll_load_blocked(e: ImportError) -> bool:
    """True when a Windows Application Control policy prevented a .pyd extension from loading."""
    return "DLL load failed" in str(e)


def _project_kirak_extras() -> set:
    """The extras of the kirak dependency in ./pyproject.toml (the project directory, where
    kirak.json is read from too). Empty when there is no readable file."""
    try:
        data = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    extras: set = set()
    for requirement in data.get("project", {}).get("dependencies", []):
        match = re.match(r"\s*kirak\s*\[([^\]]*)\]", requirement, re.IGNORECASE)
        if match:
            extras.update(extra.strip().lower() for extra in match.group(1).split(","))
    return extras


def get_database_config(database: Optional[Any] = None) -> Dict[str, Any]:
    """
    Build the database configuration.

    Everything except the password comes from the ``database`` block of kirak.json
    (a DatabaseManifest). The password is a secret and is read from DB_PASSWORD.

    Args:
        database: The manifest's DatabaseManifest. When omitted, kirak.json is loaded from
            the current working directory.

    Returns:
        Dictionary with database configuration including:
        - type: Database type ('mysql', 'postgres' or 'sqlite')
        - host: Database host
        - port: Database port
        - user: Database user
        - password: Database password
        - database: Database name (SQLite: the database file path)
        - pool_min: Minimum pool size
        - pool_max: Maximum pool size
        - pool_recycle: Connection recycle time (MySQL only)
    """
    # Resolve .env from the current working directory (project root), not from
    # this module's install location. Under the `kirak` console-script launcher
    # the default frame-based search anchors to venv/Scripts and misses it.
    load_dotenv(find_dotenv(usecwd=True))

    if database is None:
        database = _database_from_manifest()

    db_type = database.type.lower()

    # Auto-detect default port based on database type
    if db_type in ("postgres", "postgresql"):
        default_port = 5432
    elif db_type == "sqlite":
        default_port = 0
    else:
        default_port = 3306

    pool_min = database.pool_min
    pool_max = database.pool_max

    if not (1 <= pool_min <= 100):
        raise ValueError(f"database.pool_min must be between 1 and 100 (got {pool_min})")
    if not (1 <= pool_max <= 100):
        raise ValueError(f"database.pool_max must be between 1 and 100 (got {pool_max})")
    if pool_min > pool_max:
        raise ValueError(f"database.pool_min ({pool_min}) must not exceed database.pool_max ({pool_max})")

    if not database.name:
        from ..exceptions import ConfigurationError
        raise ConfigurationError(
            "database.name is required but not set. Set it to your database name (for SQLite, the database "
            "file path) in the \"database\" block of kirak.json (the password stays in the DB_PASSWORD "
            "environment variable).",
            config_key="database.name",
        )

    return {
        "type": db_type,
        "host": database.host,
        "port": database.port or default_port,
        "user": database.user,
        "password": os.getenv("DB_PASSWORD", ""),
        "database": database.name,
        "pool_min": pool_min,
        "pool_max": pool_max,
        "pool_recycle": database.pool_recycle_seconds,
    }


def _database_from_manifest() -> Any:
    """The database block of the kirak.json in the current working directory."""
    from ..exceptions import ConfigurationError
    from ..manifest import load_manifest

    try:
        return load_manifest().database
    except FileNotFoundError as exc:
        raise ConfigurationError(
            "kirak.json was not found. The database settings (type, host, port, name, user, pool sizes) "
            "are in its \"database\" block; run this from the project directory.",
            config_key="database",
        ) from exc


def create_database_driver(db_type: str, config: Dict[str, Any]) -> DatabaseDriver:
    """
    Create a database driver instance with lazy imports.

    This function imports the driver module only when it's actually needed,
    avoiding import errors when optional dependencies are not installed.

    Args:
        db_type: Database type ('mysql', 'postgres', 'postgresql' or 'sqlite')
        config: Configuration dictionary for the driver

    Returns:
        DatabaseDriver instance

    Raises:
        ImportError: If the required package for the database is not installed
        ValueError: If the db_type is not recognized

    Example:
        config = get_database_config()
        driver = create_database_driver(config["type"], config)
        await driver.connect()
    """
    db_type = db_type.lower()

    if db_type in _registered:
        return _registered[db_type](config)

    if db_type == "mysql":
        try:
            from .drivers.mysql import MySQLDriver
            return MySQLDriver(config)
        except ImportError as e:
            if _is_dll_load_blocked(e):
                raise ImportError(blocked_driver_message("MySQL", "asyncmy")) from e
            raise ImportError(missing_driver_message("MySQL", "asyncmy", "mysql")) from e

    elif db_type in ("postgres", "postgresql"):
        try:
            from .drivers.postgres import PostgresDriver
            return PostgresDriver(config)
        except ImportError as e:
            if _is_dll_load_blocked(e):
                raise ImportError(blocked_driver_message("PostgreSQL", "asyncpg")) from e
            raise ImportError(missing_driver_message("PostgreSQL", "asyncpg", "postgres")) from e

    elif db_type == "sqlite":
        from .drivers.sqlite import SQLiteDriver
        return SQLiteDriver(config)

    else:
        raise ValueError(
            f"Unknown database type: {db_type}. "
            f"Supported types: mysql, postgres (or postgresql), sqlite"
        )
