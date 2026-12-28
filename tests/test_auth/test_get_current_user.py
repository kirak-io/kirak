"""Tests for kirak/auth/operations/get_current_user.py"""

import pytest
from unittest.mock import MagicMock, AsyncMock

from kirak.auth.operations.get_current_user import _get_current_user, get_auth_dependency
from kirak.auth.utils.jwt import generate_access_token
from kirak.core.exceptions import AuthenticationError


class _StubHeaders:
    def __init__(self, values):
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key.lower(), default)


class _StubRequest:
    def __init__(self, token):
        self.headers = _StubHeaders({"authorization": f"Bearer {token}"})


class TestGetCurrentUserSuccess:
    async def test_handles_serialized_string_datetimes(self, mock_auth):
        # Kirak's fetch() serializer renders datetime columns as ISO strings, so
        # the user dict returned here mirrors that -- created_at / last_login_at
        # arrive as strings, not datetime objects.
        token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "test@example.com", "role": "user"})
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200,
            "data": [{
                "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                "email": "test@example.com",
                "role": "user",
                "first_name": "Test",
                "last_name": "User",
                "is_verified": True,
                "is_active": True,
                "created_at": "2026-01-02T03:04:05+00:00",
                "last_login_at": "2026-08-27T10:11:12+00:00",
            }],
        })

        result = await _get_current_user(mock_auth, "users", {"request": _StubRequest(token)})

        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
        assert result["data"]["created_at"] == "2026-01-02T03:04:05+00:00"
        assert result["data"]["last_login_at"] == "2026-08-27T10:11:12+00:00"

    async def test_null_datetimes_serialize_to_none(self, mock_auth):
        token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "test@example.com", "role": "user"})
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200,
            "data": [{
                "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
                "email": "test@example.com",
                "role": "user",
                "last_login_at": None,
            }],
        })

        result = await _get_current_user(mock_auth, "users", {"request": _StubRequest(token)})

        assert result["statusCode"] == 200
        assert result["data"]["created_at"] is None
        assert result["data"]["last_login_at"] is None

    async def test_phone_user_has_phone_and_no_email(self, mock_auth):
        token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", "role": "user"})
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200,
            "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", "email": None, "phone_number": "+14155552671", "role": "user"}],
        })

        result = await _get_current_user(mock_auth, "users", {"request": _StubRequest(token)})

        assert result["data"]["email"] is None
        assert result["data"]["phone_number"] == "+14155552671"

    async def test_profile_does_not_echo_the_access_token(self, mock_auth):
        # Profiles get cached, logged and stored by frontends; the credential stays out.
        token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "test@example.com", "role": "user"})
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200,
            "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "test@example.com", "role": "user"}],
        })

        result = await _get_current_user(mock_auth, "users", {"request": _StubRequest(token)})

        assert "token" not in result["data"]
        assert token not in str(result)


def _request(headers: dict, cookies: dict = None):
    r = MagicMock()
    r.state.kirak_oauth_tokens = None  # set only on requests to an MCP server with OAuth
    r.headers = MagicMock()
    r.headers.get = lambda k, default="": headers.get(k, default)
    r.cookies = cookies or {}
    return r


@pytest.mark.asyncio
async def test_no_credentials_returns_guest():
    from kirak.middleware.request_context import current_user_var
    auth = MagicMock(); auth.logger = MagicMock()
    dep = get_auth_dependency(auth)
    tok = current_user_var.set(None)
    try:
        result = await dep(None, _request({}))
    finally:
        current_user_var.reset(tok)
    assert result["role"] == "guest"


@pytest.mark.asyncio
async def test_invalid_api_key_raises():
    from unittest.mock import patch
    auth = MagicMock(); auth.logger = MagicMock()
    with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key",
               AsyncMock(return_value=None)):
        dep = get_auth_dependency(auth)
        with pytest.raises(AuthenticationError) as ei:
            await dep(None, _request({"authorization": "Bearer kirak_bad"}))
    assert ei.value.code == "INVALID_API_KEY"
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_expired_jwt_raises():
    import jwt as _jwt
    from unittest.mock import patch
    auth = MagicMock(); auth.logger = MagicMock()
    with patch("kirak.auth.operations.get_current_user.jwt.decode",
               side_effect=_jwt.ExpiredSignatureError()):
        dep = get_auth_dependency(auth)
        with pytest.raises(AuthenticationError) as ei:
            await dep(None, _request({"authorization": "Bearer x.y.z"}))
    assert ei.value.code == "TOKEN_EXPIRED"


# ---------------------------------------------------------------------------
# Cookie auth (priority 3)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cookie_authenticates_when_no_bearer(mock_auth):
    from unittest.mock import patch
    mock_auth.config.cookie_name = "kirak_token"
    token = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "email": "c@example.com", "role": "user"})
    mock_auth.kirak.configure("fetch:users", {
        "statusCode": 200,
        "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "email": "c@example.com", "role": "user"}],
    })
    dep = get_auth_dependency(mock_auth)
    result = await dep(None, _request({}, cookies={"kirak_token": token}))
    assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"
    assert result["data"]["role"] == "user"


@pytest.mark.asyncio
async def test_bearer_takes_priority_over_cookie(mock_auth):
    token_bearer = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@example.com", "role": "user"})
    token_cookie = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "email": "b@example.com", "role": "admin"})
    mock_auth.config.cookie_name = "kirak_token"
    mock_auth.kirak.configure("fetch:users", {
        "statusCode": 200,
        "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@example.com", "role": "user"}],
    })
    dep = get_auth_dependency(mock_auth)
    result = await dep(
        None,
        _request({"authorization": f"Bearer {token_bearer}"}, cookies={"kirak_token": token_cookie}),
    )
    assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"


@pytest.mark.asyncio
async def test_invalid_cookie_raises_not_guest():
    import jwt as _jwt
    from unittest.mock import patch
    auth = MagicMock(); auth.logger = MagicMock()
    auth.config.cookie_name = "kirak_token"
    with patch("kirak.auth.operations.get_current_user.jwt.decode",
               side_effect=_jwt.ExpiredSignatureError()):
        dep = get_auth_dependency(auth)
        with pytest.raises(AuthenticationError) as ei:
            await dep(None, _request({}, cookies={"kirak_token": "x.y.z"}))
    assert ei.value.code == "TOKEN_EXPIRED"
