"""Contract tests for the password operations (change / request-reset / reset)."""
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations.change_password import _change_password
from kirak.auth.operations.request_reset_password import _request_reset_password
from kirak.auth.operations import request_reset_password as _rrp_mod
from kirak.auth.operations.reset_password import _reset_password
from kirak.auth.utils import token_revocation
from kirak.auth.utils.password import hash_password
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
)
from kirak.core.utils.redis_keys import redis_key

_STRONG = "SecureP@ss1word!"


class _RedisSpy:
    def __init__(self):
        self.deleted = []

    async def get(self, key):
        return None

    async def set(self, key, value, ex=None):
        pass

    async def delete(self, key):
        self.deleted.append(key)


@pytest.fixture(autouse=True)
def _no_timing_pad(monkeypatch):
    monkeypatch.setattr(_rrp_mod, "_MIN_RESPONSE_SECS", 0.0)


class TestChangePassword:
    async def test_no_current_user_raises_401(self, mock_auth):
        with pytest.raises(AuthenticationError):
            await _change_password(mock_auth, "auth", {
                "current_password": "x", "new_password": _STRONG, "confirm_password": _STRONG
            }, current_user=None)

    async def test_missing_fields_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _change_password(mock_auth, "auth", {}, current_user={"user_id": 1})

    async def test_weak_new_password_raises_weak_password(self, mock_auth):
        with pytest.raises(KirakException) as ei:
            await _change_password(mock_auth, "auth", {
                "current_password": "x", "new_password": "short", "confirm_password": "short"
            }, current_user={"user_id": 1})
        assert ei.value.code == "WEAK_PASSWORD"

    async def test_wrong_current_password_raises_401(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200, "data": [{"id": 1, "password": await hash_password("the-real-one")}]
        })
        with pytest.raises(AuthenticationError) as ei:
            await _change_password(mock_auth, "auth", {
                "current_password": "wrong", "new_password": _STRONG, "confirm_password": _STRONG
            }, current_user={"user_id": 1})
        assert ei.value.code == "INVALID_CREDENTIALS"

    async def test_success_returns_canonical_envelope(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200, "data": [{"id": 1, "password": await hash_password("the-real-one")}]
        })
        result = await _change_password(mock_auth, "auth", {
            "current_password": "the-real-one", "new_password": _STRONG, "confirm_password": _STRONG
        }, current_user={"user_id": 1})
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["data"] == {}

    async def test_revokes_refresh_tokens_but_not_api_keys(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {
            "statusCode": 200, "data": [{"id": 1, "password": await hash_password("the-real-one")}]
        })
        mock_auth.kirak.destroy = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 1}})
        await _change_password(mock_auth, "auth", {
            "current_password": "the-real-one", "new_password": _STRONG, "confirm_password": _STRONG
        }, current_user={"user_id": 1})
        assert [call.args for call in mock_auth.kirak.destroy.await_args_list] == [
            ("auth_tokens", {"user_id": 1, "token_type": "refresh"}),
            ("auth_tokens", {"user_id": 1, "token_type": "oauth_refresh"}),
            ("auth_oauth_grants", {"user_id": 1}),
        ]


class TestRequestResetPassword:
    async def test_missing_email_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _request_reset_password(mock_auth, "auth", {})

    async def test_unknown_email_returns_neutral_success(self, mock_auth):
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": []})
        result = await _request_reset_password(mock_auth, "auth", {"email": "ghost@example.com"})
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert "registered" in result["message"]


_KNOWN_USER = {"statusCode": 200, "data": [{"id": 1, "email": "user@example.com", "first_name": "A"}]}
_LINK_OK = {"success": True, "data": {"secure_link": "https://x/reset?token=abc"}}


def _known_user_with(mock_auth, send_email, link=_LINK_OK):
    mock_auth.kirak.configure("fetch:users", _KNOWN_USER)
    mock_auth.generate_verification_link = AsyncMock(return_value=link)
    mock_auth.notifications.send_email = send_email


async def _reset(mock_auth, email="user@example.com"):
    return await _request_reset_password(mock_auth, "auth", {"email": email})


