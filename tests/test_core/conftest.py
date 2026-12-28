"""
Integration-test fixtures for the kirak CRUD engine.

Requires live MySQL and PostgreSQL instances (see tests/docker-compose.yml); SQLite
databases are files in a pytest temporary directory.
Tests are SKIPPED unless the ``KIRAK_INTEGRATION=1`` env var is set.

Quick start:
    docker compose -f tests/docker-compose.yml up -d
    KIRAK_INTEGRATION=1 pytest tests/test_core/ -v -m integration
"""
from __future__ import annotations

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Test model definition
# ---------------------------------------------------------------------------

TEST_MODELS: Dict[str, Any] = {
    "items": {
        "table": "test_items", "id_type": "integer",
        "soft_delete": True,
        "access": {
            "fetch":   [{"role": "admin"}, {"role": "user"}],
            "create":  [{"role": "admin"}],
            "update":  [{"role": "admin"}],
            "delete":  [{"role": "admin"}],
            "destroy": [{"role": "admin"}],
            "restore": [{"role": "admin"}],
            "search":  [{"role": "admin"}, {"role": "user"}],
            "count":   [{"role": "admin"}, {"role": "user"}],
            "exists":  [{"role": "admin"}, {"role": "user"}],
            "upsert":  [{"role": "admin"}],
        },
        "schema": {
            "name":      {"type": "string", "required": True, "searchable": True},
            "slug":      {"type": "string",  "unique": True},
            "value":     {"type": "integer", "required": False},
            "is_active": {"type": "boolean", "required": False},
        },
    }
}

_MYSQL_DDL = """
CREATE TABLE IF NOT EXISTS test_items (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    name        VARCHAR(255) NOT NULL,
    slug        VARCHAR(255) NOT NULL UNIQUE,
    value       INT DEFAULT NULL,
    is_active   TINYINT(1) DEFAULT 1,
    created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    deleted_at  DATETIME DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS test_items (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(255) NOT NULL,
    slug        VARCHAR(255) NOT NULL UNIQUE,
    value       INTEGER DEFAULT NULL,
    is_active   BOOLEAN DEFAULT TRUE,
    created_at  TIMESTAMP DEFAULT NOW(),
    updated_at  TIMESTAMP DEFAULT NOW(),
    deleted_at  TIMESTAMP DEFAULT NULL
)
"""

