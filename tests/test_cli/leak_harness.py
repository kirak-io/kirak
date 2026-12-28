# SPDX-License-Identifier: Apache-2.0
"""
Leak-test harness for the facts commands.

`secret_project()` builds a project whose .env, database URL and provider config hold
canary secret values; `run_cli()` runs a command against it and `assert_no_leak()` checks
that no canary appears in stdout or stderr. Every facts command adds its success and
error paths, in text and --json form, to tests/test_cli/test_facts_leaks.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import List

from typer.testing import CliRunner

# Each is long and random-looking so it can only appear in output by leaking.
CANARY_DB_PASSWORD = "canary-db-pw-7f3a91c2"
CANARY_JWT_SECRET = "canary-jwt-5d0e8b44a1f2c3d4e5f60718293a4b5c"
CANARY_PROVIDER_SECRET = "sk_test_canary_9b8a7c6d5e4f"
CANARY_URL_PASSWORD = "canary-redis-pw-11e2"
CANARY_PROCESS_TOKEN = "canary-process-token-e4d5"

CANARIES = [
    CANARY_DB_PASSWORD, CANARY_JWT_SECRET, CANARY_PROVIDER_SECRET,
    CANARY_URL_PASSWORD, CANARY_PROCESS_TOKEN,
]


@dataclass
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def envelope(self) -> dict:
        return json.loads(self.stdout)


def secret_project(root: Path) -> Path:
    """A Kirak project full of canary secrets. The database is unreachable on purpose."""
    (root / "models").mkdir(parents=True)
    (root / "models" / "posts.json").write_text(
        json.dumps({"table": "posts", "schema": {"title": {"type": "string"}},
                   "indexes": [{"columns": ["title"]}]}), encoding="utf-8"
    )
    (root / "kirak.json").write_text(json.dumps({
        "modules": ["payments"],
        "database": {"type": "mysql", "host": "127.0.0.1", "port": 1, "name": "leaks", "user": "app"},
        "payments": {"default_provider": "main", "providers": {"main": {"type": "stripe"}}},
    }), encoding="utf-8")
    (root / ".env").write_text("\n".join([
        f"DB_PASSWORD={CANARY_DB_PASSWORD}",
        f"KIRAK_AUTH_JWT_SECRET_KEY={CANARY_JWT_SECRET}",
        f"KIRAK_PAYMENT_MAIN_SECRET_KEY={CANARY_PROVIDER_SECRET}",
        f"KIRAK_REDIS_URL=redis://:{CANARY_URL_PASSWORD}@localhost:6379/0",
    ]) + "\n", encoding="utf-8")
    return root


def run_cli(args: List[str]) -> CliResult:
    from kirak.cli import _app
    result = CliRunner().invoke(_app, args)
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return CliResult(result.exit_code, result.stdout, result.stderr)


def first_migration():
    """A new project's first migration, written and applied."""
    for command in ("makemigrations", "migrate"):
        result = run_cli(["db", command])
        assert result.exit_code == 0, result.stdout + result.stderr


def assert_no_leak(result: CliResult) -> None:
    for canary in CANARIES:
        assert canary not in result.stdout, f"secret leaked to stdout: {canary}"
        assert canary not in result.stderr, f"secret leaked to stderr: {canary}"
