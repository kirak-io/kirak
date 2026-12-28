"""Auth hooks see the signed-in caller.

The auth routes validate the caller themselves and pass it in the payload (`_kirak_caller`). The
module dispatcher resolved its own caller through the Auth module's `auth` reference, which the
Auth module does not have, so every auth hook ran as a guest: `get_user_context()` was not the user.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.requests import Request

from kirak.auth.auth import Auth
from kirak.core.context import get_user_context, reset_request_context, set_request_context

USER = {"user_id": 42, "id": 42, "role": "user", "email": "u@example.com", "token": "t"}


@pytest.fixture
def auth(monkeypatch):
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    module = Auth(kirak=MagicMock())
    module.operations["_list_api_keys"] = AsyncMock(return_value={"status": "success", "data": []})
    return module


@pytest.fixture
def request_with_header():
    """A request whose Authorization header holds a token that does not validate (expired)."""
    scope = {"type": "http", "method": "GET", "path": "/auth/api-keys/list",
             "headers": [(b"authorization", b"Bearer not.a.valid-token")]}
    token = set_request_context(Request(scope))
    yield
    reset_request_context(token)


async def test_before_and_after_hooks_see_the_caller(auth, request_with_header):
    seen = {}

    @auth.hook("before_list_api_keys")
    async def before(payload):
        seen["before"] = get_user_context()
        return payload

    @auth.hook("after_list_api_keys")
    async def after(result):
        seen["after"] = get_user_context()
        return result

    await auth.list_api_keys({"_kirak_caller": USER})
    assert seen["before"]["user_id"] == 42 and seen["after"]["user_id"] == 42
    # The operation gets the same caller as current_user.
    assert auth.operations["_list_api_keys"].await_args.args[3]["user_id"] == 42


async def test_without_a_route_caller_hooks_see_a_guest(auth, request_with_header):
    """Login, register, refresh: no signed-in caller. The header token is not checked here, so an
    expired access token sent along with a refresh does not turn the refresh into a 401."""
    seen = {}

    @auth.hook("before_list_api_keys")
    async def before(payload):
        seen["role"] = get_user_context()["role"]
        return payload

    await auth.list_api_keys({})
    assert seen["role"] == "guest"
