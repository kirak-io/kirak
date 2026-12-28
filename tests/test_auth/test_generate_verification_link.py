"""Contract tests for kirak/auth/operations/generate_verification_link.py"""
from cryptography.fernet import Fernet

import pytest

from kirak.auth.operations.generate_verification_link import _generate_verification_link
from kirak.core.exceptions import KirakException, ValidationError, NotFoundError


class TestGenerateVerificationLink:
    async def test_missing_fields_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _generate_verification_link(mock_auth, "auth", {})

    async def test_invalid_type_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _generate_verification_link(mock_auth, "auth", {
                "user_id": 1, "email": "a@b.com", "type": "nonsense"
            })

    async def test_missing_key_raises_500(self, mock_auth, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "")
        with pytest.raises(KirakException) as ei:
            await _generate_verification_link(mock_auth, "auth", {
                "user_id": 1, "email": "a@b.com", "type": "email_verification"
            })
        assert ei.value.status_code == 500

    async def test_user_not_found_raises_not_found(self, mock_auth, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": []})
        with pytest.raises(NotFoundError):
            await _generate_verification_link(mock_auth, "auth", {
                "user_id": 1, "email": "a@b.com", "type": "email_verification"
            })

    async def test_success_returns_canonical_envelope(self, mock_auth, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200, "data": [{"id": 1, "email": "a@b.com", "is_verified": False}]
        })
        result = await _generate_verification_link(mock_auth, "auth", {
            "user_id": 1, "email": "a@b.com", "type": "email_verification"
        })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert "secure_link" in result["data"]
        assert result["data"]["type"] == "email_verification"
