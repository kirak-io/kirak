# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""In the developer's own route, `Depends(kirak.integrations.dependency(name))` and
`kirak.integrations.client(name)` use the request's caller, with no code to set it. A real app started with
create_kirak_app on SQLite, real JWTs; the provider is a fake transport."""
import json
import sqlite3

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.integrations import store
from kirak.kirak_instance import create_kirak_app
from tests.test_integrations.test_connect_flow import GITHUB, KEY, provider  # noqa: F401  (fixture)

MODELS_FILE = "integrations_models.json"


@pytest.fixture
def client(tmp_path, monkeypatch, provider):  # noqa: F811
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.setenv("KIRAK_AUTH_ENCRYPTION_KEYS", KEY)
    monkeypatch.setenv("KIRAK_INTEGRATION_GITHUB_CLIENT_SECRET", "gh-secret")
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "route dependency", "modules": ["integrations"],
        "base_url": "https://kirak.example", "auth": {"redirect_urls": ["https://app.example/done"]},
        "database": {"type": "sqlite", "name": "app.db"},
        "integrations": {"providers": {"github": GITHUB}},
    }), encoding="utf-8")
    (tmp_path / "models").mkdir()
    notes = {"table": "notes", "schema": {"body": {"type": "string"}}, "access": {"fetch": [{"role": "user"}]}}
    (tmp_path / "models" / "notes.json").write_text(json.dumps(notes), encoding="utf-8")
    module_models = json.loads((Path(store.__file__).parent / MODELS_FILE).read_text(encoding="utf-8"))
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in module_models.items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    sealed = store.sealed({"access_token": "gho_seven", "token_type": "bearer"}, "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "github", "42", {})
    db.execute(
        "INSERT INTO integration_connections (id, integration, user_id, account_id, account_label, status, credentials,"
        " key_id, version, refresh_lease_until) VALUES ('0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001', 'github', '0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007', '42', 'octo', 'active', ?, ?, 1,"
        " '1970-01-01 00:00:00')", (sealed["credentials"], sealed["key_id"]))
    db.commit()
    db.close()
    provider.answers["/user"] = (200, {"login": "octo"})

    async def on_kirak_ready(kirak):
        @app.get("/repos-dependency")
        async def with_dependency(gh=Depends(kirak.integrations.dependency("github"))):
            return (await gh.get("/user")).json()

        @app.get("/repos-client")
        async def with_client():
            async with kirak.integrations.client("github") as gh:
                return (await gh.get("/user")).json()

    app = create_kirak_app(models_path="./models/", on_kirak_ready=on_kirak_ready)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _as(user_id, role="user"):
    token = generate_access_token({"id": user_id, "email": f"u{user_id}@x.io", "role": role})
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", ["/repos-dependency", "/repos-client"])
def test_the_request_caller_gets_their_own_connection(client, provider, path):  # noqa: F811
    response = client.get(path, headers=_as("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"))
    assert response.status_code == 200, response.text
    assert response.json() == {"login": "octo"}
    sent = next(r for r in provider.calls if r.url.path == "/user")
    assert sent.headers["authorization"] == "Bearer gho_seven"


@pytest.mark.parametrize("path", ["/repos-dependency", "/repos-client"])
def test_another_user_has_no_connection(client, path):
    response = client.get(path, headers=_as("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0008"))
    assert response.status_code == 409 and response.json()["error"] == "INTEGRATION_NOT_CONNECTED"


@pytest.mark.parametrize("path", ["/repos-dependency", "/repos-client"])
def test_a_guest_has_no_user(client, path):
    response = client.get(path)
    assert response.status_code == 400 and response.json()["error"] == "INTEGRATION_USER_REQUIRED"
