# SPDX-License-Identifier: Apache-2.0
"""`kirak run` keeps the types file named in kirak.json up to date."""
import json
import time

import pytest
import uvicorn

from kirak.cli import types_refresh
from tests.test_cli.leak_harness import run_cli

TIMEOUT_SECONDS = 60


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _model(*fields):
    return {"table": "posts", "schema": {name: {"type": "string"} for name in fields},
            "access": {"fetch": [{"role": "guest"}]}}


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "app"
    (root / "models").mkdir(parents=True)
    (tmp_path / "web").mkdir()
    (root / "main.py").write_text("app = None\n", encoding="utf-8")
    _write(root / "kirak.json", {"database": {"type": "sqlite", "name": "app.db"}, "sdk": {"types": "../web/api.gen.ts"}})
    _write(root / "models" / "posts.json", _model("title"))
    return root


@pytest.fixture
def out(tmp_path):
    return tmp_path / "web" / "api.gen.ts"


def _wait(condition):
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def test_a_saved_model_updates_the_file(project, out, monkeypatch, capfd):
    monkeypatch.setattr(types_refresh, "POLL_SECONDS", 0.1)
    model = project / "models" / "posts.json"
    warnings = []

    def warned():
        warnings.append(capfd.readouterr().err)
        return "The types were not refreshed" in "".join(warnings)

    stop = types_refresh.start(project)
    try:
        _wait(lambda: out.exists() and "title" in out.read_text(encoding="utf-8"))
        good = out.read_bytes()
        model.write_text("{ not json", encoding="utf-8")
        _wait(warned)
        assert out.read_bytes() == good
        _write(model, _model("title", "subtitle"))
        _wait(lambda: "subtitle" in out.read_text(encoding="utf-8"))
    finally:
        stop.set()


def test_the_folder_is_not_created(project, out):
    out.parent.rmdir()
    written, problem = types_refresh._refresh(project)
    assert written is None and "does not exist" in problem
    assert not out.parent.exists()


def test_a_python_file_an_agent_and_a_model_are_watched(project):
    seen = [types_refresh._signature(project)]
    (project / "agents").mkdir()
    for path in (project / "routes.py", project / "agents" / "helper.json", project / "models" / "tags.json"):
        path.write_text("{}", encoding="utf-8")
        seen.append(types_refresh._signature(project))
    (project / "models" / "tags.json").unlink()
    seen.append(types_refresh._signature(project))
    assert all(before != after for before, after in zip(seen, seen[1:], strict=False))


def test_without_the_key_nothing_is_started(project):
    _write(project / "kirak.json", {})
    assert types_refresh.start(project) is None


@pytest.mark.parametrize("options, started", [((), 1), (("--no-reload",), 0), (("--workers", "2"), 0)])
def test_only_while_developing(project, monkeypatch, options, started):
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)
    monkeypatch.setattr(types_refresh, "start", calls.append)
    monkeypatch.chdir(project)
    result = run_cli(["run", *options])
    assert result.exit_code == 0, result.stderr
    assert len(calls) == started
