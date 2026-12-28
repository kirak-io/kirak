# SPDX-License-Identifier: Apache-2.0
"""A running Kirak app on SQLite with MCP servers and mcp.oauth on, for the OAuth tests."""
import base64
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import bcrypt
from cryptography.fernet import Fernet

from kirak.cli.ddl import generate_create_table
from kirak.core.utils.ids import uuid7

ROOT = Path(__file__).parents[2] / "kirak"
BASE_URL = "https://app.example.com"
PASSWORD = "Correct-Horse-9-Battery"
ALICE, BOB = "alice@example.com", "bob@example.com"
REDIRECT = "https://client.example.net/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
ORDERS = {"table": "orders", "schema": {"title": {"type": "string"}},
          "access": {op: [{"role": "user"}, {"role": "admin"}] for op in ("create", "fetch")}}
SERVERS = (
    {"name": "support", "description": "Order lookups", "tools": {"orders_fetch": {"operation": "orders.fetch"}}},
    {"name": "admin_desk", "description": "Admin tools", "access": "Admin",
     "tools": {"orders_fetch": {"operation": "orders.fetch"}}},
)


def build_app(tmp_path, monkeypatch, oauth=None, servers=SERVERS, **manifest):
    from kirak.kirak_instance import create_kirak_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    (tmp_path / "models.json").write_text(json.dumps({"orders": ORDERS}), encoding="utf-8")
    (tmp_path / "mcp").mkdir(exist_ok=True)
    for server in servers:
        (tmp_path / "mcp" / f"{server['name']}.json").write_text(json.dumps(server), encoding="utf-8")
    config = {
        "base_url": BASE_URL, "modules": ["mcp"], "database": {"type": "sqlite", "name": "app.db"},
        "mcp": {"oauth": {"enabled": True, **(oauth or {})}}, **manifest,
    }
    (tmp_path / "kirak.json").write_text(json.dumps(config), encoding="utf-8")
    models = {**json.loads((ROOT / "core" / "core_models.json").read_text()),
              **json.loads((ROOT / "auth" / "auth_models.json").read_text()), "orders": ORDERS}
    hashed = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(4)).decode()
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in models.items():
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    for email in (ALICE, BOB):
        db.execute("INSERT INTO users (id, email, password, role, is_active, is_verified) "
                   "VALUES (?, ?, ?, 'user', 1, 1)", (str(uuid7()), email, hashed))
    db.commit()
    db.close()
    return create_kirak_app(str(tmp_path / "models.json"))


def sql(tmp_path, statement, *params):
    db = sqlite3.connect(tmp_path / "app.db")
    try:
        rows = db.execute(statement, params).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


class Flow:
    """One client and one person, step by step."""

    def __init__(self, http, server="support"):
        self.http = http
        self.use_server(server)
        self.client_id = None

    def use_server(self, name):
        self.server = name
        self.resource = f"{BASE_URL}/mcp/{name}/"

    def register(self, **metadata):
        return self.http.post("/oauth/register",
                              json={"client_name": "Helper", "redirect_uris": [REDIRECT], **metadata})

    def authorize(self, **changes):
        if self.client_id is None:
            self.client_id = self.register().json()["client_id"]
        query = {"response_type": "code", "client_id": self.client_id, "redirect_uri": REDIRECT, "state": "s t",
                 "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": self.resource, **changes}
        return self.http.get("/oauth/authorize", params={k: v for k, v in query.items() if v is not None},
                             follow_redirects=False)

    def request_id(self, **changes):
        answer = self.authorize(**changes)
        assert answer.status_code == 302, answer.text
        return params_of(answer.headers["location"])["oauth_request"]

    def login(self, email=ALICE):
        answer = self.http.post("/auth/login", json={"email": email, "password": PASSWORD})
        assert answer.status_code == 200, answer.text
        return answer.json()["data"]

    def decide(self, request_id, approve=True, token=None):
        token = token or self.login()["accessToken"]
        return self.http.post("/oauth/authorize/decision", json={"oauth_request": request_id, "approve": approve},
                              headers=bearer(token))

    def code(self, token=None, **changes):
        answer = self.decide(self.request_id(**changes), token=token)
        assert answer.status_code == 200, answer.text
        return params_of(answer.json()["data"]["redirect"])["code"]

    def exchange(self, code, **changes):
        form = {"grant_type": "authorization_code", "code": code, "client_id": self.client_id,
                "redirect_uri": REDIRECT, "code_verifier": VERIFIER, "resource": self.resource, **changes}
        return self.http.post("/oauth/token", data={k: v for k, v in form.items() if v is not None})

    def connect(self, token=None):
        answer = self.exchange(self.code(token=token))
        assert answer.status_code == 200, answer.text
        return answer.json()

    def refresh(self, refresh_token, **changes):
        return self.http.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                                    "client_id": self.client_id, **changes})

    def call(self, access_token, server=None, method="tools/list", params=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params else {})}
        return self.http.post(f"/mcp/{server or self.server}/", json=body, headers={
            "accept": "application/json, text/event-stream", **bearer(access_token)})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def params_of(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def challenge_params(answer):
    return dict(re.findall(r'(\w+)="([^"]*)"', answer.headers["www-authenticate"]))
