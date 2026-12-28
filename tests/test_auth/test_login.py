"""Tests for kirak/auth/operations/login.py"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from kirak.auth.operations import login as login_module
from kirak.auth.operations.login import _login
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
)


class TestLoginValidation:
    async def test_missing_email_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _login(mock_auth, "users", {"password": "password123"})

    async def test_missing_password_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _login(mock_auth, "users", {"email": "a@b.com"})

    @pytest.mark.parametrize("email", [5, ["a@b.com"], {"a": 1}])
    async def test_an_email_that_is_not_a_string_is_a_400(self, mock_auth, email):
        with pytest.raises(ValidationError) as ei:
            await _login(mock_auth, "users", {"email": email, "password": "password123"})
        assert ei.value.message == "email must be a string"

    async def test_a_null_email_counts_as_missing(self, mock_auth):
        with pytest.raises(ValidationError) as ei:
            await _login(mock_auth, "users", {"email": None, "password": "password123"})
        assert ei.value.message == "Email and password are required"

    async def test_no_kirak_instance_raises_500(self, mock_auth):
        mock_auth.kirak = None
        with pytest.raises(KirakException) as ei:
            await _login(mock_auth, "users", {"email": "a@b.com", "password": "password123"})
        assert ei.value.status_code == 500


class TestLoginUserNotFound:
    async def test_nonexistent_email_raises_401_invalid_credentials(self, mock_auth):
        with pytest.raises(AuthenticationError) as ei:
            await _login(mock_auth, "users", {
                "email": "ghost@example.com", "password": "password123"
            })
        assert ei.value.code == "INVALID_CREDENTIALS"
        assert ei.value.status_code == 401


class TestLoginTimingGuard:
    @pytest.mark.parametrize("rounds", [4, 5])
    async def test_an_unknown_email_is_checked_at_the_configured_cost(self, mock_auth, monkeypatch, rounds):
        """Users are hashed at auth.bcrypt_rounds; the dummy hash must cost the same, or the
        response time tells a registered email from an unknown one."""
        mock_auth.kirak.manifest = SimpleNamespace(auth=SimpleNamespace(bcrypt_rounds=rounds))
        checked = []

        async def _verify(password, stored_hash):
            checked.append(stored_hash)
            return False

        monkeypatch.setattr(login_module, "verify_password", _verify)
        with pytest.raises(AuthenticationError):
            await _login(mock_auth, "users", {"email": "ghost@example.com", "password": "password123"})
        assert checked[0].startswith(f"$2b${rounds:02d}$")


class TestLoginWrongPassword:
    async def test_wrong_password_raises_401_invalid_credentials(self, mock_auth, sample_user):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [sample_user]})
        with pytest.raises(AuthenticationError) as ei:
            await _login(mock_auth, "users", {
                "email": "test@example.com", "password": "wrong-password"
            })
        assert ei.value.code == "INVALID_CREDENTIALS"


class TestLoginAccountState:
    async def test_inactive_account_raises_403(self, mock_auth, sample_user):
        sample_user["is_active"] = False
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [sample_user]})
        with pytest.raises(KirakException) as ei:
            await _login(mock_auth, "users", {
                "email": "test@example.com", "password": "password123"
            })
        assert ei.value.code == "ACCOUNT_INACTIVE"
        assert ei.value.status_code == 403

    async def test_unverified_email_raises_403(self, mock_auth, sample_user):
        sample_user["is_verified"] = False
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [sample_user]})
        with pytest.raises(KirakException) as ei:
            await _login(mock_auth, "users", {
                "email": "test@example.com", "password": "password123"
            })
        assert ei.value.code == "EMAIL_NOT_VERIFIED"
        assert ei.value.status_code == 403


class TestLoginSuccess:
    async def test_valid_credentials_returns_200_with_tokens(self, mock_auth, sample_user):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [sample_user]})
        result = await _login(mock_auth, "users", {
            "email": "test@example.com", "password": "password123"
        })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        data = result["data"]
        assert set(data) == {"user", "accessToken", "refreshToken", "expiresIn"}
        assert data["user"]["email"] == "test@example.com"
        assert isinstance(data["expiresIn"], int)

    async def test_response_does_not_contain_password(self, mock_auth, sample_user):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": [sample_user]})
        result = await _login(mock_auth, "users", {
            "email": "test@example.com", "password": "password123"
        })
        assert "password" not in result["data"]["user"]