class TestRequestResetPasswordNotificationFailure:
    """
    Every failure after the address lookup only happens for registered addresses,
    so it must be logged and answered exactly like a success -- otherwise the
    endpoint reveals which addresses are registered.
    """

    async def test_send_email_failure_is_logged_and_answered_neutrally(self, mock_auth, caplog):
        _known_user_with(mock_auth, AsyncMock(
            side_effect=KirakException("smtp down", code="EMAIL_ERROR", status_code=500)
        ))
        with caplog.at_level("ERROR", logger="kirak.test"):
            result = await _reset(mock_auth)
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["message"] == _rrp_mod._NEUTRAL_MSG
        assert any("smtp down" in r.message and "EMAIL_ERROR" in r.message for r in caplog.records)

    async def test_send_email_success_returns_canonical_envelope(self, mock_auth):
        _known_user_with(mock_auth, AsyncMock(
            return_value={"statusCode": 200, "status": "success", "data": {}}
        ))
        result = await _reset(mock_auth)
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["message"] == _rrp_mod._NEUTRAL_MSG
        mock_auth.notifications.send_email.assert_awaited_once()

    async def test_a_reset_request_for_a_user_is_audited(self, mock_auth, audit_events):
        _known_user_with(mock_auth, AsyncMock(return_value={"statusCode": 200, "status": "success", "data": {}}))
        await _reset(mock_auth)
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.password_reset_requested", "1")]

    async def test_link_generation_failure_is_logged_and_answered_neutrally(self, mock_auth, caplog):
        _known_user_with(mock_auth, AsyncMock(), link={"success": False, "error": "KEY_MISSING"})
        with caplog.at_level("ERROR", logger="kirak.test"):
            result = await _reset(mock_auth)
        assert result["message"] == _rrp_mod._NEUTRAL_MSG
        mock_auth.notifications.send_email.assert_not_awaited()
        assert any("KEY_MISSING" in r.message for r in caplog.records)

    async def test_link_generation_raising_is_answered_neutrally(self, mock_auth):
        _known_user_with(mock_auth, AsyncMock())
        mock_auth.generate_verification_link = AsyncMock(
            side_effect=KirakException("no key", code="VERIFICATION_KEY_NOT_CONFIGURED", status_code=500)
        )
        result = await _reset(mock_auth)
        assert result["message"] == _rrp_mod._NEUTRAL_MSG

    async def test_unexpected_error_while_sending_is_logged_and_answered_neutrally(self, mock_auth, caplog):
        _known_user_with(mock_auth, AsyncMock(side_effect=RuntimeError("boom")))
        with caplog.at_level("ERROR", logger="kirak.test"):
            result = await _reset(mock_auth)
        assert result["message"] == _rrp_mod._NEUTRAL_MSG
        assert any("boom" in r.message for r in caplog.records)

    async def test_notifications_module_missing_is_answered_neutrally(self, mock_auth):
        _known_user_with(mock_auth, AsyncMock())
        mock_auth.notifications = None
        result = await _reset(mock_auth)
        assert result["message"] == _rrp_mod._NEUTRAL_MSG


class TestRequestResetPasswordDoesNotRevealRegistration:
    async def test_every_outcome_returns_the_identical_response(self, mock_auth):
        """Unknown address, successful send, failed send, failed link: the caller sees the same thing."""
        mock_auth.kirak.configure("fetch:users", {"statusCode": 200, "data": []})
        unknown = await _reset(mock_auth, "ghost@example.com")

        _known_user_with(mock_auth, AsyncMock(return_value={"status": "success", "data": {}}))
        sent = await _reset(mock_auth)

        _known_user_with(mock_auth, AsyncMock(
            side_effect=KirakException("smtp down", code="EMAIL_ERROR", status_code=500)
        ))
        send_failed = await _reset(mock_auth)

        _known_user_with(mock_auth, AsyncMock(), link={"success": False, "error": "KEY_MISSING"})
        link_failed = await _reset(mock_auth)

        assert unknown == sent == send_failed == link_failed

    async def test_missing_email_is_still_a_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _request_reset_password(mock_auth, "auth", {"email": "  "})


class TestResetPassword:
    def _token(self, key, user_id=1, email="a@b.com", jti="jti-123", expires_in=3600):
        f = Fernet(key)
        data = {
            "user_id": user_id, "email": email, "jti": jti,
            "exp": (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).timestamp(),
        }
        return f.encrypt(json.dumps(data).encode()).decode()

    async def test_missing_fields_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _reset_password(mock_auth, "auth", {})

    async def test_weak_password_raises_weak_password(self, mock_auth):
        with pytest.raises(KirakException) as ei:
            await _reset_password(mock_auth, "auth", {
                "token": "t", "new_password": "short", "confirm_password": "short"
            })
        assert ei.value.code == "WEAK_PASSWORD"

    async def test_a_reset_is_audited(self, mock_auth, monkeypatch, audit_events):
        key = Fernet.generate_key().decode()
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", key)
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"id": 9, "user_id": 1}]})
        await _reset_password(mock_auth, "auth", {
            "token": self._token(key), "new_password": _STRONG, "confirm_password": _STRONG
        })
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.password_reset", "1")]

    async def test_bad_token_raises_invalid_reset_token(self, mock_auth, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        with pytest.raises(KirakException) as ei:
            await _reset_password(mock_auth, "auth", {
                "token": "not-a-real-token", "new_password": _STRONG, "confirm_password": _STRONG
            })
        assert ei.value.code == "INVALID_RESET_TOKEN"
        assert ei.value.status_code == 400

    async def test_success_returns_canonical_envelope(self, mock_auth, monkeypatch):
        key = Fernet.generate_key().decode()
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", key)
        token = self._token(key)
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200, "data": [{"id": 9, "user_id": 1}]
        })
        result = await _reset_password(mock_auth, "auth", {
            "token": token, "new_password": _STRONG, "confirm_password": _STRONG
        })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["data"] == {}

    async def test_reset_purges_the_api_key_cache(self, mock_auth, monkeypatch):
        key = Fernet.generate_key().decode()
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", key)
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://test")
        redis = _RedisSpy()
        monkeypatch.setattr(token_revocation, "get_redis_client", AsyncMock(return_value=redis))
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [
            {"id": 9, "user_id": 1, "token_hash": "key-hash", "token_type": "api_key"}]})
        await _reset_password(mock_auth, "auth", {
            "token": self._token(key), "new_password": _STRONG, "confirm_password": _STRONG
        })
        assert redis.deleted == [redis_key("apikey", "key-hash")]
