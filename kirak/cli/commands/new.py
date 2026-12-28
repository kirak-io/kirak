# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak new <project-name> -- scaffold a new Kirak project.
kirak new --here          -- scaffold into the current directory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional

import typer

from kirak.__version__ import __version__
from kirak.catalog.env import development_value, env_requirements
from kirak.catalog.specs.core import DATABASE_DRIVERS, NEW_PROJECT_DATABASE_TYPE
from kirak.cli import output
from kirak.cli.commands.schema import write_schemas
from kirak.cli.project import BAD_ARGUMENT
from kirak.core.manifest import DEFAULT_MANIFEST_FILENAME
from kirak.core.problems import ERROR, Problem
from kirak.core.redact import Redactor
from kirak.schemas import EXPORT_DIR, SCHEMA_KEY, file_name

# ---------------------------------------------------------------------------
# File templates
# ---------------------------------------------------------------------------

_MAIN_PY = '''\
from dotenv import load_dotenv
load_dotenv()

from kirak import create_kirak_app

from src import register

app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register,
)
'''

_KIRAK_JSON_TEMPLATE: Dict[str, Any] = {
    "kirak_version": __version__,
    "version": "1.0.0",
    "title": "",
    "log_level": "INFO",
    "log_path": "logs",
    "hook_timeout_seconds": 5.0,
    "project_name": "",
    "base_url": "http://localhost:8000",

    "modules": [],

    "database": {
        "type": "mysql",
        "host": "localhost",
        "port": 3306,
        "name": "",
        "pool_min": 1,
        "pool_max": 10,
    },

    "cors": {
        "enabled": True,
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
        "origins": ["http://localhost:3000", "http://localhost:5173"],
    },

    "auth": {
        "jwt_algorithm": "HS256",
        "access_token_expire_minutes": 15,
        "refresh_token_expire_days": 14,
        "cookie_name": "",
        "cookie_domain": "",
        "social_providers": [],
    },

    "rate_limit": {
        "enabled": True,
        "default_max_requests": 100,
        "default_window_seconds": 60,
    },

    "notifications": {
        "email_from_address": None,
        "email_from_name": None,
        "email": {
            "default_provider": "ses",
            "providers": {
                "ses": {"type": "aws_ses", "aws_region": "us-east-1"},
            },
        },
    },

    "storage": {
        "default_provider": "local",
        "providers": {
            "local": {"type": "local", "upload_dir": "uploads"},
        },
        "image_allowed_types": "jpg,jpeg,png,webp,gif",
        "image_max_size": "5mb",
        "file_allowed_types": "pdf,doc,docx,xls,xlsx,csv,txt,zip",
        "file_max_size": "10mb",
    },

    "scheduler": {
        "default_provider": "db",
        "providers": {
            "db": {"type": "database"},
        },
        "poll_interval": 5,
        "concurrency": 10,
    },

    "monitoring": {
        "db_path": "var/kirak/metrics.db",
        "batch_interval_seconds": 5,
        "retention_days": 7,
        "audit_retention_days": 30,
        "sample_rate": 1.0,
        "slow_request_threshold_ms": 500,
        "max_db_size_mb": 200,
        "queue_max_size": 10000,
        "log_capture_level": "WARNING",
        "log_queue_max_size": 5000,
    },

    "ai": {
        "default_model": "openai:gpt-4o",
    },

    "payments": {
        "default_provider": "stripe",
        "providers": {
            "stripe": {"type": "stripe"},
        },
        "success_url": None,
        "cancel_url": None,
    },
}

# kirak new --database: the "database" settings that differ per engine.
_DATABASES: Dict[str, Dict[str, Any]] = {
    "mysql": {"type": "mysql", "port": 3306},
    "postgres": {"type": "postgres", "port": 5432, "user": "postgres"},
    "sqlite": {"type": "sqlite"},
}
# Settings a SQLite file database does not use.
_SERVER_ONLY_DATABASE_KEYS = ("host", "port", "user", "pool_min", "pool_max", "pool_recycle_seconds")
_SQLITE_GITIGNORE = """\
*.db
*.db-wal
*.db-shm
"""

