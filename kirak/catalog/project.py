# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Facts about a Kirak project, read from its files.

Each function takes the project root and returns plain data plus a list of Problems;
the CLI formats it (kirak info, kirak db status --json) and other tools can call it
directly. Nothing here imports the project's code, reads its .env or depends on the
current directory, so it works on a project folder that has no virtualenv.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from kirak import schemas
from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME, LOCAL_OVERRIDE_FILENAME, _merge_override
from kirak.core.problems import Problem, error, warning

MODELS_FILE = "models.json"
MODELS_DIR = "models"
AGENTS_DIR = "agents"
MCP_DIR = "mcp"
MIGRATIONS_DIR = "migrations"
SNAPSHOT_FILE = "models_snapshot.json"

# Problem codes (public contract).
INVALID_JSON = "invalid_json"
NO_MODELS = "no_models"
SCHEMAS_STALE = "schemas_stale"
MIGRATION_PENDING = "migration_pending"
MIGRATION_MODIFIED = "migration_modified"
MIGRATION_FILE_MISSING = "migration_file_missing"
DATABASE_DRIVER_NOT_INSTALLED = "database_driver_not_installed"

Facts = Tuple[Dict[str, Any], List[Problem]]


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _read_json(root: Path, path: Path, problems: List[Problem]) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        problems.append(error(INVALID_JSON, f"Cannot read {path.name}: {exc}", _relative(root, path)))
        return None


def model_files(models_dir: Path) -> List[Path]:
    """The model files of a models/ directory, one model per file, named by the file. A
    models.json in it is not one: it is a whole models file (see models_location)."""
    if not models_dir.is_dir():
        return []
    return sorted(p for p in models_dir.glob("*.json") if p.name != MODELS_FILE)


def models_candidates(root: Path) -> List[Path]:
    """Every place in the project that holds models, in the order tools prefer them: a
    models/ directory of model files, a whole models/models.json, a whole models.json."""
    models_dir = root / MODELS_DIR
    found = [models_dir] if model_files(models_dir) else []
    found += [path for path in (models_dir / MODELS_FILE, root / MODELS_FILE) if path.is_file()]
    return found


def models_location(root: Path) -> Optional[Path]:
    """Where the project's models are, for every tool that reads them (kirak db, validate,
    info): the first of models_candidates, else an empty models/ directory. None when
    there is none. The app itself reads the models_path given to create_kirak_app."""
    candidates = models_candidates(root)
    if candidates:
        return candidates[0]
    models_dir = root / MODELS_DIR
    return models_dir if models_dir.is_dir() else None


def _models_facts(root: Path, problems: List[Problem]) -> Dict[str, Any]:
    location = models_location(root)
    if location is not None and location.is_dir():
        names = [p.stem for p in model_files(location)]
        return {"layout": "directory", "path": f"{MODELS_DIR}/", "names": names}

    if location is not None:
        data = schemas.strip_schema_key(_read_json(root, location, problems))
        names = sorted(data) if isinstance(data, dict) else []
        return {"layout": "file", "path": _relative(root, location), "names": names}

    problems.append(warning(NO_MODELS, f"No {MODELS_DIR}/ directory or {MODELS_FILE} found."))
    return {"layout": None, "path": None, "names": []}


def _agent_names(root: Path, problems: List[Problem]) -> List[str]:
    agents_dir = root / AGENTS_DIR
    if not agents_dir.is_dir():
        return []
    names = []
    for path in sorted(agents_dir.glob("*.json")):
        data = _read_json(root, path, problems)
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            names.append(data["name"])
    return names


