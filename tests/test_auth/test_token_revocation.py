"""Access tokens issued before a per-user revocation are rejected. Redis only."""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations.change_password import _change_password
from kirak.auth.operations.get_current_user import _authenticate_token
from kirak.auth.operations.logout import _logout
from kirak.auth.operations.reset_password import _reset_password
from kirak.auth.utils import token_revocation
from kirak.auth.utils.jwt import generate_access_token
from kirak.auth.utils.password import hash_password
from kirak.core.exceptions import AuthenticationError, KirakException

_STRONG = "SecureP@ss1word!"
_USER = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "test@example.com", "role": "user"}
# Revocations and tokens are compared to the millisecond (the JWT iat claim), so a token issued
# after a revocation must be issued in a later millisecond.
_NEXT_MILLISECOND = 0.01


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.ttls = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = str(value)
        self.ttls[key] = ex


class DownRedis:
    async def get(self, key):
        raise ConnectionError("Redis is down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("Redis is down")


def _use_redis(monkeypatch, client):
    async def _get_client():
        return client

    monkeypatch.setattr(token_revocation, "get_redis_client", _get_client)


@pytest.fixture()
def redis(monkeypatch):
    client = FakeRedis()
    _use_redis(monkeypatch, client)
    return client


def _configure_sessions(mock_auth):
    mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_hash": "h"}]})
    mock_auth.kirak.configure("destroy:auth_tokens", {"statusCode": 200, "data": {"deleted_count": 1}})


async def _logout_all(mock_auth):
    _configure_sessions(mock_auth)
    await _logout(mock_auth, "auth", {"token": "refresh-token", "logout_type": "all"})


async def _revoked_code(mock_auth, token) -> str:
    with pytest.raises(AuthenticationError) as ei:
        await _authenticate_token(mock_auth, "auth", token)
    return ei.value.code


class TestLogoutAll:
    async def test_token_issued_before_logout_all_is_rejected(self, mock_auth, redis):
        token = generate_access_token(_USER)
        await _authenticate_token(mock_auth, "auth", token)

        await _logout_all(mock_auth)

        assert await _revoked_code(mock_auth, token) == "TOKEN_REVOKED"

    async def test_token_issued_after_logout_all_is_accepted(self, mock_auth, redis):
        await _logout_all(mock_auth)
        await asyncio.sleep(_NEXT_MILLISECOND)

        result = await _authenticate_token(mock_auth, "auth", generate_access_token(_USER))

        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

    async def test_token_issued_later_in_the_same_second_is_accepted(self, mock_auth, redis, monkeypatch):
        clock = [float(int(time.time())) + 0.2]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        await _logout_all(mock_auth)
        clock[0] += 0.5

        result = await _authenticate_token(mock_auth, "auth", generate_access_token(_USER))

        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

    async def test_token_issued_earlier_in_the_same_second_is_rejected(self, mock_auth, redis, monkeypatch):
        clock = [float(int(time.time())) + 0.2]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        token = generate_access_token(_USER)
        clock[0] += 0.5

        await _logout_all(mock_auth)

        assert await _revoked_code(mock_auth, token) == "TOKEN_REVOKED"

    async def test_logout_others_does_not_revoke(self, mock_auth, redis):
        token = generate_access_token(_USER)
        _configure_sessions(mock_auth)

        await _logout(mock_auth, "auth", {"token": "refresh-token", "logout_type": "others"})

        assert redis.values == {}
        await _authenticate_token(mock_auth, "auth", token)

    async def test_revocation_is_stored_for_the_access_token_lifetime(self, mock_auth, redis):
        await _logout_all(mock_auth)

        assert list(redis.ttls.values()) == [mock_auth.config.access_token_expire_hours * 3600]


class TestPasswordChange:
    async def test_token_issued_before_password_change_is_rejected(self, mock_auth, redis):
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200, "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "password": await hash_password("the-real-one")}]
        })
        token = generate_access_token(_USER)

        await _change_password(mock_auth, "auth", {
            "current_password": "the-real-one", "new_password": _STRONG, "confirm_password": _STRONG
        }, current_user={"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"})

        assert await _revoked_code(mock_auth, token) == "TOKEN_REVOKED"


class TestPasswordReset:
    async def test_token_issued_before_password_reset_is_rejected(self, mock_auth, redis, monkeypatch):
        key = Fernet.generate_key().decode()
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", key)
        data = {
            "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": _USER["email"], "jti": "jti-1",
            "exp": (datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp(),
        }
        reset_token = Fernet(key.encode()).encrypt(json.dumps(data).encode()).decode()
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0009", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]})
        token = generate_access_token(_USER)

        await _reset_password(mock_auth, "auth", {
            "token": reset_token, "new_password": _STRONG, "confirm_password": _STRONG
        })

        assert await _revoked_code(mock_auth, token) == "TOKEN_REVOKED"


class TestWithoutRedis:
    async def test_no_revocation_is_recorded_without_redis(self, mock_auth, monkeypatch):
        _use_redis(monkeypatch, None)
        token = generate_access_token(_USER)

        await _logout_all(mock_auth)

        await _authenticate_token(mock_auth, "auth", token)


class TestRedisUnreachable:
    async def test_check_refuses_the_request_with_503(self, mock_auth, monkeypatch):
        _use_redis(monkeypatch, DownRedis())

        with pytest.raises(KirakException) as ei:
            await _authenticate_token(mock_auth, "auth", generate_access_token(_USER))

        assert ei.value.code == "AUTH_UNAVAILABLE"
        assert ei.value.status_code == 503

    async def test_failed_revocation_write_is_reported_as_503(self, mock_auth, monkeypatch):
        _use_redis(monkeypatch, DownRedis())
        _configure_sessions(mock_auth)

        with pytest.raises(KirakException) as ei:
            await _logout(mock_auth, "auth", {"token": "refresh-token", "logout_type": "all"})

        assert ei.value.code == "AUTH_UNAVAILABLE"
        assert ei.value.status_code == 503


class TestOtherUsers:
    async def test_revoking_one_user_leaves_others_valid(self, mock_auth, redis):
        other = generate_access_token({**_USER, "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"})

        await _logout_all(mock_auth)

        await _authenticate_token(mock_auth, "auth", other)
