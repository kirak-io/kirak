# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Async migration runner -- applies SQL migration files and tracks them in kirak_migrations.

Bootstrap: kirak_migrations is the only table created automatically.
All other tables are created via migration files.
"""

from __future__ import annotations

import hashlib
import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from kirak.catalog.project import FILE_MISSING, MIGRATION_MODIFIED
from kirak.cli.ddl import dialect_of
from kirak.cli.sql_split import _extract_block, leading_word, split_statements
from kirak.core.database.factory import create_database_driver, get_database_config
from kirak.core.problems import CommandError

# The dialects whose DDL a transaction can roll back
_TRANSACTIONAL_DDL = ("postgresql", "sqlite")

# asyncmy relays MySQL notes at WARNING level: "table already exists" from every
# CREATE TABLE IF NOT EXISTS, "integer display width is deprecated" for TINYINT(1).
# These are expected while applying idempotent migration DDL -- keep only errors.
logging.getLogger("asyncmy").setLevel(logging.ERROR)

_CREATE_TRACKING_MYSQL = """
CREATE TABLE IF NOT EXISTS kirak_migrations (
    id         INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
    version    VARCHAR(20)  NOT NULL UNIQUE,
    name       VARCHAR(255) NOT NULL,
    checksum   VARCHAR(16)  NOT NULL,
    applied_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

_CREATE_TRACKING_POSTGRESQL = """
CREATE TABLE IF NOT EXISTS kirak_migrations (
    id         BIGSERIAL    PRIMARY KEY,
    version    VARCHAR(20)  NOT NULL UNIQUE,
    name       VARCHAR(255) NOT NULL,
    checksum   VARCHAR(16)  NOT NULL,
    applied_at TIMESTAMP    NOT NULL DEFAULT NOW()
);
"""

_CREATE_TRACKING_SQLITE = """
CREATE TABLE IF NOT EXISTS kirak_migrations (
    id         INTEGER      PRIMARY KEY AUTOINCREMENT,
    version    VARCHAR(20)  NOT NULL UNIQUE,
    name       VARCHAR(255) NOT NULL,
    checksum   VARCHAR(16)  NOT NULL,
    applied_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

_CREATE_TRACKING = {
    "mysql": _CREATE_TRACKING_MYSQL,
    "postgresql": _CREATE_TRACKING_POSTGRESQL,
    "sqlite": _CREATE_TRACKING_SQLITE,
}



def tracking_table_sql(dialect: str) -> str:
    """CREATE TABLE IF NOT EXISTS kirak_migrations for "mysql", "postgresql" or "sqlite"."""
    return _CREATE_TRACKING[dialect]


def _file_checksum(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()[:16]


async def _bootstrap(driver: Any, dialect: str) -> None:
    ddl = _CREATE_TRACKING[dialect]
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(ddl)


async def _applied_versions(driver: Any) -> Set[str]:
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT version FROM kirak_migrations ORDER BY version")
            rows = await cur.fetchall()
    return {row["version"] for row in rows}


async def _applied_info(driver: Any) -> Dict[str, Dict[str, Any]]:
    async with driver.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT version, name, checksum, applied_at FROM kirak_migrations ORDER BY version"
            )
            rows = await cur.fetchall()
    return {row["version"]: {key: row[key] for key in ("name", "checksum", "applied_at")} for row in rows}


async def _apply_file(driver: Any, content: str, dialect: str, version: str, name: str) -> None:
    """Run the file's block for dialect and record it in kirak_migrations, in one transaction
    where DDL can roll back (PostgreSQL, SQLite): a failed statement leaves neither the earlier
    ones nor the row. MySQL commits each DDL statement itself, so there a failure keeps what ran
    before it and the row is not written."""
    stmts = split_statements(_extract_block(content, dialect), dialect)
    d = driver.dialect
    record = f"INSERT INTO kirak_migrations (version, name, checksum) VALUES ({d.placeholder(0)}, {d.placeholder(1)}, {d.placeholder(2)})"
    async with driver.acquire() as conn:
        async with (conn.transaction() if dialect in _TRANSACTIONAL_DDL else nullcontext()):
            async with conn.cursor() as cur:
                for stmt in stmts:
                    await cur.execute(stmt)
                await cur.execute(record, (version, name, _file_checksum(content)))


def migration_version(path: Path) -> str:
    """The version of a migration file: the name up to the first underscore."""
    return path.stem.split("_")[0]


def _migration_files(migrations_dir: Path) -> List[Path]:
    """The migration files in version order. Applied files are recorded by version, so two
    files with one version would leave the second unapplied without a word: refuse them."""
    files = sorted(migrations_dir.glob("[0-9]*.sql"))
    seen: Dict[str, Path] = {}
    for path in files:
        version = migration_version(path)
        if version in seen:
            raise ValueError(
                f"Migrations {seen[version].name} and {path.name} have the same version {version}. "
                "Rename the one not yet applied to a later version."
            )
        seen[version] = path
    return files


MIGRATION_STATEMENT_REFUSED = "migration_statement_refused"
MIGRATION_UNREADABLE = "migration_unreadable"
# Statements that start, end or split a transaction. Kirak runs each file and its kirak_migrations
# row in one transaction it owns, so a COMMIT in the file would end it part way. START covers
# START TRANSACTION, END and ABORT are PostgreSQL's and SQLite's COMMIT and ROLLBACK.
_TRANSACTION_CONTROL = ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "START", "END", "ABORT")
_NOTHING_APPLIED = "Nothing was applied."


def _refuse_modified(modified: List[str]) -> None:
    """Rule 5 of the migration-files plan: an applied file that changed is never run past, since
    the database has what the file used to say, and a deploy refuses it the same way."""
    if not modified:
        return
    raise CommandError(
        MIGRATION_MODIFIED,
        f"Edited after they were applied: {', '.join(modified)}. The database has what they used to say.",
        hint="Put each file back as it was applied (for example with git), and write the change as a new "
             f"migration. {_NOTHING_APPLIED}")


def _check_migration_file(name: str, content: str, dialect: str) -> List[str]:
    """The statements of a migration's block for dialect. Refuses a block that cannot run as Kirak
    runs it: a transaction-control statement, a psql command (a line starting with a backslash: a
    deploy to a server sends the SQL through psql), or SQL that cannot be read (no block for
    dialect, a quote left open)."""
    try:
        block = _extract_block(content, dialect)
        statements = split_statements(block, dialect)
    except ValueError as exc:
        raise CommandError(MIGRATION_UNREADABLE, f"{name}: {exc}",
                           hint=f"Fix the file's SQL. {_NOTHING_APPLIED}") from exc
    for statement in statements:
        word = leading_word(statement, dialect)
        if word in _TRANSACTION_CONTROL:
            raise CommandError(
                MIGRATION_STATEMENT_REFUSED,
                f"{name}: '{word}' controls the transaction, which Kirak owns.",
                hint="Remove it: Kirak runs each migration file and its record in one transaction (on MySQL, "
                     f"statement by statement). {_NOTHING_APPLIED}")
    for number, line in enumerate(block.splitlines(), start=1):
        if line.lstrip().startswith("\\"):
            raise CommandError(
                MIGRATION_STATEMENT_REFUSED,
                f"{name}: the {dialect.upper()} block's line {number} is a psql command ({line.strip()}), not SQL.",
                hint=f"Remove it: a migration is sent to the database as SQL, not run by psql. {_NOTHING_APPLIED}")
    return statements


def _without_file(applied: Dict[str, Dict[str, Any]], files: List[Path]) -> List[Dict[str, Any]]:
    """The applied migrations (_applied_info) none of `files` is, each with its version."""
    on_disk = {migration_version(path) for path in files}
    return [{"version": version, **info} for version, info in applied.items() if version not in on_disk]


async def run_migrate(migrations_dir: Path) -> Tuple[int, int, List[str]]:
    """Apply all pending *.sql files in migrations_dir. Returns (applied, skipped, the names of applied
    migrations with no file there). Every file is checked before any runs: an applied file that changed,
    or a pending one _check_migration_file refuses, stops the command with nothing applied."""
    cfg = get_database_config()
    dialect = dialect_of(cfg["type"])
    driver = create_database_driver(cfg["type"], cfg)
    await driver.connect()
    try:
        await _bootstrap(driver, dialect)
        done = await _applied_info(driver)
        pending: List[Tuple[Path, str]] = []
        modified: List[str] = []
        skipped = 0
        files = _migration_files(migrations_dir)
        for path in files:
            content = path.read_text(encoding="utf-8")
            applied_file = done.get(migration_version(path))
            if applied_file is None:
                _check_migration_file(path.name, content, dialect)
                pending.append((path, content))
                continue
            skipped += 1
            if _file_checksum(content) != applied_file["checksum"]:
                modified.append(path.stem)
        _refuse_modified(modified)
        for path, content in pending:
            await _apply_file(driver, content, dialect, migration_version(path), path.stem)
    finally:
        await driver.disconnect()
    return len(pending), skipped, [row["name"] for row in _without_file(done, files)]


# Whether the database has kirak_migrations: kirak run must not create it.
_TRACKING_EXISTS_SQL = {
    "mysql": "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = 'kirak_migrations'",
    "postgresql": ("SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema()"
                   " AND table_name = 'kirak_migrations'"),
    "sqlite": "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kirak_migrations'",
}


async def pending_files(migrations_dir: Path) -> List[str]:
    """The names of the migration files the database has not applied. The database is only read."""
    files = _migration_files(migrations_dir)
    cfg = get_database_config()
    driver = create_database_driver(cfg["type"], cfg)
    await driver.connect()
    try:
        async with driver.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(_TRACKING_EXISTS_SQL[dialect_of(cfg["type"])])
                tracked = bool(await cur.fetchall())
        applied = await _applied_versions(driver) if tracked else set()
    finally:
        await driver.disconnect()
    return [path.stem for path in files if migration_version(path) not in applied]


MISSING_LOCALLY = "missing locally"


def _mark_out_of_order(rows: List[Dict[str, Any]], newest_applied: str) -> List[Dict[str, Any]]:
    """out_of_order on each pending row older than the newest applied migration: it is applied after newer ones,
    usually because its branch was merged late."""
    for row in rows:
        if row["status"] == "pending" and row["version"] < newest_applied:
            row["out_of_order"] = True
    return rows


def deployed_status(migrations_dir: Path, applied: Dict[str, str]) -> List[Dict[str, Any]]:
    """Per-migration status rows of a database that has applied `applied` (version -> checksum), in version
    order, as get_status gives them for the local database. A version the folder lacks is "missing locally":
    a deploy from this folder is refused (migrations_behind) until it is pulled."""
    paths = _migration_files(migrations_dir) if migrations_dir.is_dir() else []
    files = {migration_version(path): path for path in paths}
    rows = []
    for version in sorted(set(files) | set(applied)):
        path = files.get(version)
        if path is None:
            rows.append({"version": version, "name": "", "status": MISSING_LOCALLY})
            continue
        if version not in applied:
            status = "pending"
        elif _file_checksum(path.read_text(encoding="utf-8")) != applied[version]:
            status = "applied (MODIFIED)"
        else:
            status = "applied"
        rows.append({"version": version, "name": path.stem, "status": status})
    return _mark_out_of_order(rows, max(applied, default=""))


async def get_status(migrations_dir: Path) -> List[Dict[str, Any]]:
    """Return per-migration status rows for kirak db status, in version order: the files of migrations_dir, and
    the applied migrations that have none there."""
    cfg = get_database_config()
    dialect = dialect_of(cfg["type"])
    driver = create_database_driver(cfg["type"], cfg)
    await driver.connect()
    try:
        await _bootstrap(driver, dialect)
        info = await _applied_info(driver)
    finally:
        await driver.disconnect()

    files = _migration_files(migrations_dir)
    rows = [{"version": row["version"], "name": row["name"], "status": FILE_MISSING,
             "applied_at": str(row["applied_at"])} for row in _without_file(info, files)]
    for path in files:
        version = migration_version(path)
        content = path.read_text(encoding="utf-8")
        current_cs = _file_checksum(content)
        if version in info:
            db = info[version]
            mismatch = current_cs != db["checksum"]
            rows.append({
                "version": version,
                "name": path.stem,
                "status": "applied (MODIFIED)" if mismatch else "applied",
                "applied_at": str(db.get("applied_at", "")),
            })
        else:
            rows.append({"version": version, "name": path.stem, "status": "pending", "applied_at": ""})
    return _mark_out_of_order(sorted(rows, key=lambda row: row["version"]), max(info, default=""))


async def drop_all_tables(dialect: str) -> None:
    """Drop every table in the database. Dev-only, requires --force flag."""
    cfg = get_database_config()
    driver = create_database_driver(cfg["type"], cfg)
    await driver.connect()
    try:
        async with driver.acquire() as conn:
            async with conn.cursor() as cur:
                if dialect == "mysql":
                    await cur.execute("SET FOREIGN_KEY_CHECKS=0")
                    await cur.execute(
                        # MySQL 8 names the column TABLE_NAME unless it is aliased
                        "SELECT table_name AS table_name FROM information_schema.tables"
                        " WHERE table_schema = DATABASE()"
                    )
                    tables = [row["table_name"] for row in await cur.fetchall()]
                    for t in tables:
                        await cur.execute(f"DROP TABLE IF EXISTS `{t}`")
                    await cur.execute("SET FOREIGN_KEY_CHECKS=1")
                elif dialect == "sqlite":
                    await cur.execute("PRAGMA foreign_keys = OFF")
                    await cur.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                    )
                    tables = [row["name"] for row in await cur.fetchall()]
                    for t in tables:
                        await cur.execute(f'DROP TABLE IF EXISTS "{t}"')
                    await cur.execute("PRAGMA foreign_keys = ON")
                else:
                    await cur.execute(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                    )
                    tables = [row["tablename"] for row in await cur.fetchall()]
                    for t in tables:
                        await cur.execute(f'DROP TABLE IF EXISTS "{t}" CASCADE')
    finally:
        await driver.disconnect()