_GITIGNORE = """\
.env
kirak.local.json
.kirak/*.tmp
__pycache__/
*.pyc
*.pyo
.venv/
venv/
dist/
build/
*.egg-info/
/var/
/logs/
"""

# Git runs the driver only in a clone that registers it (docs/reference/cli.md, makemigrations
# --merge); in any other clone it merges the file as text.
_GITATTRIBUTES = """\
migrations/models_snapshot.json merge=kirak-snapshot
"""

# models/ holds one model per file, named by the file. The sample is owner-only on every
# operation: projects copy it, so it shows the secure pattern. On create the condition makes
# Kirak fill in user_id from the token, so a client cannot create a post for someone else.
_OWNER = {"role": "user", "condition": "user_id = {user_id}"}
_ADMIN = {"role": "admin"}
_POSTS_MODEL: Dict[str, Any] = {
    "table": "posts",
    "soft_delete": True,
    "indexes": [{"columns": ["user_id"]}],
    "schema": {
        "title":   {"type": "string", "required": True},
        "content": {"type": "text"},
        "user_id": {"type": "uuid", "required": True},
    },
    "access": {
        "fetch":   [_OWNER, _ADMIN],
        "search":  [_OWNER, _ADMIN],
        "count":   [_OWNER, _ADMIN],
        "exists":  [_OWNER, _ADMIN],
        "create":  [_OWNER, _ADMIN],
        "update":  [_OWNER, _ADMIN],
        "delete":  [_OWNER, _ADMIN],
        "destroy": [_ADMIN],
        "restore": [_ADMIN],
    },
}

_ENV_EXAMPLE_HEADER = """\
# Only secrets belong in this file; every other setting is in kirak.json.
# Listed from this project's kirak.json. After enabling a module or adding a
# provider, `kirak env` shows the variables it needs.
# Fernet keys: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# KIRAK_AUTH_ENCRYPTION_KEYS: python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
"""

_DOT_ENV_HEADER = """\
# Development values generated by `kirak new`, so the app starts as it is. Never commit this
# file (.gitignore lists it), and set your own secrets in production. `kirak env` lists the
# variables the project needs; .env.example lists them with no values.
"""

