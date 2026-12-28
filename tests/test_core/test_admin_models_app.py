"""The admin data routes in a running app: Kirak's own tables (users, ...) are merged into the CRUD
engine, not into kirak.models (the app's models file), and the routes must see them there."""
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.utils.ids import uuid7
from kirak.kirak_instance import create_kirak_app

ROOT = Path(__file__).parents[2] / "kirak"
ADMIN_EMAIL = "admin@example.com"
ORDERS = {"orders": {"table": "orders", "schema": {"title": {"type": "string"}},
                     "access": {op: [{"role": "admin"}] for op in ("create", "fetch", "search")}}}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    (tmp_path / "models.json").write_text(json.dumps(ORDERS), encoding="utf-8")
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "admin models", "modules": [],
        "database": {"type": "sqlite", "name": "app.db"}}), encoding="utf-8")
    models = {**json.loads((ROOT / "core" / "core_models.json").read_text()),
              **json.loads((ROOT / "auth" / "auth_models.json").read_text()), **ORDERS}
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in models.items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    db.execute("INSERT INTO users (id, email, role, is_active, is_verified) VALUES (?, ?, 'admin', 1, 1)",
               (str(uuid7()), ADMIN_EMAIL))
    db.commit()
    db.close()
    return create_kirak_app(str(tmp_path / "models.json"))


def _mint(http, kirak, scopes):
    """Minted on the app's own event loop, where its database pool lives."""
    async def mint():
        with as_system():
            user = (await kirak.fetch("users", {"email": ADMIN_EMAIL}, limit=1))["data"][0]
            result = await kirak.auth.create_api_key({"user_id": user["id"], "name": "data browser",
                                                     "scopes": scopes})
        return result["data"]["api_key"]
    return http.portal.call(mint)


def _bearer(key):
    return {"Authorization": f"Bearer {key}"}


def test_a_minted_admin_models_key_reads_users(app):
    with TestClient(app) as http:
        key = _mint(http, app.state.kirak, ["admin:models"])

        listed = http.get("/admin/models", headers=_bearer(key))
        assert listed.status_code == 200
        assert "users" in [m["name"] for m in listed.json()["data"]]

        read = http.post("/admin/graphql", headers=_bearer(key),
                         json={"query": "{ users(limit: 5) { id email role } u: users_aggregate { count } }"})
        assert read.status_code == 200, read.text
        assert [u["email"] for u in read.json()["data"]["users"]] == [ADMIN_EMAIL]


def test_a_key_for_one_named_table_can_be_minted(app):
    with TestClient(app) as http:
        key = _mint(http, app.state.kirak, ["admin:models:users"])

        assert [m["name"] for m in http.get("/admin/models", headers=_bearer(key)).json()["data"]] == ["users"]


def test_the_app_models_are_not_on_the_admin_route(app):
    with TestClient(app) as http:
        key = _mint(http, app.state.kirak, ["admin:models"])

        read = http.post("/admin/graphql", headers=_bearer(key), json={"query": "{ orders { id } }"})
        assert read.status_code == 404
