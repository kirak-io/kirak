"""Session and audit records get the client's IP and user agent from the request, never the body."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router

# The spies answer with an empty data: these tests are about what the route passes in
pytestmark = pytest.mark.stub_answers

# httpx's ASGI transport connects as 127.0.0.1.
_PEER = "127.0.0.1"
_FORGED = {"ip_address": "6.6.6.6", "user_agent": "forged-agent"}


async def _no_rate_limit(*_args, **_kwargs):
    return None, {}


def _app(monkeypatch, trusted_proxy_ips=()):
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    auth = Auth(kirak=None)
    auth.kirak = MagicMock()
    auth.kirak.manifest.rate_limit = SimpleNamespace(
        enabled=False, trusted_proxy_ips=list(trusted_proxy_ips),
        default_max_requests=100, default_window_seconds=60)
    auth._config = SimpleNamespace(cookie_name="", refresh_cookie_name="", cookie_domain="")
    seen = {}

    def spy(operation):
        async def op(_auth, _model_name, params=None, current_user=None):
            seen[operation] = params
            return {"statusCode": 200, "status": "success", "data": {}}
        return op

    for operation in ("login", "refresh_token", "verify_otp", "social_mobile_auth"):
        auth.operations["_" + operation] = spy(operation)

    app = FastAPI()
    app.include_router(get_router(auth), prefix="/auth")
    return app, seen


ROUTES = [
    ("/auth/login", "login", {"email": "u@example.com", "password": "x"}),
    ("/auth/refresh-token", "refresh_token", {"refreshToken": "r"}),
    ("/auth/verify-otp", "verify_otp", {"phone_number": "+15550001111", "otp": "123456"}),
    ("/auth/google/mobile", "social_mobile_auth", {"provider_user_id": "g1", "email": "u@example.com"}),
]


@pytest.mark.parametrize("path,operation,body", ROUTES)
async def test_client_info_comes_from_the_request_not_the_body(monkeypatch, path, operation, body):
    app, seen = _app(monkeypatch)
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(path, json={**body, **_FORGED}, headers={"User-Agent": "real-agent/1.0"})
    assert resp.status_code == 200, resp.text
    assert seen[operation]["ip_address"] == _PEER
    assert seen[operation]["user_agent"] == "real-agent/1.0"


@pytest.mark.parametrize("path,operation,body", ROUTES)
async def test_forwarded_ip_used_only_behind_a_trusted_proxy(monkeypatch, path, operation, body):
    headers = {"X-Forwarded-For": "203.0.113.9"}
    app, seen = _app(monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(path, json=body, headers=headers)
    assert seen[operation]["ip_address"] == _PEER

    app, seen = _app(monkeypatch, trusted_proxy_ips=[_PEER])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(path, json=body, headers=headers)
    assert seen[operation]["ip_address"] == "203.0.113.9"
