# SPDX-License-Identifier: Apache-2.0
"""kirak mcp oauth-client add: an OAuth client in the project's database."""
import json
import sqlite3
from pathlib import Path

import pytest

from kirak.cli import output
from kirak.cli.ddl import generate_create_table
from tests.test_cli.leak_harness import run_cli

ROOT = Path(__file__).parents[2] / "kirak"
REDIRECT = "https://client.example.net/callback"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kirak.json").write_text(json.dumps({
        "modules": ["mcp"], "database": {"type": "sqlite", "name": "app.db"}}), encoding="utf-8")
    (tmp_path / "models").mkdir()
    model = json.loads((ROOT / "auth" / "auth_models.json").read_text())["auth_oauth_clients"]
    db = sqlite3.connect(tmp_path / "app.db")
    for statement in generate_create_table("auth_oauth_clients", model, "sqlite").split(";\n"):
        if statement.strip():
            db.execute(statement)
    db.commit()
    db.close()
    return tmp_path


def _add(*args):
    result = run_cli(["mcp", "oauth-client", "add", *args, "--json"])
    return result, json.loads(result.stdout)


def test_the_client_is_stored_as_added_by_an_admin(project):
    result, envelope = _add("Claude", "--redirect-uri", REDIRECT, "--redirect-uri", "http://localhost/cb",
                            "--uri", "https://claude.ai")
    assert result.exit_code == output.EXIT_OK, result.stdout
    db = sqlite3.connect(project / "app.db")
    row = db.execute("SELECT id, name, uri, redirect_uris, registered_by FROM auth_oauth_clients").fetchone()
    db.close()
    assert row[0] == envelope["data"]["client_id"] and row[1:3] == ("Claude", "https://claude.ai")
    assert json.loads(row[3]) == [REDIRECT, "http://localhost/cb"] and row[4] == "admin"


@pytest.mark.parametrize("args", [
    ("Claude", "--redirect-uri", "http://evil.example/cb"), (" ", "--redirect-uri", REDIRECT),
    ("Claude", "--redirect-uri", REDIRECT, "--uri", "http://claude.ai"),
])
def test_values_that_cannot_be_used(project, args):
    result, envelope = _add(*args)
    assert result.exit_code != output.EXIT_OK
    assert "oauth_client_invalid" in json.dumps(envelope)
