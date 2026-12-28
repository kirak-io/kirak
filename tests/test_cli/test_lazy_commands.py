# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""`kirak <command>` imports only that command's module: Studio and coding agents run
`kirak validate` and `kirak catalog` in a fresh process for every check, and the deploy, db and
mcp commands (and what they import) are not needed for it. Nor is Rich, which lays out text
only (about 0.16 s to import): `--json` never loads it. Each case runs main() in a fresh
interpreter, as the kirak script does."""
import json
import subprocess
import sys

import click
import pytest

from kirak.cli.app import _COMMANDS

OTHER_COMMANDS = ("kirak.cli.commands.db", "kirak.cli.commands.deploy", "kirak.cli.commands.mcp",
                  "kirak.cli.commands.upgrade", "kirak.cli.commands.integrations", "kirak.cli.deploy")
RICH = "rich"
DATABASE = ("asyncio", "kirak.cli.runner", "kirak.core.database.factory")

PROBE = """
import contextlib, io, json, sys
sys.argv = ["kirak", *json.loads(sys.argv[1])]
from kirak.cli import main
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try:
        main()
    except SystemExit:
        pass
print(json.dumps({"out": out.getvalue(), "loaded": sorted(m for m in %r if m in sys.modules)}))
"""


def _run(args: list, cwd=None, stdin: str = "", watched: tuple = (*OTHER_COMMANDS, RICH)) -> dict:
    done = subprocess.run([sys.executable, "-c", PROBE % (watched,), json.dumps(args)], capture_output=True, text=True,
                          timeout=120, cwd=cwd, input=stdin)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_validate_imports_no_other_command(tmp_path):
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "app"}}), encoding="utf-8")
    result = _run(["validate", "--dir", str(tmp_path), "--json"])
    assert json.loads(result["out"])["command"] == "validate"
    assert result["loaded"] == []


def test_validate_checks_the_migrations_without_the_db_command(tmp_path):
    """The check for model changes without a migration: asyncio, the database drivers and the db command, which
    only `kirak db` needs, are about 0.2 s of imports."""
    (tmp_path / "models").mkdir()
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "app"}}), encoding="utf-8")
    result = _run(["validate", "--dir", str(tmp_path), "--json"], watched=(*OTHER_COMMANDS, RICH, *DATABASE))
    assert "models_not_migrated" in [p["code"] for p in json.loads(result["out"])["problems"]]
    assert result["loaded"] == []


# env registers `env push`, whose deploy client loads httpx, which imports Rich: it must load lazily.
@pytest.mark.parametrize("args", [["info"], ["env"], ["catalog"], ["modules"], ["validate", "models"]])
def test_json_never_imports_rich(tmp_path, args):
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": "app"}}), encoding="utf-8")
    result = _run([*args, "--dir", str(tmp_path), "--json"])
    assert json.loads(result["out"])["command"] == args[0]
    assert RICH not in result["loaded"]


@pytest.mark.parametrize("args", [["db", "status"], ["db", "diff", "--against", "."],
                                  ["db", "makemigrations", "--dry-run"]])
def test_db_json_never_imports_rich(tmp_path, args):
    """Studio runs `kirak db diff --json` per check; `--deployed` alone needs the Studio client (httpx loads Rich)."""
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                         encoding="utf-8")
    result = _run([*args, "--json"], cwd=tmp_path)
    assert json.loads(result["out"])["command"] == " ".join(args[:2])
    assert RICH not in result["loaded"]


def test_migration_pending_json_never_imports_rich(tmp_path):
    """A deploy target runs it on every deploy."""
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}),
                                         encoding="utf-8")
    result = _run(["migration-pending", "--project", str(tmp_path), "--json"], stdin='{"dialect": "sqlite"}')
    assert json.loads(result["out"])["command"] == "migration-pending"
    assert RICH not in result["loaded"]


def test_text_with_problems_imports_rich(tmp_path):
    """The other side of the check above: the probe does see Rich when text is laid out."""
    result = _run(["validate", "--dir", str(tmp_path / "missing")])
    assert RICH in result["loaded"]


def test_help_still_lists_every_command():
    out = _run(["--help"])["out"]
    missing = [name for name in [*_COMMANDS, "new"] if name not in out]
    assert missing == []


def test_a_command_s_own_help_works():
    # Rich colours help on GitHub Actions, which splits "--json".
    assert "--json" in click.unstyle(_run(["validate", "--help"])["out"])


# httpx and keyring load with the deploy's client, jsonschema with the first schema check: together about a second.
HEAVY = ("httpx", "keyring", "jsonschema")
FIRST_OUTPUT_PROBE = """
import io, json, sys
class Stderr(io.TextIOWrapper):
    first = None
    def write(self, text):
        if text and Stderr.first is None:  # click writes b"" to see what kind of stream it is
            Stderr.first = {"text": text, "loaded": sorted(m for m in %r if m in sys.modules)}
        return super().write(text)
sys.stderr = Stderr(io.BytesIO(), encoding="utf-8", write_through=True)
sys.argv = ["kirak", *json.loads(sys.argv[1])]
from kirak.cli import main
try:
    main()
except SystemExit:
    pass
print(json.dumps(Stderr.first))
""" % (HEAVY,)


def test_deploy_shows_its_first_step_before_the_heavy_imports(tmp_path, monkeypatch):
    # A project that does not validate: nothing is sent
    (tmp_path / "kirak.json").write_text(json.dumps({"database": {"name": 5}}), encoding="utf-8")
    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    done = subprocess.run([sys.executable, "-c", FIRST_OUTPUT_PROBE,
                           json.dumps(["deploy", "--no-input", "--dir", str(tmp_path)])],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    first = json.loads(done.stdout.strip().splitlines()[-1])

    assert first["text"].startswith("Checking your project...")
    assert first["loaded"] == []


def test_version_loads_none_of_the_heavy_modules():
    assert _run(["--version"], watched=HEAVY)["loaded"] == []
