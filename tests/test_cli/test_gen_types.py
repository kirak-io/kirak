# SPDX-License-Identifier: Apache-2.0
"""`kirak gen types`: the command, on a project in a folder."""
import json
import shutil
import subprocess

import pytest
from typer.testing import CliRunner

from kirak.cli.app import full_app

POSTS = {"table": "posts", "schema": {"title": {"type": "string", "required": True}},
         "access": {"fetch": [{"role": "guest"}]}}

TSC = shutil.which("tsc")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "app"
    (root / "models").mkdir(parents=True)
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}}), encoding="utf-8")
    _write_model(root, POSTS)
    return root


def _write_model(root, model):
    (root / "models" / "posts.json").write_text(json.dumps(model), encoding="utf-8")


def _run(root, *args):
    return CliRunner().invoke(full_app(), ["gen", "types", "--dir", str(root), *args])


def test_it_writes_the_file_and_nothing_else(project, tmp_path):
    out = tmp_path / "web" / "src" / "kirak.gen.d.ts"
    before = sorted(p.name for p in project.rglob("*"))
    result = _run(project, "--out", str(out))
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("ok     Wrote ")
    text = out.read_bytes()
    assert b'"posts.fetch"' in text and b"\r" not in text
    assert sorted(p.name for p in project.rglob("*")) == before


def test_check_passes_until_a_model_changes(project, tmp_path):
    out = tmp_path / "kirak.gen.d.ts"
    args = ("--out", str(out), "--check")
    missing = _run(project, *args)
    assert missing.exit_code == 1 and "does not exist" in missing.stderr
    assert not out.exists()

    _run(project, "--out", str(out))
    # git may check the file out with Windows line endings
    out.write_bytes(out.read_bytes().replace(b"\n", b"\r\n"))
    assert _run(project, *args).exit_code == 0

    _write_model(project, {**POSTS, "schema": {**POSTS["schema"], "body": {"type": "text"}}})
    before = out.read_bytes()
    stale = _run(project, *args, "--json")
    assert stale.exit_code == 1
    answer = json.loads(stale.stdout)
    assert [p["code"] for p in answer["problems"]] == ["types_stale"]
    assert answer["data"]["up_to_date"] is False and out.read_bytes() == before


def test_without_out_it_prints_the_same_types(project, tmp_path):
    out = tmp_path / "kirak.gen.d.ts"
    _run(project, "--out", str(out))
    printed = _run(project)
    assert printed.exit_code == 0
    assert printed.stdout == out.read_text(encoding="utf-8")


def test_no_secret_or_setting_is_in_the_types(project, monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "process-secret-value-of-32-characters")
    (project / ".env").write_text("DB_PASSWORD=dotenv-secret-value\n", encoding="utf-8")
    text = json.loads(_run(project, "--json").stdout)["data"]["content"]
    assert "KirakSchema" in text
    for value in ("process-secret-value", "dotenv-secret-value", "app.db", "***"):
        assert value not in text


@pytest.mark.parametrize("args", [("--check",), ("--lang", "cobol")])
def test_bad_arguments(project, args):
    result = _run(project, *args, "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["problems"][0]["code"] == "bad_argument"


def test_outside_a_project(tmp_path):
    result = _run(tmp_path, "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["problems"][0]["code"] == "not_a_project"


def test_an_invalid_project_is_a_problem_not_a_traceback(project, tmp_path):
    out = tmp_path / "kirak.gen.d.ts"
    out.write_text("the last good file", encoding="utf-8")
    (project / "kirak.json").write_text(json.dumps({"database": {"name": "app"}, "modules": ["no_such_module"]}),
                                        encoding="utf-8")
    result = _run(project, "--out", str(out), "--json")
    problem = json.loads(result.stdout)["problems"][0]
    assert result.exit_code == 1
    assert problem["code"] == "command_failed" and "no_such_module" in problem["message"]
    assert problem["next"] == "kirak validate"
    assert out.read_text(encoding="utf-8") == "the last good file"


ROUTES = """
from fastapi import APIRouter
raise RuntimeError("the project's code must not run")

def register(kirak):
    router = APIRouter(prefix="/reports")

    @router.get("/daily")
    async def daily(day: str): ...

    kirak.app.include_router(router)
"""


def test_module_and_custom_routes_are_typed(project, tmp_path):
    (project / "kirak.json").write_text(json.dumps({
        "database": {"type": "sqlite", "name": "app.db"}, "modules": ["storage", "notifications", "scheduler"],
        "storage": {"default_provider": "disk", "providers": {"disk": {"type": "local"}}},
        "scheduler": {"default_provider": "db", "providers": {"db": {"type": "database"}}},
    }), encoding="utf-8")
    (project / "reports.py").write_text(ROUTES, encoding="utf-8")
    out = tmp_path / "kirak.gen.ts"
    result = _run(project, "--out", str(out))
    assert result.exit_code == 0, result.output
    text = out.read_text(encoding="utf-8")
    for name in ("auth.login", "storage.list", "notifications.inbox", "auth.mfa.methods.{method_id}", "reports.daily"):
        assert f'"{name}"' in text, name
    # uploads, pages, and the routes of operators
    for name in ("storage.upload", "auth.forgot-password", "scheduler.", "admin."):
        assert f'"{name}' not in text, name
    assert _run(project, "--out", str(out), "--check").exit_code == 0
    if TSC:
        done = subprocess.run([TSC, "--strict", "--noEmit", str(out)], capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout


def test_no_register(project):
    assert 'declare module "kirak"' in _run(project).stdout
    assert 'declare module "kirak"' not in _run(project, "--no-register").stdout


def _name_file(root, **sdk):
    (root / "kirak.json").write_text(json.dumps({"database": {"type": "sqlite", "name": "app.db"}, "sdk": sdk}),
                                     encoding="utf-8")


def test_the_file_named_in_kirak_json(project, tmp_path, monkeypatch):
    _name_file(project, types="../web/kirak.gen.d.ts", register=False)
    out = tmp_path / "web" / "kirak.gen.d.ts"
    monkeypatch.chdir(project / "models")  # the path is relative to the project, not to this folder
    assert _run(project, "--check").exit_code == 1
    result = _run(project)
    assert result.exit_code == 0 and "Wrote ../web/kirak.gen.d.ts" in result.stdout
    assert 'declare module "kirak"' not in out.read_text(encoding="utf-8")
    assert _run(project, "--check").exit_code == 0
    # --out names another file, with the command's own defaults
    other = tmp_path / "other.d.ts"
    _run(project, "--out", str(other))
    assert 'declare module "kirak"' in other.read_text(encoding="utf-8")


def test_a_file_the_developer_wrote_is_not_replaced(project, tmp_path):
    _name_file(project, types="../api.ts")
    (tmp_path / "api.ts").write_text("export const mine = 1;\n", encoding="utf-8")
    result = _run(project, "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["problems"][0]["code"] == "bad_argument"
    assert (tmp_path / "api.ts").read_text(encoding="utf-8") == "export const mine = 1;\n"


def test_only_a_typescript_file_can_be_named(project, tmp_path):
    _name_file(project, types="../package.json")
    assert _run(project).exit_code == 1
    assert not (tmp_path / "package.json").exists()
