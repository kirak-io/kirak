import json

import pytest

from kirak.kirak_instance import Kirak


def _write_model_file(models_dir, name, config):
    (models_dir / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")


def test_load_models_from_directory_keys_by_filename(tmp_path):
    """Each file under models/ is one model's config, unwrapped -- named by
    its filename, not a {model_name: config} wrapper. A top-level key that
    collides with another model's filename (e.g. "schema") must never be
    mistaken for a sibling model."""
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

    models = Kirak._load_models(None, str(models_dir))

    assert set(models.keys()) == {"bookings", "properties"}
    assert models["bookings"]["soft_delete"] is True
    assert models["bookings"]["schema"] == {"status": {"type": "string"}}
    assert models["properties"]["schema"] == {"title": {"type": "string"}}


def test_load_models_from_directory_ignores_a_models_json_next_to_model_files(tmp_path):
    """A models/models.json (a whole models file) is ignored once per-model
    files are present -- it is not itself a model named "models"."""
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    _write_model_file(models_dir, "bookings", {
        "table": "bookings",
        "schema": {"status": {"type": "string"}},
    })
    (models_dir / "models.json").write_text(json.dumps({"stale": {"schema": {}}}), encoding="utf-8")

    models = Kirak._load_models(None, str(models_dir))

    assert set(models.keys()) == {"bookings"}


def test_load_models_single_file_stays_wrapped(tmp_path):
    """A single models.json (not a directory) is still {model_name: config}."""
    models_file = tmp_path / "models.json"
    models_file.write_text(json.dumps({
        "posts": {"table": "posts", "schema": {"title": {"type": "string"}}},
    }), encoding="utf-8")

    models = Kirak._load_models(None, str(models_file))

    assert set(models.keys()) == {"posts"}


def test_an_empty_models_directory_is_zero_models(tmp_path):
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    assert Kirak._load_models(None, str(models_dir)) == {}


def test_a_missing_models_directory_is_zero_models(tmp_path):
    # An empty models/ is not in git or in a deploy bundle, so the folder is often just absent
    assert Kirak._load_models(None, str(tmp_path / "models")) == {}


def test_a_missing_models_file_is_still_an_error(tmp_path):
    # A mistyped file path is a mistake, not an app that has no models
    with pytest.raises(FileNotFoundError):
        Kirak._load_models(None, str(tmp_path / "models.json"))