def _mcp_servers(root: Path, problems: List[Problem], manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The MCP servers declared in mcp/: name, URL path, file, access level and tool names (as
    the file lists them; Python tools are registered in code and not listed). Not checked
    here: `kirak validate mcp` does that."""
    from kirak.catalog.specs.mcp import path_prefix

    servers_dir = root / MCP_DIR
    if not servers_dir.is_dir():
        return []
    routes = manifest.get("routes") if isinstance(manifest.get("routes"), dict) else {}
    prefixes = routes.get("module_prefixes") if isinstance(routes.get("module_prefixes"), dict) else {}
    prefix = path_prefix(prefixes)
    servers = []
    for path in sorted(servers_dir.glob("*.json")):
        data = _read_json(root, path, problems)
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            continue
        tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
        servers.append({
            "name": data["name"],
            "path": f"{prefix}/{data['name']}/",
            "file": _relative(root, path),
            "access": data.get("access", "User"),
            # In the new format each key IS the tool name.
            "tools": list(tools.keys()),
        })
    return servers


def read_manifest(root: Path, problems: List[Problem]) -> Dict[str, Any]:
    """kirak.json merged with kirak.local.json, as the app reads it; not validated here."""
    raw = _read_json(root, root / DEFAULT_MANIFEST_FILENAME, problems)
    raw = schemas.strip_schema_key(raw) if isinstance(raw, dict) else {}
    local_path = root / LOCAL_OVERRIDE_FILENAME
    if local_path.is_file():
        local = _read_json(root, local_path, problems)
        if isinstance(local, dict):
            raw = _merge_override(raw, schemas.strip_schema_key(local))
    # An integration's type may come from its profile; kirak validate reports a missing or wrong one.
    from kirak.integrations.profile_files import fill_instance_types

    return fill_instance_types(raw, root)[0]


def missing_database_driver(manifest: Dict[str, Any], extras: Optional[Set[str]] = None) -> Optional[str]:
    """The message when the driver for database.type is not installed, else None.

    `extras` (from --extras) replaces the import check, as for modules."""
    from kirak.catalog import assemble
    from kirak.catalog.specs.core import DATABASE_DRIVERS, DEFAULT_DATABASE_TYPE

    database = manifest.get("database")
    db_type = (database.get("type") if isinstance(database, dict) else None) or DEFAULT_DATABASE_TYPE
    driver = DATABASE_DRIVERS.get(str(db_type).lower())
    if driver is None:
        return None  # the schema check reports an unknown type
    pip_extra, package = driver
    if assemble.is_installed(pip_extra, package, extras):
        return None
    return (f"database.type is {db_type} but its driver ({package}) is not installed: "
            f"{assemble.install_hint(pip_extra)}")


def project_info(root: Path, kirak_version: str) -> Facts:
    """What an agent needs to orient itself in a project, without touching the database."""
    problems: List[Problem] = []
    manifest = read_manifest(root, problems)
    modules = manifest.get("modules")

    stale = schemas.stale_exports(root, kirak_version)
    for path in stale:
        problems.append(warning(
            SCHEMAS_STALE,
            "A schema in .kirak/ was exported from another Kirak version; run `kirak schema` to update it.",
            _relative(root, path),
        ))

    driver_message = missing_database_driver(manifest)
    if driver_message:
        problems.append(warning(DATABASE_DRIVER_NOT_INSTALLED, driver_message, DEFAULT_MANIFEST_FILENAME, "database.type"))

    migrations_dir = root / MIGRATIONS_DIR
    migration_files = sorted(migrations_dir.glob("[0-9]*.sql")) if migrations_dir.is_dir() else []

    data = {
        "kirak_version": kirak_version,
        "project_root": str(root),
        "manifest": DEFAULT_MANIFEST_FILENAME,
        "local_override": (root / LOCAL_OVERRIDE_FILENAME).is_file(),
        "modules": modules if isinstance(modules, list) else [],
        "models": _models_facts(root, problems),
        "agents": _agent_names(root, problems),
        "mcp_servers": _mcp_servers(root, problems, manifest),
        "schemas": {
            "exported": (root / schemas.EXPORT_DIR).is_dir(),
            "stale": [_relative(root, p) for p in stale],
        },
        "migrations": {
            "directory": migrations_dir.is_dir(),
            "files": len(migration_files),
            "snapshot": (migrations_dir / SNAPSHOT_FILE).is_file(),
        },
    }
    return data, problems


# The status of a migration the database has applied and migrations/ has no file for
FILE_MISSING = "applied (FILE MISSING)"


def migration_file_missing(name: str) -> Problem:
    file = f"{MIGRATIONS_DIR}/{name}.sql"
    return warning(MIGRATION_FILE_MISSING, f"The database has applied {name}, but {file} does not exist.", file,
                   hint="Put the file back, for example with git.")


def summarize_migration_status(rows: List[Dict[str, Any]]) -> Facts:
    """Turn `kirak db status` rows into facts: a pending migration, or an applied one without its
    file, is a warning; a migration file edited after it was applied is an error."""
    problems: List[Problem] = []
    for row in rows:
        file = f"{MIGRATIONS_DIR}/{row['name']}.sql"
        if row["status"] == "pending":
            problems.append(warning(MIGRATION_PENDING, f"{row['name']} is not applied yet; run `kirak db migrate`.", file))
        elif row["status"] == FILE_MISSING:
            problems.append(migration_file_missing(row["name"]))
        elif row["status"] != "applied":
            problems.append(error(
                MIGRATION_MODIFIED,
                f"{row['name']} was changed after it was applied; restore it and add a new migration instead.",
                file,
            ))
    data = {
        "migrations": rows,
        "applied": sum(1 for r in rows if r["status"].startswith("applied")),
        "pending": sum(1 for r in rows if r["status"] == "pending"),
    }
    return data, problems
