# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
""""system" is Kirak's own internal role. A user row holding it may not sign in, and no
credential carrying it is accepted, so writing users.role = 'system' does not mint system tokens."""
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest

from kirak.auth.operations.get_current_user import get_auth_dependency
from kirak.auth.operations.login import _login
from kirak.auth.utils.jwt import decode_token, generate_access_token
from kirak.core.exceptions import AuthenticationError, PermissionDenied

_SYSTEM = {"id": 5, "email": "svc@example.com", "role": "system"}


def _signed(role):
    """An access token signed with the app's key, as one issued before the fix would be."""
    now = datetime.now(timezone.utc)
    claims = {"sub": "5", "email": "svc@example.com", "role": role, "jti": "j1",
              "type": "access", "iat": now, "exp": now + timedelta(minutes=5)}
    return jwt.encode(claims, os.environ["KIRAK_AUTH_JWT_SECRET_KEY"], algorithm="HS256")


def _request(headers, cookies=None):
    r = MagicMock()
    r.state.kirak_oauth_tokens = None
    r.headers = MagicMock()
    r.headers.get = lambda k, default="": headers.get(k, default)
    r.cookies = cookies or {}
    return r


async def test_login_of_a_stored_system_user_is_refused(mock_auth, sample_user):
    mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [{**sample_user, "role": "system"}]})
    with pytest.raises(PermissionDenied, match="reserved role 'system'"):
        await _login(mock_auth, "users", {"email": "test@example.com", "password": "password123"})


def test_no_access_token_is_issued_for_system():
    with pytest.raises(PermissionDenied):
        generate_access_token(_SYSTEM)


@pytest.mark.parametrize("role", ["user", "admin"])
def test_other_roles_still_get_a_token(role):
    assert decode_token(generate_access_token({**_SYSTEM, "role": role}))["role"] == role


def test_decode_token_rejects_a_system_token():
    """The notifications router decodes with decode_token: its admin check must not see 'system'."""
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(_signed("system"))


@pytest.mark.parametrize("credential", ["bearer", "cookie"])
async def test_a_system_token_is_refused_on_requests(mock_auth, credential):
    mock_auth.config.cookie_name = "kirak_token"
    token = _signed("system")
    request = (_request({"authorization": f"Bearer {token}"}) if credential == "bearer"
               else _request({}, cookies={"kirak_token": token}))
    with pytest.raises(AuthenticationError) as exc:
        await get_auth_dependency(mock_auth)(None, request)
    assert exc.value.code == "INVALID_TOKEN"


async def test_an_api_key_of_a_system_user_is_refused():
    auth = MagicMock()
    auth.logger = MagicMock()
    user = {"user_id": 5, "id": 5, "email": "svc@example.com", "role": "system", "token": None, "status_code": 200}
    with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key", AsyncMock(return_value=user)):
        with pytest.raises(AuthenticationError) as exc:
            await get_auth_dependency(auth)(None, _request({"authorization": "Bearer kirak_valid"}))
    assert exc.value.code == "INVALID_API_KEY"