_AGENTS_MD = """\
# AGENTS.md

This is a Kirak project. The Kirak runtime serves a REST API from the JSON
files below; there is no generated code. Kirak's CLI reports the facts about
this project and the installed Kirak version: ask it instead of guessing.

## Running kirak

Use the `kirak` of this project's virtual environment, so the facts match the
Kirak version the project runs on: `.venv/bin/kirak` (Windows:
`.venv\\Scripts\\kirak.exe`). Without a `.venv`: `python -m venv .venv`, then
`.venv/bin/pip install -e .`. Commands work from any directory in the project.

## Files

- `kirak.json` -- modules, database (no password), providers. Per-environment
  values go in `kirak.local.json` (not committed).
- `models/<name>.json` -- one model per file, named by the file. Kirak adds
  `id`, `created_at`, `updated_at`, `deleted_at`; do not declare them.
- `agents/<name>.json` -- AI agents (the `ai` module).
- `mcp/<name>.json` -- MCP servers giving AI agents tools (the `mcp` module).
- `src/` -- all Python (hooks, tools, routes, tasks, providers), imported as `src.x`; `main.py` runs `src.register`.
- `migrations/` -- generated SQL. Never edit an applied migration. A git conflict in its `models_snapshot.json`: `kirak db makemigrations --merge`.
- `.env` -- secrets only, never committed. Never write a secret in kirak.json.
- `.kirak/` -- JSON Schemas of the installed Kirak (`kirak schema` rewrites them).

## Facts (add --json for one JSON document)

    kirak info                          project summary
    kirak modules [NAME]                modules, or one module in full
    kirak providers MODULE [TYPE]       providers: settings, secrets, extras
    kirak env                           env variables needed, set or not (names only)
    kirak schema --print model          schema of a model file (models, manifest, agent)
    kirak db status                     migrations applied / pending
    kirak db makemigrations --dry-run   SQL the next migration would contain

JSON output: `{"kirak_version", "command", "ok", "data", "problems", "update_available"}`; exit code
0 ok, 1 problems (each has a stable `code`), 2 usage error.

The running app describes the API it serves: `GET /docs` (Markdown for agents,
e.g. `curl http://localhost:8000/docs`) and `GET /openapi.json`.

## Kirak first

- Config, models with an explicit `access` block, modules and providers, then
  hooks -- Python last. Check `kirak providers MODULE` before integration code.
- Data only through the kirak facade and `kirak.graphql()`, no own database
  connection or raw SQL. Jobs run as guest unless the task sets `run_as`; never
  fix a permission error with `as_system()`. Never change the installed Kirak.

## After every edit

1. `kirak validate --strict --code --json` and fix every error. Check a draft
   model before writing it: `kirak validate models --file <model>.json --json`.
2. After a model change: `kirak db makemigrations --dry-run --json`; name each
   `data.drops` entry to the user (`--allow-data-loss` only after a clear yes);
   then `kirak db makemigrations <name>`, `kirak db migrate` (ask if not local).
3. New secrets: add the names `kirak env` lists to `.env`; never print values.

## Deploy (`kirak deploy --json --no-input`): only when asked, never retry a refusal as is

- Do not block: `kirak login --no-wait --json`, show the user `verification_uri` and `user_code`, then `kirak login --wait --json` until `authenticated`. `kirak deploy --no-wait --json` returns `job_id`: run `kirak logs --deploy ID --json` until the state is final. A problem's `next` is the command to run.
- `data.needs` (INSTANCE_REQUIRED, DATA_LOSS_BLOCKED, STUDIO_AHEAD): show the user its `question` and `choices`, never choose yourself; run the chosen one's `run_first`, then rerun with its `flags`. DATA_LOSS_BLOCKED: name each drop; `--allow-data-loss` only after a clear yes. `DRAFT_WAITING`: uploaded, but it waits for the user in Kirak Studio. Give them `data.draft_url`; Studio deploys it once they finish. Do not retry or choose a type yourself.
- Unclaimed (`restricted`, with `python_files`): give the user `claim_url`. Tell them `kirak deploy claim-code` prints their claim code. Do not redeploy: custom Python answers 403 INSTANCE_NOT_CLAIMED until the claim. Wait for the user.
- `STUDIO_AHEAD` / `DEPLOY_AHEAD`: `git pull` (a Studio PR named is merged by the user first), redeploy; `--discard-studio-changes` only when the user says so. If Studio does not know the live version's commit, ask for it to be committed and deployed again first. `MISSING_KEYS` warning: relay the key names verbatim (Studio or `kirak env push`).

## Project doc

`KIRAK.md` is the persistent project document. Read it before starting any
work. Update it as you go -- Overview (what the app does and who uses it),
Roles (keep in sync with model `access` blocks), Models (purpose of each),
Modules (enabled Kirak modules), Design Notes (every significant decision with
why it was made and any trade-offs). Overwrite the full file on each update;
never append fragments.

## Spec (.kirak/spec.json)

`.kirak/spec.json` is the machine-readable project spec -- keep it in sync with
`KIRAK.md` whenever roles, entities, or modules change:

    app            {name, description, phase}
    roles          [{id, name, description}]
    entities       [{id, name, table, owner_role, visibility, key_fields}]
    modules        [enabled module names]
    confirmed_assumptions  [scope decisions that are in-scope]
    not_building   [features explicitly excluded from scope]

Do not write the "progress" key -- that is owned by Kirak Studio.

Plugins for coding agents: https://github.com/kirak-io/kirak-agent-kit
"""


# Claude Code and Gemini CLI do not read AGENTS.md; these load it and KIRAK.md by import.
# Gemini documents only "@./file" paths; Claude Code documents "@file".
_CLAUDE_MD = "@AGENTS.md\n@KIRAK.md\n"
_GEMINI_MD = "@./AGENTS.md\n@./KIRAK.md\n"


