"""A standalone auth service (create_auth_app) runs what auth needs from kirak.json's
modules: notifications for its emails and SMS, and the scheduler for the account purge and the
key rotation. Before, it loaded neither and started no background job."""
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kirak.cli.ddl import generate_create_table
from kirak.kirak_instance import create_auth_app

ROOT = Path(__file__).parents[2] / "kirak"


def _project(tmp_path, monkeypatch, modules, extra=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    manifest = {"version": "1.0.0", "title": "auth", "modules": modules,
                "database": {"type": "sqlite", "name": "app.db"}, **(extra or {})}
    (tmp_path / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    models = json.loads((ROOT / "auth" / "auth_models.json").read_text())
    if "scheduler" in modules:
        models.update(json.loads((ROOT / "scheduler" / "scheduler_models.json").read_text()))
    if "notifications" in modules:
        models.update(json.loads((ROOT / "notifications" / "notification_models.json").read_text()))
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in models.items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    db.commit()
    db.close()


def test_notifications_and_the_purge_loop(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, ["notifications"])
    app = create_auth_app()
    with TestClient(app):
        auth = app.state.kirak.auth
        assert auth.notifications is not None
        task = getattr(auth, "_purge_task", None)
        assert task is not None  # no scheduler: a loop in the process
    assert task.done()  # stopped at shutdown


def test_the_scheduler_runs_the_purge_and_the_rotation(tmp_path, monkeypatch):
    scheduler = {"scheduler": {"default_provider": "db",
                               "providers": {"db": {"type": "database", "poll_interval": 1}}}}
    _project(tmp_path, monkeypatch, ["scheduler"], scheduler)
    app = create_auth_app()
    with TestClient(app):
        kirak = app.state.kirak
        tasks = set(kirak.scheduler._registry)
        assert {"auth_account_purge", "auth_rotate_keys"} <= tasks
        assert kirak.auth.notifications is None  # not in modules: not loaded


def test_other_modules_are_not_loaded(tmp_path, monkeypatch):
    """The auth service runs auth only: a module it does not need stays off."""
    _project(tmp_path, monkeypatch, ["storage"])
    app = create_auth_app()
    with TestClient(app):
        assert "_module_storage" not in app.state.kirak.__dict__
