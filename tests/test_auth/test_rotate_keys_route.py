# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Key rotation end to end: a real app (create_kirak_app, SQLite) and POST /auth/keys/rotate, with the
scheduler (each batch a job) and without it (a task in the process)."""
import base64
import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.core import crypto
from kirak.kirak_instance import create_kirak_app

ROOT = Path(__file__).parents[2] / "kirak"
OLD, NEW = b"O" * 32, b"N" * 32
ROWS = 7
NOTES = {"table": "notes", "schema": {"body": {"type": "string", "max_length": 50}},
         "access": {"fetch": [{"role": "system"}]}}


def _keys(*keys: bytes) -> str:
    return ",".join(base64.b64encode(key).decode() for key in keys)


def _tables(scheduler: bool) -> dict:
    models = {"notes": NOTES, **json.loads((ROOT / "auth" / "auth_models.json").read_text())}
    if scheduler:
        models.update(json.loads((ROOT / "scheduler" / "scheduler_models.json").read_text()))
    return models


@pytest.fixture(params=["process", "scheduler"])
def app_setup(request, tmp_path, monkeypatch):
    scheduler = request.param == "scheduler"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    manifest = {"version": "1.0.0", "title": "rotation", "modules": ["scheduler"] if scheduler else [],
                "database": {"type": "sqlite", "name": "app.db"}}
    if scheduler:
        manifest["scheduler"] = {"default_provider": "db",
                                 "providers": {"db": {"type": "database", "poll_interval": 1}}}
    (tmp_path / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "notes.json").write_text(json.dumps(NOTES), encoding="utf-8")

    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in _tables(scheduler).items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    # Rows sealed while OLD was the only key.
    monkeypatch.setenv(crypto.KEYS_ENV, _keys(OLD))
    for n in range(1, ROWS + 1):
        user_id = f"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f{n:04x}"
        db.execute("INSERT INTO users (id, email, role) VALUES (?, ?, 'user')", (user_id, f"u{n}@x.io"))
        token = crypto.encrypt({"access_token": f"t{user_id}"}, str(user_id))
        db.execute("INSERT INTO auth_social (id, provider, uid, user_id, extra_data, key_id) VALUES (?, 'github', ?, ?, ?, ?)",
                   (f"0193b2e4-6c1a-7f3e-9d2b-5a5c6e7f{n:04x}", f"gh{n}", user_id, token, crypto.key_id_of(token)))
    db.commit()
    db.close()

    monkeypatch.setenv(crypto.KEYS_ENV, _keys(NEW, OLD))
    app = create_kirak_app(models_path="./models/")
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, tmp_path / "app.db", request.param


def _as(user_id: int, role: str) -> dict:
    token = generate_access_token({"id": user_id, "email": f"u{user_id}@x.io", "role": role})
    return {"Authorization": f"Bearer {token}"}


def _key_ids(db_path: Path) -> set:
    db = sqlite3.connect(db_path)
    try:
        return {row[0] for row in db.execute("SELECT key_id FROM auth_social")}
    finally:
        db.close()


def test_a_truncated_key_stops_startup(tmp_path, monkeypatch):
    # Refused when the app starts, not at the first encryption.
    from kirak.core.exceptions import ConfigurationError
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.setenv(crypto.KEYS_ENV, _keys(NEW)[:-5])
    (tmp_path / "kirak.json").write_text(json.dumps({"version": "1.0.0", "title": "t", "modules": [],
                                                     "database": {"type": "sqlite", "name": "app.db"}}))
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "notes.json").write_text(json.dumps(NOTES), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="entry 1"):
        app = create_kirak_app(models_path="./models/")
        with TestClient(app):
            pass


def test_a_user_cannot_rotate(app_setup):
    client, _, _ = app_setup
    assert client.post("/auth/keys/rotate", json={}, headers=_as(1, "user")).status_code == 403
    assert client.post("/auth/keys/rotate", json={}).status_code in (401, 403)


def test_bad_batch_settings_are_refused(app_setup):
    client, _, _ = app_setup
    response = client.post("/auth/keys/rotate", json={"batch_size": 5000}, headers=_as(1, "admin"))
    assert response.status_code == 400


def test_an_admin_rotates_every_row(app_setup):
    client, db_path, runs_on = app_setup
    response = client.post("/auth/keys/rotate", json={"batch_size": 3}, headers=_as(1, "admin"))
    assert response.status_code == 202, response.text
    assert response.json()["data"] == {"started": True, "runs_on": runs_on, "old_key_ids": [crypto.key_id(OLD)]}

    deadline = time.monotonic() + 30
    while _key_ids(db_path) != {crypto.key_id(NEW)}:
        assert time.monotonic() < deadline, f"rows still on old keys: {_key_ids(db_path)}"
        time.sleep(0.2)

    db = sqlite3.connect(db_path)
    rows = db.execute("SELECT user_id, extra_data FROM auth_social").fetchall()
    db.close()
    for user_id, token in rows:
        assert crypto.decrypt(token, str(user_id)) == {"access_token": f"t{user_id}"}