def agent_files() -> Dict[str, str]:
    """The coding-agent files kirak new writes at a project's root, file name -> text.

    KIRAK.md, the project doc, is not included: its text is the project's own."""
    return {"AGENTS.md": _AGENTS_MD, "CLAUDE.md": _CLAUDE_MD, "GEMINI.md": _GEMINI_MD}


def _kirak_md(project_name: str) -> str:
    return f"""\
# {project_name}

## Overview

## Roles

## Models

## Modules

## Design Notes
"""


def _spec_json(project_name: str) -> str:
    spec = {
        "version": 1,
        "status": "drafting",
        "app": {"name": project_name, "description": "", "phase": "mvp"},
        "roles": [],
        "entities": [],
        "modules": [],
        "confirmed_assumptions": [],
        "not_building": [],
        "planned_models": [],
        "planned_hooks": [],
    }
    return json.dumps(spec, indent=2) + "\n"


_VSCODE_SETTINGS: Dict[str, Any] = {
    "json.schemas": [
        {"fileMatch": ["/kirak.json"], "url": f"./{EXPORT_DIR}/{file_name('manifest')}"},
        {"fileMatch": ["/models/*.json"], "url": f"./{EXPORT_DIR}/{file_name('model')}"},
        {"fileMatch": ["/agents/*.json"], "url": f"./{EXPORT_DIR}/{file_name('agent')}"},
        {"fileMatch": ["/mcp/*.json"], "url": f"./{EXPORT_DIR}/{file_name('mcp')}"},
    ],
    # Pylance adds src/ to the import roots by default, so it would accept `from hooks import ...`,
    # which fails at run time: src is a package imported from the project root.
    "python.analysis.autoSearchPaths": False,
}

_SRC_INIT = """\
# The project's Python: hooks, agent tools, routes, scheduler tasks, custom providers.
# Add a module per area (tools.py, routes.py, tasks.py, providers.py) with its own
# register(kirak), and call it below. A module that grows can become a package
# (hooks.py -> hooks/__init__.py) without changing its imports.
from src import hooks


def register(kirak):
    \"\"\"main.py passes this to create_kirak_app(on_kirak_ready=...): it runs once Kirak is
    ready and before the routers are mounted.\"\"\"
    hooks.register(kirak)
"""

_SRC_HOOKS = """\
# Model and module hooks.


def register(kirak):
    \"\"\"Registers the hooks; called from src/__init__.py.\"\"\"
    # @kirak.on("posts").hook("after_create")
    # async def after_post_created(result):
    #     print(f"New post: {result['data']['id']}")
    #     return result  # must return
    #
    # @kirak.auth.hook("after_login")
    # async def after_login(result):
    #     return result
"""

_PYPROJECT = """\
[build-system]
requires = ["setuptools>=68.0", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.11"

dependencies = [
    "{kirak}>=1.0.0",
    "uvicorn[standard]>=0.35.0",
    "python-dotenv>=1.1.0",
]

# Not a package: without this, setuptools refuses the flat layout (src/, models/, ...).
[tool.setuptools]
packages = []
"""


# ---------------------------------------------------------------------------
# Scaffold function (called by the CLI command)
# ---------------------------------------------------------------------------

