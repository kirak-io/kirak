import json

import pytest

from kirak.cli.migration_diff import _load_project_models

BOM = "\ufeff"


def _write_model_file(models_dir, name, config):
    (models_dir / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")


def test_load_project_models_keys_by_filename(tmp_path, monkeypatch):
    """Each file under models/ is one model's config, unwrapped -- named by
    its filename, not a {model_name: config} wrapper. A top-level key that
    collides with another model's filename (e.g. "schema") must never be
    mistaken for a sibling model (see kirak/kirak_instance.py's _load_models,
    which the project's runtime loader mirrors)."""
    monkeypatch.chdir(tmp_path)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    _write_model_file(models_dir, "bookings", {
        "table": "bookings",
        "soft_delete": True,
        "schema": {"status": {"type": "string"}},
    })
    _write_model_file(models_dir, "properties", {
        "table": "properties",
        "schema": {"title": {"type": "string"}},
    })

    all_models = _load_project_models()

    # Built-in auth models (users, auth_tokens, ...) are always merged in
    # too -- assert on the project's own models rather than the full set.
    assert all_models["bookings"]["soft_delete"] is True
    assert all_models["bookings"]["schema"] == {"status": {"type": "string"}}
    assert all_models["properties"]["schema"] == {"title": {"type": "string"}}


def test_load_project_models_ignores_a_models_json_next_to_model_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    _write_model_file(models_dir, "bookings", {
        "table": "bookings",
        "schema": {"status": {"type": "string"}},
    })
    (models_dir / "models.json").write_text(json.dumps({"stale": {"schema": {}}}), encoding="utf-8")

    all_models = _load_project_models()

    assert "stale" not in all_models
    assert all_models["bookings"]["schema"] == {"status": {"type": "string"}}


def test_load_project_models_combined_file_in_dir(tmp_path, monkeypatch):
    """models/models.json as the only JSON file in models/ is the combined-file
    layout used by Kirak Studio and the create_kirak_app examples; it must be
    loaded, not skipped as it is alongside per-model files."""
    monkeypatch.chdir(tmp_path)
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "models.json").write_text(json.dumps({
        "bookings": {"table": "bookings", "schema": {"status": {"type": "string"}}},
        "properties": {"table": "properties", "schema": {"title": {"type": "string"}}},
    }), encoding="utf-8")

    all_models = _load_project_models()

    assert all_models["bookings"]["schema"] == {"status": {"type": "string"}}
    assert all_models["properties"]["schema"] == {"title": {"type": "string"}}


def test_load_project_models_includes_core_tables(tmp_path, monkeypatch):
    """kirak_rate_limits (core_models.json) is merged by the runtime, so migrations
    must create it too; without it the rate limiter fails open in every new project."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()

    all_models = _load_project_models()

    assert "kirak_rate_limits" in all_models
    assert "users" in all_models


def test_load_project_models_includes_every_enabled_modules_tables(tmp_path, monkeypatch):
    """Module tables come from the module specs, so a module with bundled models
    (here ai: ai_conversations) cannot be missing from migrations."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "kirak.json").write_text(json.dumps({"modules": ["ai", "scheduler"]}), encoding="utf-8")

    all_models = _load_project_models()

    assert "ai_conversations" in all_models
    assert "scheduler_jobs" in all_models
    assert "transactions" not in all_models


POSTS = {"table": "posts", "schema": {"title": {"type": "string"}}}


@pytest.mark.parametrize("layout", ["models/posts.json", "models/models.json", "models.json"])
def test_a_file_saved_with_a_utf8_bom_is_read(tmp_path, monkeypatch, layout):
    # Windows PowerShell 5.1 and some editors write a BOM; the runtime and kirak validate
    # accepted the file, kirak db crashed with "JSONDecodeError: Unexpected UTF-8 BOM".
    monkeypatch.chdir(tmp_path)
    if layout.startswith("models/"):
        (tmp_path / "models").mkdir()
    config = POSTS if layout == "models/posts.json" else {"posts": POSTS}
    (tmp_path / layout).write_text(BOM + json.dumps(config), encoding="utf-8")
    (tmp_path / "kirak.json").write_text(BOM + json.dumps({"modules": ["scheduler"]}), encoding="utf-8")

    all_models = _load_project_models()

    assert all_models["posts"]["schema"] == POSTS["schema"]
    assert "scheduler_jobs" in all_models


def test_an_empty_models_directory_does_not_hide_models_json(tmp_path, monkeypatch, capsys):
    # An empty models/ next to models.json made kirak db migrate only Kirak's own tables,
    # while the app loaded models.json and then failed every request ("Table doesn't exist").
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "models.json").write_text(json.dumps({"posts": POSTS}), encoding="utf-8")

    assert _load_project_models()["posts"]["schema"] == POSTS["schema"]
    assert capsys.readouterr().err == ""


def test_models_in_two_places_name_the_ignored_one(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    _write_model_file(tmp_path / "models", "posts", POSTS)
    (tmp_path / "models.json").write_text(json.dumps({"stale": POSTS}), encoding="utf-8")

    all_models = _load_project_models()

    assert "posts" in all_models and "stale" not in all_models
    assert "read the models in models/ and ignored models.json" in capsys.readouterr().err


def test_no_app_models_is_a_warning(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()

    assert "users" in _load_project_models()
    assert "no app models found" in capsys.readouterr().err
