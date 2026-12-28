"""Bearer authentication: identity comes from the token claims, once per request.

Only /auth/me (the get_current_user operation) reads the users table, for the profile.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from kirak.auth.operations import get_current_user as gcu
from kirak.auth.utils.jwt import generate_access_token


def _request(token: str) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/posts/fetch",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    })


def _auth(users_row=None):
    auth = MagicMock()
    auth.config.cookie_name = ""
    auth.config.refresh_cookie_name = ""
    auth.kirak.fetch = AsyncMock(return_value={"statusCode": 200, "data": [users_row] if users_row else []})
    return auth


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)


def _users_queries(auth):
    return [c for c in auth.kirak.fetch.call_args_list if c.args and c.args[0] == "users"]


async def test_bearer_identity_comes_from_claims_without_users_query():
    auth = _auth()
    token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@example.com", "role": "admin"})

    result = await gcu.get_auth_dependency(auth)("posts", _request(token))

    user = result["data"]
    assert (user["user_id"], user["role"], user["email"], user["token"]) == ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "admin", "u@example.com", token)
    assert _users_queries(auth) == []


async def test_uuid_subject_stays_a_string():
    auth = _auth()
    uid = "5f0c7c4e-2a4b-4c55-9d8e-1b2c3d4e5f60"
    token = generate_access_token({"id": uid, "email": "u@example.com", "role": "user"})

    result = await gcu.get_auth_dependency(auth)("posts", _request(token))

    assert result["data"]["user_id"] == uid


async def test_token_authenticated_once_per_request():
    auth = _auth()
    token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@example.com", "role": "user"})
    request = _request(token)
    dependency = gcu.get_auth_dependency(auth)

    with patch.object(gcu, "_authenticate_token", wraps=gcu._authenticate_token) as authenticate:
        await dependency("posts", request)
        await dependency("comments", request)
        # A second Request object over the same ASGI scope is the same HTTP request.
        await dependency("posts", Request(request.scope))

    assert authenticate.call_count == 1


async def test_cached_identity_is_not_shared_by_mutation():
    auth = _auth()
    token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@example.com", "role": "user"})
    request = _request(token)
    dependency = gcu.get_auth_dependency(auth)

    first = await dependency("posts", request)
    first["data"]["role"] = "admin"
    second = await dependency("posts", request)

    assert second["data"]["role"] == "user"


async def test_separate_requests_authenticate_separately():
    auth = _auth()
    dependency = gcu.get_auth_dependency(auth)
    alice = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@example.com", "role": "user"})
    bob = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "email": "b@example.com", "role": "user"})

    assert (await dependency("posts", _request(alice)))["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
    assert (await dependency("posts", _request(bob)))["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"


async def test_me_reads_profile_once_and_reuses_request_identity():
    row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@example.com", "role": "user", "first_name": "Ada", "is_verified": True,
           "is_active": True, "created_at": "2026-09-01T10:00:00", "last_login_at": None}
    auth = _auth(users_row=row)
    token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "u@example.com", "role": "user"})
    request = _request(token)

    with patch.object(gcu, "_authenticate_token", wraps=gcu._authenticate_token) as authenticate:
        await gcu.get_auth_dependency(auth)("auth", request)
        result = await gcu._get_current_user(auth, "auth", {"request": request})

    assert authenticate.call_count == 1
    assert len(_users_queries(auth)) == 1
    assert result["data"]["first_name"] == "Ada"
    assert result["data"]["created_at"] == "2026-09-01T10:00:00+00:00"
