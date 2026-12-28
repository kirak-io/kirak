# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""`kirak upgrade` and `kirak upgrade check`: kirak_version, upgrade steps, dry run and --apply."""
import json

import pytest
from typer.testing import CliRunner

from kirak.__version__ import __version__
from kirak.cli import _app
from kirak.core.builtin_models import load_builtin_models
from kirak.core.utils.ids import with_id_types
from kirak.upgrade import (
    STATUS_BEHIND,
    STATUS_CURRENT,
    UpgradeStep,
    needs_human,
    parse_version,
    plan_upgrade,
)

runner = CliRunner()


@pytest.fixture
def project(tmp_path):
    result = runner.invoke(_app, ["new", "demo", "--dir", str(tmp_path), "--database", "sqlite"])
    assert result.exit_code == 0, result.output
    return tmp_path / "demo"


def _manifest(project):
    return json.loads((project / "kirak.json").read_text(encoding="utf-8"))


def _set_manifest(project, **values):
    data = _manifest(project)
    for key, value in values.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    (project / "kirak.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _invoke(project, *args):
    result = runner.invoke(_app, ["upgrade", *args, "--json", "--dir", str(project)])
    return result.exit_code, json.loads(result.stdout)


def _codes(envelope):
    return [p["code"] for p in envelope["problems"]]


def _rename_log_dir(files):
    manifest = files.manifest()
    if "log_dir" in manifest:
        manifest["log_path"] = manifest.pop("log_dir")
    return []


def _flag_hooks(files):
    return [needs_human("hooks: on_old_event is now on_new_event", file) for file, source in files.python_files()
            if "on_old_event" in source]


RENAME = UpgradeStep("1.0.0", "rename-log-dir", "kirak.json: log_dir is now log_path", _rename_log_dir)


def test_parse_version():
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("10.0.12") == (10, 0, 12)
    for bad in ("1.2", "1.2.3rc1", "v1.2.3", 1, None):
        assert parse_version(bad) is None


def test_new_project_records_the_installed_kirak(project):
    assert _manifest(project)["kirak_version"] == __version__


def test_check_on_a_current_project_changes_nothing(project):
    code, envelope = _invoke(project, "check")
    assert code == 0 and envelope["ok"] is True
    data = envelope["data"]
    assert data["status"] == STATUS_CURRENT
    assert data["steps"] == [] and data["changes"] == []
    assert data["builtin_tables"] is None  # no migrations snapshot yet


def test_upgrade_on_a_current_project_writes_nothing(project):
    before = (project / "kirak.json").read_text(encoding="utf-8")
    code, envelope = _invoke(project, "--apply")
    assert code == 0 and envelope["data"]["written"] == []
    assert (project / "kirak.json").read_text(encoding="utf-8") == before


def test_behind_dry_run_shows_the_version_bump_and_writes_nothing(project):
    _set_manifest(project, kirak_version="0.9.0")
    code, envelope = _invoke(project)
    assert code == 0
    data = envelope["data"]
    assert data["status"] == STATUS_BEHIND and data["project_kirak_version"] == "0.9.0"
    assert [c["file"] for c in data["changes"]] == ["kirak.json"]
    assert f'+  "kirak_version": "{__version__}"' in data["changes"][0]["diff"]
    assert data["written"] == []
    assert _manifest(project)["kirak_version"] == "0.9.0"


def test_apply_writes_the_installed_version(project):
    _set_manifest(project, kirak_version="0.9.0")
    code, envelope = _invoke(project, "--apply")
    assert code == 0 and envelope["data"]["written"] == ["kirak.json"]
    assert _manifest(project)["kirak_version"] == __version__
    code, envelope = _invoke(project, "check")
    assert envelope["data"]["status"] == STATUS_CURRENT and envelope["data"]["changes"] == []


def test_missing_version_is_a_warning_and_apply_sets_it(project):
    _set_manifest(project, kirak_version=None)
    code, envelope = _invoke(project, "check")
    assert code == 0 and "kirak_version_missing" in _codes(envelope)
    code, envelope = _invoke(project, "--apply")
    assert code == 0 and _manifest(project)["kirak_version"] == __version__


def test_invalid_version_is_an_error(project):
    _set_manifest(project, kirak_version="latest")
    code, envelope = _invoke(project, "check")
    assert code == 1 and _codes(envelope) == ["kirak_version_invalid"]


def test_project_newer_than_kirak_is_refused(project):
    _set_manifest(project, kirak_version="99.0.0")
    code, envelope = _invoke(project, "--apply")
    assert code == 1 and _codes(envelope) == ["kirak_version_ahead"]
    assert envelope["data"]["written"] == []
    assert _manifest(project)["kirak_version"] == "99.0.0"


def test_steps_run_for_releases_after_the_project_up_to_installed(project):
    ran = []

    def step(version):
        return UpgradeStep(version, f"s-{version}", "", lambda files: ran.append(version) or [])

    _set_manifest(project, kirak_version="1.1.0")
    steps = [step("1.3.0"), step("1.1.0"), step("1.2.0"), step("1.4.0"), step("1.0.0")]
    plan = plan_upgrade(project, installed="1.3.0", steps=steps)
    assert ran == ["1.2.0", "1.3.0"]
    assert [s.id for s in plan.steps] == ["s-1.2.0", "s-1.3.0"]


def test_a_step_edits_json_and_apply_writes_it_canonically(project, monkeypatch):
    _set_manifest(project, kirak_version="0.9.0", log_path=None, log_dir="var/logs")
    monkeypatch.setattr("kirak.upgrade.steps.STEPS", (RENAME,))
    code, envelope = _invoke(project, "--apply")
    assert code == 0, envelope
    manifest = _manifest(project)
    assert manifest["log_path"] == "var/logs" and "log_dir" not in manifest
    assert manifest["kirak_version"] == __version__
    text = (project / "kirak.json").read_text(encoding="utf-8")
    assert text == json.dumps(manifest, indent=2) + "\n"


def test_a_step_that_already_ran_changes_nothing(project, monkeypatch):
    _set_manifest(project, kirak_version="0.9.0")
    monkeypatch.setattr("kirak.upgrade.steps.STEPS", (RENAME,))
    _invoke(project, "--apply")
    _set_manifest(project, kirak_version="0.9.0")
    plan = plan_upgrade(project)
    assert plan.files.changed() == ["kirak.json"]  # the version bump only
    assert "log_dir" not in plan.files.manifest()


def test_check_validates_the_files_as_they_are_after_the_upgrade(project, monkeypatch):
    _set_manifest(project, kirak_version="0.9.0", log_path=None, log_dir="var/logs")
    _, before = _invoke(project, "check")  # no steps: log_dir is an unknown key
    assert before["ok"] is False
    monkeypatch.setattr("kirak.upgrade.steps.STEPS", (RENAME,))
    code, after = _invoke(project, "check")
    assert code == 0 and after["ok"] is True, after["problems"]
    assert "log_dir" in _manifest(project)  # check writes nothing


def test_a_step_edits_models(project, monkeypatch):
    def rename_field(files):
        for _, _, config in files.models():
            schema = config.get("schema", {})
            if "old_title" in schema:
                schema["title"] = schema.pop("old_title")
        return []

    _set_manifest(project, kirak_version="0.9.0")
    files = sorted((project / "models").glob("*.json"))
    model_path = files[0]
    model = json.loads(model_path.read_text(encoding="utf-8"))
    model["schema"]["old_title"] = {"type": "string"}
    model_path.write_text(json.dumps(model, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr("kirak.upgrade.steps.STEPS", (UpgradeStep("1.0.0", "rename", "", rename_field),))
    code, envelope = _invoke(project, "--apply")
    assert code == 0
    assert f"models/{model_path.name}" in envelope["data"]["written"]
    written = json.loads(model_path.read_text(encoding="utf-8"))
    assert "old_title" not in written["schema"] and written["schema"]["title"] == {"type": "string"}


def test_python_is_reported_for_a_person_never_rewritten(project, monkeypatch):
    hook = project / "hooks" / "legacy.py"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("def on_old_event(ctx):\n    return ctx\n", encoding="utf-8")
    _set_manifest(project, kirak_version="0.9.0")
    monkeypatch.setattr("kirak.upgrade.steps.STEPS", (UpgradeStep("1.0.0", "hooks", "", _flag_hooks),))
    code, envelope = _invoke(project, "--apply")
    assert code == 0
    flagged = [p for p in envelope["problems"] if p["code"] == "upgrade_needs_human"]
    assert [p["file"] for p in flagged] == ["hooks/legacy.py"]
    assert hook.read_text(encoding="utf-8") == "def on_old_event(ctx):\n    return ctx\n"


def test_unreadable_json_stops_the_upgrade(project):
    _set_manifest(project, kirak_version="0.9.0")
    (project / "agents").mkdir(exist_ok=True)
    (project / "agents" / "broken.json").write_text("{not json", encoding="utf-8")
    code, envelope = _invoke(project, "--apply")
    assert code == 1 and "upgrade_file_unreadable" in _codes(envelope)
    assert _manifest(project)["kirak_version"] == "0.9.0"


def test_check_reports_kirak_tables_missing_from_the_snapshot(project):
    builtin = load_builtin_models([], {})
    name = sorted(builtin)[0]
    snapshot = with_id_types({n: c for n, c in builtin.items() if n != name})
    changed = sorted(builtin)[1]
    snapshot[changed] = {**builtin[changed], "soft_delete": not builtin[changed].get("soft_delete", False)}
    (project / "migrations").mkdir(exist_ok=True)
    (project / "migrations" / "models_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    code, envelope = _invoke(project, "check")
    assert code == 0
    assert envelope["data"]["builtin_tables"] == {"added": [name], "changed": [changed]}


def test_check_reports_stale_exported_schemas(project):
    path = project / ".kirak" / "manifest.schema.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["x-kirak-version"] = "0.0.1"
    path.write_text(json.dumps(data), encoding="utf-8")
    code, envelope = _invoke(project, "check")
    assert code == 0
    assert envelope["data"]["schemas_stale"] == [".kirak/manifest.schema.json"]
    assert "schemas_stale" in _codes(envelope)


def test_text_output(project):
    _set_manifest(project, kirak_version="0.9.0")
    result = runner.invoke(_app, ["upgrade", "--dir", str(project)])
    assert result.exit_code == 0
    assert "(behind)" in result.stdout and "Dry run: nothing written" in result.stdout
    result = runner.invoke(_app, ["upgrade", "check", "--dir", str(project)])
    assert result.exit_code == 0 and "Files kirak upgrade --apply changes: kirak.json" in result.stdout


def test_the_outcome_has_its_label(project):
    """The last line said what happened without the `ok`/`hint` label the other commands use."""
    _set_manifest(project, kirak_version="0.9.0")
    dry = runner.invoke(_app, ["upgrade", "--dir", str(project)])
    assert "hint   Dry run: nothing written.\n       Run `kirak upgrade --apply` to write these changes." in dry.stdout

    applied = runner.invoke(_app, ["upgrade", "--apply", "--dir", str(project)])
    assert applied.exit_code == 0, applied.output
    assert "ok     Written: kirak.json.\n       Next: `kirak validate`, then `kirak db makemigrations` if Kirak's" \
           in applied.stdout