def _json(data: Dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"


def _with_schema(name: str, relative_dir: str, data: Dict[str, Any]) -> Dict[str, Any]:
    # "$schema" first, so editors and agents see it at the top.
    return {SCHEMA_KEY: f"{relative_dir}{EXPORT_DIR}/{file_name(name)}", **data}


def _env_example(root: Path) -> str:
    """The variables the scaffolded kirak.json needs: required ones set, optional ones commented."""
    variables, _ = env_requirements(root)
    lines = [_ENV_EXAMPLE_HEADER]
    for variable in variables:
        required = variable["required"]
        lines.append(f"# {variable['purpose']}" + (" (required)" if required else ""))
        lines.append(f"{'' if required else '# '}{variable['name']}=")
        lines.append("")
    return "\n".join(lines)


def _dot_env(root: Path, database: str) -> str:
    """.env for development: the required secrets generated, so the app starts with no edits.
    A server database's password is left to fill in."""
    variables, _ = env_requirements(root)
    lines = [_DOT_ENV_HEADER]
    for variable in variables:
        if not variable["required"]:
            continue
        lines.append(f"# {variable['purpose']}")
        lines.append(f"{variable['name']}={development_value(variable)}")
        lines.append("")
    if database != "sqlite":
        lines += ["# The database user's password (kirak.json \"database\" has the rest)", "DB_PASSWORD=", ""]
    return "\n".join(lines)


def _write_new(path: Path, content: str, skipped: List[Path]) -> None:
    if path.exists():
        skipped.append(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _database_block(database: str, project_name: str) -> Dict[str, Any]:
    """kirak.json "database" for the engine: a server database named after the project, or a
    SQLite file of that name next to kirak.json. '-' and '.' become '_', so CREATE DATABASE
    takes the name unquoted (my-api -> my_api)."""
    name = re.sub(r"[-.]", "_", project_name)
    block = {**_KIRAK_JSON_TEMPLATE["database"], **_DATABASES[database], "name": name}
    if database == "mysql":
        # A placeholder for a user that may read and write this database only
        block["user"] = f"{name}_app"
    if database != "sqlite":
        return block
    for key in _SERVER_ONLY_DATABASE_KEYS:
        block.pop(key, None)
    block["name"] = f"{name}.db"
    return block


def _kirak_requirement(database: str) -> str:
    """The kirak requirement with the engine's driver extra; SQLite's driver is in Python."""
    pip_extra = DATABASE_DRIVERS[database][0]
    return f"kirak[{pip_extra}]" if pip_extra else "kirak"


# PEP 508 project names: the name goes into pyproject.toml, which `pip install -e .` reads.
_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$", re.ASCII)
_PROJECT_NAME_RULE = "letters, digits, '-', '_' and '.', starting and ending with a letter or digit"

DIRECTORY_EXISTS = "directory_exists"
PROJECT_EXISTS = "project_exists"


def _echo(content: Any, err: bool = False) -> None:
    # Only names and paths are printed, never the generated .env values: no secret to mask.
    output.echo(content, Redactor(), err=err)


def _fail(problem_code: str, text: str, hint: str = "", *, code: int) -> NoReturn:
    output.echo_problems([Problem(ERROR, problem_code, text, hint=hint)], Redactor())
    raise typer.Exit(code)


def _check_project_name(project_name: str, here: bool) -> None:
    if _PROJECT_NAME_RE.match(project_name):
        return
    hint = "Pass one: kirak new <name> --here" if here else "Choose another name"
    _fail(BAD_ARGUMENT, f"'{project_name}' is not a valid project name ({_PROJECT_NAME_RULE}).", f"{hint}.",
          code=output.EXIT_USAGE)


def scaffold_project(project_name: Optional[str], directory: Optional[str] = None, here: bool = False,
                     database: str = NEW_PROJECT_DATABASE_TYPE) -> None:
    """Create a new Kirak project directory with all scaffold files.

    With here=True the project is created in the directory itself (default: cwd), named
    after it unless project_name is given; files that already exist there are kept.
    `database` (mysql, postgres or sqlite) sets kirak.json "database" and the driver extra in pyproject.toml.
    """
    if database not in _DATABASES:
        _fail(BAD_ARGUMENT, f"--database must be one of: {', '.join(_DATABASES)}.", code=output.EXIT_USAGE)
    base = Path(directory) if directory else Path.cwd()
    if here:
        root = base.resolve()
        project_name = project_name or root.name
        _check_project_name(project_name, here)
        if (root / DEFAULT_MANIFEST_FILENAME).exists():
            _fail(PROJECT_EXISTS, f"{root} already has a {DEFAULT_MANIFEST_FILENAME}.", code=output.EXIT_PROBLEMS)
    else:
        if not project_name:
            _fail(BAD_ARGUMENT, "Give a project name, or use --here to create the project in this directory.",
                  code=output.EXIT_USAGE)
        _check_project_name(project_name, here)
        root = base / project_name
        if root.exists():
            _fail(DIRECTORY_EXISTS, f"Directory '{root}' already exists.",
                  "Choose another name, or run `kirak new --here` in it to keep its files.", code=output.EXIT_PROBLEMS)

    root.mkdir(parents=True, exist_ok=True)
    skipped: List[Path] = []

    kirak_cfg = _with_schema("manifest", "./", _KIRAK_JSON_TEMPLATE)
    kirak_cfg["title"] = project_name
    kirak_cfg["project_name"] = project_name
    kirak_cfg["database"] = _database_block(database, project_name)
    (root / DEFAULT_MANIFEST_FILENAME).write_text(_json(kirak_cfg), encoding="utf-8")
    write_schemas(root)

    _write_new(root / "main.py", _MAIN_PY, skipped)
    _write_new(root / ".env.example", _env_example(root), skipped)
    _write_new(root / ".env", _dot_env(root, database), skipped)
    _write_new(root / ".gitignore", _GITIGNORE + (_SQLITE_GITIGNORE if database == "sqlite" else ""), skipped)
    _write_new(root / ".gitattributes", _GITATTRIBUTES, skipped)
    _write_new(root / "pyproject.toml", _PYPROJECT.replace("{name}", project_name).replace("{kirak}", _kirak_requirement(database)), skipped)
    for name, text in agent_files().items():
        _write_new(root / name, text, skipped)
    _write_new(root / "KIRAK.md", _kirak_md(project_name), skipped)
    _write_new(root / ".kirak" / "spec.json", _spec_json(project_name), skipped)
    _write_new(root / ".vscode" / "settings.json", _json(_VSCODE_SETTINGS), skipped)
    _write_new(root / "models" / "posts.json", _json(_with_schema("model", "../", _POSTS_MODEL)), skipped)
    _write_new(root / "src" / "__init__.py", _SRC_INIT, skipped)
    _write_new(root / "src" / "hooks.py", _SRC_HOOKS, skipped)
    (root / "migrations").mkdir(exist_ok=True)

    typer.echo("")
    typer.echo(f"  {root.name}/")
    typer.echo(f"  +-- main.py")
    typer.echo(f"  +-- kirak.json")
    typer.echo(f"  +-- .env               (generated development secrets; not committed)")
    typer.echo(f"  +-- .env.example")
    typer.echo(f"  +-- .gitignore")
    typer.echo(f"  +-- .gitattributes     (merges the migrations snapshot; see kirak db makemigrations --merge)")
    typer.echo(f"  +-- pyproject.toml")
    typer.echo(f"  +-- AGENTS.md")
    typer.echo(f"  +-- KIRAK.md           (project doc for AI coding agents)")
    typer.echo(f"  +-- CLAUDE.md, GEMINI.md (import AGENTS.md and KIRAK.md)")
    typer.echo(f"  +-- .kirak/            (JSON Schemas + spec.json)")
    typer.echo(f"  +-- .vscode/settings.json")
    typer.echo(f"  +-- models/")
    typer.echo(f"  |   +-- posts.json")
    typer.echo(f"  +-- src/               (your Python: hooks, tools, routes, tasks, providers)")
    typer.echo(f"  |   +-- __init__.py    (register(), called from main.py)")
    typer.echo(f"  |   +-- hooks.py")
    typer.echo(f"  +-- migrations/")
    for path in skipped:
        typer.echo(f"Kept existing {path.relative_to(root).as_posix()}")
    typer.echo("")
    steps = [] if here else [f"cd {project_name}"]
    steps.append(f"pip install -e .         # Kirak with the {database} driver, uvicorn, python-dotenv")
    if database != "sqlite":
        steps.append("# put the database user's password in .env as DB_PASSWORD")
        steps.append(f"# create the database on your server: CREATE DATABASE {kirak_cfg['database']['name']};")
    if database == "mysql":
        steps.append(f"# and the app user, with rights on that database only: GRANT ALL ON {kirak_cfg['database']['name']}.* TO '{kirak_cfg['database']['user']}'@'%';")
    steps.append("kirak db makemigrations  # writes the first migration")
    steps.append("kirak db migrate         # applies it to the database")
    steps.append("kirak run                # serves the API at http://127.0.0.1:8000, restarting on changes")
    _echo(output.ok(f"Created project {project_name} in {root}", "Next steps:", *(f"  {step}" for step in steps)))