_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS test_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        VARCHAR(255) NOT NULL,
    slug        VARCHAR(255) NOT NULL UNIQUE,
    value       INTEGER DEFAULT NULL,
    is_active   BOOLEAN DEFAULT 1,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    deleted_at  TIMESTAMP DEFAULT NULL
)
"""


def _require_integration() -> None:
    if not os.getenv("KIRAK_INTEGRATION"):
        pytest.skip("Set KIRAK_INTEGRATION=1 and run docker-compose to enable integration tests")


# ---------------------------------------------------------------------------
# Shared user fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def admin_user() -> Dict[str, Any]:
    return {"id": 999, "role": "admin", "token": "admin-token", "status_code": 200}


@pytest.fixture()
def regular_user() -> Dict[str, Any]:
    return {"id": 1, "role": "user", "token": "user-token", "status_code": 200}


# ---------------------------------------------------------------------------
# MySQL fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def mysql_db() -> AsyncGenerator[Any, None]:
    _require_integration()

    from kirak.core.database.factory import create_database_driver

    db = create_database_driver("mysql", {
        "host": os.getenv("TEST_MYSQL_HOST", "127.0.0.1"),
        "port": int(os.getenv("TEST_MYSQL_PORT", "3307")),
        "user": os.getenv("TEST_MYSQL_USER", "kirak"),
        "password": os.getenv("TEST_MYSQL_PASSWORD", "kirak_test_pw"),
        "database": os.getenv("TEST_MYSQL_DB", "kirak_test"),
        "pool_min": 1,
        "pool_max": 2,
    })
    await db.connect()

    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP TABLE IF EXISTS test_items")
            await cur.execute(_MYSQL_DDL)

    yield db

    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP TABLE IF EXISTS test_items")
    await db.disconnect()


@pytest_asyncio.fixture(loop_scope="module")
async def mysql_engine(mysql_db: Any) -> Any:
    """CrudEngine backed by a live MySQL pool."""
    from kirak.core.engine import CrudEngine
    return CrudEngine(models=TEST_MODELS, db_pool=mysql_db, auth=None)


# ---------------------------------------------------------------------------
# PostgreSQL fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def postgres_db() -> AsyncGenerator[Any, None]:
    _require_integration()

    from kirak.core.database.factory import create_database_driver

    db = create_database_driver("postgres", {
        "host": os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
        "port": int(os.getenv("TEST_POSTGRES_PORT", "5433")),
        "user": os.getenv("TEST_POSTGRES_USER", "kirak"),
        "password": os.getenv("TEST_POSTGRES_PASSWORD", "kirak_test_pw"),
        "database": os.getenv("TEST_POSTGRES_DB", "kirak_test"),
        "pool_min": 1,
        "pool_max": 2,
    })
    await db.connect()

    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP TABLE IF EXISTS test_items")
            await cur.execute(_POSTGRES_DDL)

    yield db

    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP TABLE IF EXISTS test_items")
    await db.disconnect()


@pytest_asyncio.fixture(loop_scope="module")
async def postgres_engine(postgres_db: Any) -> Any:
    """CrudEngine backed by a live PostgreSQL pool."""
    from kirak.core.engine import CrudEngine
    return CrudEngine(models=TEST_MODELS, db_pool=postgres_db, auth=None)


# ---------------------------------------------------------------------------
# SQLite fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def sqlite_db(tmp_path_factory: pytest.TempPathFactory) -> AsyncGenerator[Any, None]:
    _require_integration()

    from kirak.core.database.factory import create_database_driver

    db = create_database_driver("sqlite", connect_config("sqlite", tmp_path_factory))
    await db.connect()

    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(_SQLITE_DDL)

    yield db

    await db.disconnect()


@pytest_asyncio.fixture(loop_scope="module")
async def sqlite_engine(sqlite_db: Any) -> Any:
    """CrudEngine backed by a SQLite database file."""
    from kirak.core.engine import CrudEngine
    return CrudEngine(models=TEST_MODELS, db_pool=sqlite_db, auth=None)


@pytest.fixture(params=ENGINES)
def crud_engine(request: pytest.FixtureRequest) -> Any:
    """The CrudEngine of each database in turn."""
    return request.getfixturevalue(f"{request.param}_engine")


# ---------------------------------------------------------------------------
# GraphQL multi-root mutation transaction fixture
# ---------------------------------------------------------------------------

GQL_TXN_MODELS: Dict[str, Any] = {
    "post": {
        "table": "gql_txn_post", "id_type": "integer",
        "soft_delete": False,
        "access": {
            "create": [{"role": "admin"}],
            "search": [{"role": "admin"}],
            "fetch":  [{"role": "admin"}],
            "count":  [{"role": "admin"}],
        },
        "schema": {"title": {"type": "string", "searchable": True}},
    },
    "comment": {
        "table": "gql_txn_comment", "id_type": "integer",
        "soft_delete": False,
        "access": {
            "create": [{"role": "admin"}],
            "search": [{"role": "admin"}],
        },
        "schema": {
            "post_id": {"type": "integer"},
            "body":    {"type": "string"},
        },
    },
}

_GQL_TXN_MYSQL_DDL = [
    "DROP TABLE IF EXISTS gql_txn_comment",
    "DROP TABLE IF EXISTS gql_txn_post",
    """
    CREATE TABLE gql_txn_post (
        id         INT AUTO_INCREMENT PRIMARY KEY,
        title      VARCHAR(255) NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE gql_txn_comment (
        id         INT AUTO_INCREMENT PRIMARY KEY,
        post_id    INT NOT NULL,
        body       VARCHAR(255) NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        CONSTRAINT fk_gql_txn_comment_post
            FOREIGN KEY (post_id) REFERENCES gql_txn_post (id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

_GQL_TXN_POSTGRES_DDL = [
    "DROP TABLE IF EXISTS gql_txn_comment",
    "DROP TABLE IF EXISTS gql_txn_post",
    """
    CREATE TABLE gql_txn_post (
        id         SERIAL PRIMARY KEY,
        title      VARCHAR(255) NOT NULL,
        created_at TIMESTAMP DEFAULT NOW(),
        updated_at TIMESTAMP DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE gql_txn_comment (
        id         SERIAL PRIMARY KEY,
        post_id    INTEGER NOT NULL REFERENCES gql_txn_post (id),
        body       VARCHAR(255) NOT NULL,
        created_at TIMESTAMP DEFAULT NOW(),
        updated_at TIMESTAMP DEFAULT NOW()
    )
    """,
]


_GQL_TXN_SQLITE_DDL = [
    "DROP TABLE IF EXISTS gql_txn_comment",
    "DROP TABLE IF EXISTS gql_txn_post",
    """
    CREATE TABLE gql_txn_post (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        title      VARCHAR(255) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE gql_txn_comment (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id    INTEGER NOT NULL REFERENCES gql_txn_post (id),
        body       VARCHAR(255) NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


async def _reset_gql_txn_schema(db: Any, statements: list) -> None:
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            for stmt in statements:
                await cur.execute(stmt)


_GQL_TXN_DDL = {
    "mysql": _GQL_TXN_MYSQL_DDL,
    "postgres": _GQL_TXN_POSTGRES_DDL,
    "sqlite": _GQL_TXN_SQLITE_DDL,
}


@pytest_asyncio.fixture()
async def kirak_app_factory(tmp_path_factory):
    """Yield an async factory: ``await factory(engine)`` -> CrudEngine wired to
    the named engine's test DB with fresh `post` + `comment` tables.
    `comment.post_id` is a real FK, so inserting a comment for a missing post
    fails -- and a multi-root mutation that does both must roll everything back.

    Self-contained: it builds its own driver rather than depending on the
    module-scoped `mysql_db` / `postgres_db` fixtures, so one engine can run
    even when the other engine's driver package is not installed. A parametrize
    slot whose driver is missing calls `pytest.skip` from inside the test.
    """
    _require_integration()
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    made: list = []

    async def _factory(engine: str):
        if engine not in _GQL_TXN_DDL:
            raise ValueError(f"unknown engine: {engine}")
        db = create_database_driver(engine, connect_config(engine, tmp_path_factory))
        await db.connect()
        await _reset_gql_txn_schema(db, _GQL_TXN_DDL[engine])
        made.append(db)
        return CrudEngine(models=GQL_TXN_MODELS, db_pool=db, auth=None)

    yield _factory

    drop = ["DROP TABLE IF EXISTS gql_txn_comment", "DROP TABLE IF EXISTS gql_txn_post"]
    for db in made:
        try:
            await _reset_gql_txn_schema(db, drop)
        finally:
            await db.disconnect()
