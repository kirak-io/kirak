"""A real Kirak app with the mcp module mounted, without a database, and an MCP client that
talks to it in-process over Streamable HTTP (the SDK's own client)."""
import json
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ORDERS = {
    "table": "orders",
    "soft_delete": True,
    "schema": {
        "email": {"type": "string", "searchable": True},
        "total": {"type": "integer"},
        "status": {"type": "string", "enum": ["open", "paid"]},
    },
    "access": {"fetch": [{"role": "user"}], "create": [{"role": "user"}]},
}
SUPPORT = {
    "name": "support",
    "description": "Order lookups for the support team",
    "instructions": "Look up the order first.",
    "access": "Guest",
    "tools": {
        "orders_fetch": {"operation": "orders.fetch"},
        "orders_create": {"operation": "orders.create", "requires_confirmation": True},
        "wipe_orders": {"operation": "orders.destroy"},
        "auth_list_api_keys": {"operation": "auth.list_api_keys"},
    },
}
USER = {"role": "user", "user_id": 7}
ADMIN = {"role": "admin", "user_id": 1}


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    """await make_app(servers=[...], manifest=..., models=...) -> (kirak, app). cwd is the project."""
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "eUpzcZtlXf8i2g3a1a8Wz0dE0rZmX9aY6mQJkq9w1YU=")
    monkeypatch.chdir(tmp_path)

    async def build(servers=(SUPPORT,), manifest: Optional[Dict[str, Any]] = None,
              models: Optional[Dict[str, Any]] = None, modules=("mcp",), setup=None):
        from fastapi import FastAPI
        from kirak.kirak_instance import Kirak

        (tmp_path / "models").mkdir(exist_ok=True)
        for name, config in (models or {"orders": ORDERS}).items():
            (tmp_path / "models" / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")
        (tmp_path / "kirak.json").write_text(
            json.dumps(manifest or {"database": {"name": "x"}, "modules": list(modules)}), encoding="utf-8")
        (tmp_path / "mcp").mkdir(exist_ok=True)
        for i, server in enumerate(servers):
            text = server if isinstance(server, str) else json.dumps(server)
            (tmp_path / "mcp" / f"server{i}.json").write_text(text, encoding="utf-8")

        app = FastAPI()
        kirak = Kirak(app=app, models_path="./models/", enable_middleware=False)

        def _stub_db(*args, **kwargs):
            return MagicMock(connect=AsyncMock())

        with patch("kirak.db.create_db", _stub_db):
            await kirak.connect()
        kirak.enabled_modules = list(modules)
        if setup is not None:  # where on_kirak_ready runs: before startup checks and mounting
            setup(kirak)
        kirak.mount_routers(modules=list(modules))
        return kirak, app

    return build


class MemoryOneTimeIds:
    """The one-time id store (auth_token_blacklist) in memory: refuses an id it has seen."""

    def __init__(self):
        self.ids = set()

    async def add_if_absent(self, jti, expires_at):
        if jti in self.ids:
            return False
        self.ids.add(jti)
        return True


@pytest.fixture(autouse=True)
def one_time_ids(monkeypatch):
    store = MemoryOneTimeIds()
    monkeypatch.setattr("kirak.auth.utils.token_blacklist.blacklist_backend", lambda kirak: store)
    return store


def as_caller(monkeypatch, caller):
    """Every request resolves to this caller (Kirak's auth dependency is replaced)."""
    def dependency_factory(auth):
        async def dependency(model_name=None, request_or_payload=None):
            return dict(caller)
        return dependency
    monkeypatch.setattr("kirak.auth.operations.get_current_user.get_auth_dependency", dependency_factory)


@asynccontextmanager
async def running(kirak):
    await kirak.mcp.start()
    try:
        yield
    finally:
        await kirak.mcp.stop()


def http_client(app):
    import httpx2
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")


@asynccontextmanager
async def mcp_client(app, path="/mcp/support/", answer=None):
    """answer: what the person answers a confirmation form -- True, False, or None for a client
    that cannot ask."""
    from mcp import types
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client

    asked = []

    async def elicit(context, params):
        asked.append(params.message)
        # The form has no fields: Accept alone approves.
        return types.ElicitResult(action="accept" if answer else "decline", content={} if answer else None)

    options = {"elicitation_callback": elicit} if answer is not None else {}
    async with http_client(app) as http:
        async with Client(streamable_http_client(f"http://test{path}", http_client=http), **options) as client:
            client.asked = asked
            yield client


async def post(app, path="/mcp/support/", headers=None):
    """A raw tools/list POST, for the HTTP-level checks that run before the SDK."""
    async with http_client(app) as http:
        return await http.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                               headers={"accept": "application/json, text/event-stream", **(headers or {})})
