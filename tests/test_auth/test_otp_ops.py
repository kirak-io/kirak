"""Contract tests for the OTP operations (request-otp / verify-otp)."""
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import kirak.auth as auth_pkg
from kirak.auth.operations.request_otp import _request_otp
from kirak.auth.operations.verify_otp import _verify_otp
from kirak.auth.utils.otp import get_or_create_user, verify_and_get_user
from kirak.core.utils.validators import ModelValidator
from kirak.core.exceptions import KirakException, ValidationError, AuthenticationError

@pytest.fixture(autouse=True)
def _sends_not_counted(monkeypatch):
    monkeypatch.setattr("kirak.auth.utils.otp._count_send", AsyncMock())


_USER = {
    "id": 1, "email": "u@example.com", "phone_number": "+15551234567",
    "role": "user", "is_active": True, "first_name": "U", "last_name": "Ser",
    "created_at": datetime.now(timezone.utc).isoformat(),
}


class TestRequestOtp:
    async def test_missing_phone_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _request_otp(mock_auth, "auth", {})

    async def test_no_sms_provider_raises_500(self, mock_auth):
        mock_auth.notifications = None
        with pytest.raises(KirakException) as ei:
            await _request_otp(mock_auth, "auth", {"phone_number": "+15551234567"})
        assert ei.value.status_code == 500


class TestRequestOtpNotificationFailure:
    async def test_send_sms_failure_rolls_back_redis_otp_and_raises(self, mock_auth):
        mock_auth.notifications.send_sms = AsyncMock(
            side_effect=KirakException("sms down", code="SMS_ERROR", status_code=500)
        )
        redis_client = AsyncMock()
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", AsyncMock(return_value=True)), \
             patch("kirak.auth.utils.redis_otp.get_redis_client", AsyncMock(return_value=redis_client)):
            with pytest.raises(KirakException) as ei:
                await _request_otp(mock_auth, "auth", {"phone_number": "+15551234567"})
        assert ei.value.code == "SMS_ERROR"
        redis_client.delete.assert_awaited_once_with("kirak:otp:sign_in:-:+15551234567")

    async def test_send_sms_failure_rolls_back_db_otp_when_redis_unavailable(self, mock_auth):
        mock_auth.notifications.send_sms = AsyncMock(
            side_effect=KirakException("sms down", code="SMS_ERROR", status_code=500)
        )
        mock_auth.kirak.configure("create:auth_codes", {"statusCode": 200, "data": {"id": 42}})
        destroy_mock = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 1}})
        mock_auth.kirak.destroy = destroy_mock
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", AsyncMock(return_value=False)):
            with pytest.raises(KirakException) as ei:
                await _request_otp(mock_auth, "auth", {"phone_number": "+15551234567"})
        assert ei.value.code == "SMS_ERROR"
        assert destroy_mock.await_args_list[-1].args == ("auth_codes", {"id": 42})

    async def test_send_sms_success_returns_canonical_envelope(self, mock_auth):
        mock_auth.notifications.send_sms = AsyncMock(
            return_value={"statusCode": 200, "status": "success", "data": {}}
        )
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.store", AsyncMock(return_value=True)):
            result = await _request_otp(mock_auth, "auth", {"phone_number": "+15551234567"})
        assert result["statusCode"] == 200
        assert result["status"] == "success"


class TestVerifyOtp:
    async def test_missing_fields_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _verify_otp(mock_auth, "auth", {"phone_number": "+15551234567"})

    async def test_wrong_otp_raises_invalid_otp(self, mock_auth):
        with patch("kirak.auth.operations.verify_otp.verify_and_get_user",
                   AsyncMock(return_value=(False, None, "OTP is incorrect"))):
            with pytest.raises(AuthenticationError) as ei:
                await _verify_otp(mock_auth, "auth", {
                    "phone_number": "+15551234567", "otp": "000000"
                })
        assert ei.value.code == "INVALID_OTP"
        assert ei.value.status_code == 401

    async def test_success_returns_canonical_envelope_with_tokens(self, mock_auth):
        with patch("kirak.auth.operations.verify_otp.verify_and_get_user",
                   AsyncMock(return_value=(True, dict(_USER), ""))):
            result = await _verify_otp(mock_auth, "auth", {
                "phone_number": "+15551234567", "otp": "123456"
            })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        d = result["data"]
        assert set(d) == {"user", "accessToken", "refreshToken", "expiresIn"}
        assert d["user"]["user_id"] == 1


class TestOtpSignUp:
    """The first verify-otp for a new phone creates a user with no email."""

    def test_users_model_accepts_a_phone_only_user(self):
        models = json.loads((Path(auth_pkg.__file__).parent / "auth_models.json").read_text())
        data = {"phone_number": "+15551234567", "is_active": True, "role": "user"}
        assert ModelValidator.missing_required_fields(models["users"], data) == []

    async def test_new_phone_user_without_email_gets_tokens(self, mock_auth):
        created = {"id": 7, "phone_number": "+15551234567", "is_active": True, "role": "user"}
        with patch("kirak.auth.operations.verify_otp.verify_and_get_user",
                   AsyncMock(return_value=(True, created, ""))):
            result = await _verify_otp(mock_auth, "auth", {
                "phone_number": "+15551234567", "otp": "123456"
            })
        assert result["statusCode"] == 200
        assert result["data"]["user"]["email"] is None

    async def test_new_user_is_the_whole_row_not_just_the_id(self, mock_auth):
        row = {"id": 7, "email": None, "phone_number": "+15551234567", "role": "user", "is_active": True}
        mock_auth.kirak.fetch = AsyncMock(side_effect=[
            {"statusCode": 200, "data": []},
            {"statusCode": 200, "data": [row]},
        ])
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 7}})
        assert await get_or_create_user(mock_auth, "sms", "+15551234567") == row

    async def test_internal_error_is_not_echoed(self, mock_auth):
        with patch("kirak.auth.utils.redis_otp.RedisOtpStore.consume",
                   AsyncMock(side_effect=RuntimeError("db password=hunter2"))):
            ok, _, message = await verify_and_get_user(mock_auth, "sms", "+15551234567", "123456")
        assert not ok
        assert "hunter2" not in message
