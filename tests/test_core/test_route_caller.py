# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""CALLER: a facade call in the developer's own route runs as the request's caller, with no code
(the request middleware makes every request the current one); Caller and kirak.auth.requires()
give the route the caller and refuse a missing or bad credential first. A real app started with
create_kirak_app on SQLite, real JWTs."""
import json
import sqlite3

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from kirak import Caller, user_context
from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.kirak_instance import create_kirak_app

NOTES = {
    "table": "notes",
    "id_type": "integer",
    "schema": {"owner_id": {"type": "integer"}, "body": {"type": "string", "max_length": 50}},
    "access": {"fetch": [{"role": "user", "condition": "owner_id = {user_id}"}, {"role": "system"}]},
}
PROJECTS = {
    "table": "projects",
    "id_type": "integer",
    "schema": {"tenant_id": {"type": "integer"}, "name": {"type": "string", "max_length": 50}},
    "access": {"fetch": [{"role": "user", "condition": "tenant_id = {tenant_id}"}, {"role": "admin"}]},
}
MODELS = {"notes": NOTES, "projects": PROJECTS}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "route caller", "modules": [],
        "database": {"type": "sqlite", "name": "app.db"},
    }), encoding="utf-8")
    (tmp_path / "models").mkdir()
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in MODELS.items():
        (tmp_path / "models" / f"{name}.json").write_text(json.dumps(model), encoding="utf-8")
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    db.executemany("INSERT INTO notes (owner_id, body) VALUES (?, ?)", [(7, "alice's"), (8, "bob's")])
    db.executemany("INSERT INTO projects (tenant_id, name) VALUES (?, ?)", [(5, "five"), (6, "six")])
    db.commit()
    db.close()

    async def on_kirak_ready(kirak):
        @app.get("/plain")
        async def plain():
            rows = (await kirak.fetch("notes"))["data"]
            return sorted(r["body"] for r in rows)

        @app.get("/who")
        async def who(caller: Caller):
            return {"user_id": caller.get("user_id"), "role": caller.get("role")}

        @app.get("/members")
        async def members(caller: dict = Depends(kirak.auth.requires("User"))):
            return {"user_id": caller["user_id"]}

        @app.get("/admins")
        async def admins(caller: dict = Depends(kirak.auth.requires("Admin"))):
            return {"user_id": caller["user_id"]}

        @app.get("/as/{user_id}")
        async def acting(user_id: int):
            # Inside a request the caller wins over user_context (as in Kirak's own routes).
            with user_context({"role": "user", "user_id": user_id, "token": None}):
                rows = (await kirak.fetch("notes"))["data"]
            return sorted(r["body"] for r in rows)

        @app.get("/tenant/{tenant_id}")
        async def tenant(tenant_id: int, caller: Caller):
            # The documented multi-tenant pattern: a claim added to the caller's own identity.
            with user_context({**caller, "tenant_id": tenant_id}):
                rows = (await kirak.fetch("projects"))["data"]
            return sorted(r["name"] for r in rows)

        @app.get("/escalate")
        async def escalate(caller: Caller):
            with user_context({**caller, "role": "admin"}):
                rows = (await kirak.fetch("projects"))["data"]
            return sorted(r["name"] for r in rows)

    app = create_kirak_app(models_path="./models/", on_kirak_ready=on_kirak_ready)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _as(user_id, role="user"):
    token = generate_access_token({"id": user_id, "email": f"u{user_id}@x.io", "role": role})
    return {"Authorization": f"Bearer {token}"}


def test_a_facade_call_in_an_own_route_runs_as_the_caller(client):
    assert client.get("/plain", headers=_as(7)).json() == ["alice's"]
    assert client.get("/plain", headers=_as(8)).json() == ["bob's"]  # nothing carried over


def test_without_a_credential_the_route_runs_as_guest(client):
    response = client.get("/plain")
    assert response.status_code == 403
    assert response.json()["error"] == "PERMISSION_DENIED"


def test_a_bad_credential_is_refused(client):
    bad = {"Authorization": "Bearer not-a-token"}
    assert client.get("/plain", headers=bad).status_code == 401
    assert client.get("/who", headers=bad).status_code == 401


def test_caller_gives_the_route_the_caller(client):
    assert client.get("/who", headers=_as(7)).json() == {"user_id": "7", "role": "user"}
    assert client.get("/who").json() == {"user_id": None, "role": "guest"}


def test_requires_answers_401_and_403_like_kirak_routes(client):
    missing = client.get("/members")
    assert missing.status_code == 401 and missing.json()["error"] == "MISSING_TOKEN"
    assert client.get("/members", headers=_as(7)).json() == {"user_id": "7"}
    denied = client.get("/admins", headers=_as(7))
    assert denied.status_code == 403 and denied.json()["error"] == "PERMISSION_DENIED"
    assert client.get("/admins", headers=_as(1, "admin")).json() == {"user_id": "1"}


def test_inside_a_request_the_caller_wins_over_user_context(client):
    assert client.get("/as/8", headers=_as(7)).json() == ["alice's"]


def test_a_claim_added_to_the_callers_own_identity_counts(client):
    assert client.get("/tenant/5", headers=_as(7)).json() == ["five"]
    assert client.get("/tenant/6", headers=_as(7)).json() == ["six"]


def test_another_role_set_in_a_request_is_ignored(client):
    # As admin it would see both projects; the caller (a user without tenant_id) sees none.
    assert client.get("/escalate", headers=_as(7)).json() == []


def test_with_added_claims():
    from kirak.core.context import with_added_claims

    caller = {"role": "user", "user_id": 7, "token": "t"}
    assert with_added_claims(caller, {**caller, "tenant_id": 5})["tenant_id"] == 5
    assert with_added_claims(caller, {"role": "user", "user_id": 8, "tenant_id": 5}) == caller
    assert with_added_claims(caller, {"role": "admin", "user_id": 7}) == caller
    assert with_added_claims(caller, None) == caller
    guest = {"role": "guest", "user_id": None}
    assert with_added_claims(guest, {"tenant_id": 5})["tenant_id"] == 5


def test_requires_rejects_an_unknown_level():
    from kirak.auth.caller import requires

    with pytest.raises(ValueError, match="Unknown access level"):
        requires("Owner")


def test_as_system_is_not_exported_from_kirak():
    import kirak

    assert "as_system" not in kirak.__all__ and not hasattr(kirak, "as_system")
