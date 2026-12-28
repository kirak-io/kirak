"""Tests for kirak/auth/operations/refresh_token.py"""
from datetime import timedelta

import pytest

from kirak.auth.operations.refresh_token import _refresh_token
from kirak.auth.utils.jwt import generate_refresh_token
from kirak.auth.utils.datetime import get_current_utc
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
    NotFoundError,
)

_USER = {"id": 1, "email": "test@example.com", "role": "user", "is_active": True}


class TestRefreshTokenValidation:
    async def test_missing_token_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _refresh_token(mock_auth, "auth", {})

    async def test_garbage_token_raises_401(self, mock_auth):
        with pytest.raises(AuthenticationError):
            await _refresh_token(mock_auth, "auth", {"refreshToken": "not.a.jwt"})

    async def test_no_kirak_instance_raises_500(self, mock_auth):
        mock_auth.kirak = None
        with pytest.raises(KirakException) as ei:
            await _refresh_token(mock_auth, "auth", {"refreshToken": "x"})
        assert ei.value.status_code == 500


class TestRefreshTokenRevocation:
    async def test_token_not_in_db_raises_token_revoked(self, mock_auth):
        rt = generate_refresh_token(_USER)
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": []})
        with pytest.raises(AuthenticationError) as ei:
            await _refresh_token(mock_auth, "auth", {"refreshToken": rt})
        assert ei.value.code == "TOKEN_REVOKED"

    async def test_user_gone_raises_not_found(self, mock_auth):
        rt = generate_refresh_token(_USER)
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200,
            "data": [{"id": 5, "expires_at": get_current_utc() + timedelta(days=1)}],
        })
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": []})
        with pytest.raises(NotFoundError):
            await _refresh_token(mock_auth, "auth", {"refreshToken": rt})


class TestRefreshTokenReuse:
    """A rotated token used again after the reuse interval revokes its family."""

    def _rotated(self, mock_auth, seconds_ago):
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200,
            "data": [{"id": 5, "family_id": "fam-1",
                      "expires_at": get_current_utc() + timedelta(days=1),
                      "rotated_at": get_current_utc() - timedelta(seconds=seconds_ago)}],
        })
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [dict(_USER)]})
        destroyed = []

        async def destroy(model, where, **options):
            params = dict(where)
            destroyed.append((model, params))
            return {"statusCode": 200, "data": {"deleted_count": 2}}
        mock_auth.kirak.destroy = destroy
        return destroyed

    async def test_reuse_after_the_interval_revokes_the_family(self, mock_auth):
        destroyed = self._rotated(mock_auth, seconds_ago=60)
        with pytest.raises(AuthenticationError) as ei:
            await _refresh_token(mock_auth, "auth", {"refreshToken": generate_refresh_token(_USER)})
        assert ei.value.code == "TOKEN_REVOKED"
        assert destroyed == [("auth_tokens", {"user_id": "1", "token_type": "refresh", "family_id": "fam-1"})]

    async def test_reuse_within_the_interval_issues_new_tokens(self, mock_auth):
        destroyed = self._rotated(mock_auth, seconds_ago=2)
        result = await _refresh_token(mock_auth, "auth", {"refreshToken": generate_refresh_token(_USER)})
        assert result["data"]["refreshToken"]
        assert destroyed == []

    async def test_zero_interval_treats_any_reuse_as_theft(self, mock_auth):
        mock_auth.config.refresh_token_reuse_interval_seconds = 0
        destroyed = self._rotated(mock_auth, seconds_ago=1)
        with pytest.raises(AuthenticationError):
            await _refresh_token(mock_auth, "auth", {"refreshToken": generate_refresh_token(_USER)})
        assert destroyed


class TestRefreshTokenSuccess:
    async def test_rotation_returns_canonical_envelope_with_new_token(self, mock_auth):
        rt = generate_refresh_token(_USER)
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200,
            "data": [{"id": 5, "expires_at": get_current_utc() + timedelta(days=1)}],
        })
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [dict(_USER)]})
        result = await _refresh_token(mock_auth, "auth", {"refreshToken": rt})
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        d = result["data"]
        assert set(d) == {"accessToken", "refreshToken", "expiresIn"}
        assert d["refreshToken"] != rt  # rotation
        assert isinstance(d["expiresIn"], int)
