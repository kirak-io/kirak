"""Auth routes: protected operations see the Bearer caller; public ones ignore the header."""
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.router import get_router
from kirak.core.exceptions import AuthenticationError, KirakException

# The spies answer with an empty data: these tests are about what the route passes in
pytestmark = pytest.mark.stub_answers


_USER = {"statusCode": 200, "data": {"user_id": 7, "role": "user", "email": "u@example.com", "token": "valid"}}
_PASSWORDS = {"current_password": "a", "new_password": "b", "confirm_password": "b"}
_PHONE = "+14155552671"
# A valid body per operation: params are checked against the catalog spec before it runs.
_BODIES = {
    "change_password": _PASSWORDS, "setup_mfa": {}, "verify_mfa": {"code": "123456"},
    "disable_mfa": {"code": "123456"}, "request_phone_link": {"phone_number": _PHONE},
    "verify_phone_link": {"phone_number": _PHONE, "otp": "123456"},
    "request_email_change": {"new_email": "new@example.com"},
}
_AUTHENTICATE = "kirak.auth.operations.get_current_user._authenticate_token"


async def _revoked(*_args, **_kwargs):
    raise AuthenticationError("Token has been revoked. Please log in again.", code="TOKEN_REVOKED")


async def _no_rate_limit(*_args, **_kwargs):
    return None, {}


@pytest.fixture
def auth_app(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    auth = Auth(kirak=None)
    seen = {}

    def spy(operation):
        async def op(_auth, _model_name, params=None, current_user=None):
            seen[operation] = {"params": params, "current_user": current_user}
            return {"statusCode": 200, "status": "success", "data": {}}
        return op

    for operation in ("change_password", "setup_mfa", "verify_mfa", "disable_mfa",
                      "request_phone_link", "verify_phone_link", "request_email_change", "login", "register", "reset_password", "request_reset_password"):
        auth.operations["_" + operation] = spy(operation)

    async def profile(_auth, _user_id, caller=None):
        return {"id": 7, "email": "u@example.com", "role": "user"}

    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak_handler(_request, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.code})

    app.include_router(get_router(auth), prefix="/auth")
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit), \
            patch("kirak.auth.operations.get_current_user.get_user_data", profile):
        yield app, seen


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("path,operation", [
    ("/auth/change-password", "change_password"),
    ("/auth/setup-mfa", "setup_mfa"),
    ("/auth/verify-mfa", "verify_mfa"),
    ("/auth/disable-mfa", "disable_mfa"),
    ("/auth/phone/request", "request_phone_link"),
    ("/auth/phone/verify", "verify_phone_link"),
    ("/auth/email/change", "request_email_change"),
])
async def test_protected_route_passes_bearer_caller(auth_app, path, operation):
    app, seen = auth_app
    with patch(_AUTHENTICATE, return_value=_USER):
        async with _client(app) as client:
            resp = await client.post(path, headers={"Authorization": "Bearer valid"}, json=_BODIES[operation])
    assert resp.status_code == 200, resp.text
    assert seen[operation]["params"]["_kirak_caller"]["user_id"] == 7


@pytest.mark.parametrize("path,operation", [
    ("/auth/change-password", "change_password"),
    ("/auth/phone/request", "request_phone_link"),
    ("/auth/phone/verify", "verify_phone_link"),
    ("/auth/email/change", "request_email_change"),
])
async def test_protected_route_without_token_is_401(auth_app, path, operation):
    app, seen = auth_app
    async with _client(app) as client:
        resp = await client.post(path, json=_PASSWORDS)
    assert resp.status_code == 401
    assert operation not in seen


async def test_caller_in_body_is_overwritten(auth_app):
    app, seen = auth_app
    body = {**_PASSWORDS, "_kirak_caller": {"user_id": 1, "role": "admin"}}
    with patch(_AUTHENTICATE, return_value=_USER):
        async with _client(app) as client:
            await client.post("/auth/change-password", headers={"Authorization": "Bearer valid"}, json=body)
    assert seen["change_password"]["params"]["_kirak_caller"]["user_id"] == 7


@pytest.mark.parametrize("path,operation,body", [
    ("/auth/login", "login", {"email": "u@example.com", "password": "x"}),
    ("/auth/register", "register", {"email": "u@example.com", "password": "x"}),
    ("/auth/reset-password", "reset_password", {"token": "t", "new_password": "b", "confirm_password": "b"}),
    ("/auth/request-reset-password", "request_reset_password", {"email": "u@example.com"}),
])
async def test_public_route_ignores_stale_bearer(auth_app, path, operation, body):
    app, seen = auth_app
    with patch(_AUTHENTICATE, _revoked):
        async with _client(app) as client:
            resp = await client.post(path, headers={"Authorization": "Bearer revoked"}, json=body)
    assert resp.status_code == 200, resp.text
    assert operation in seen
