"""Tests for kirak/auth/operations/register.py"""
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations.register import _register
from kirak.core.exceptions import KirakException, PermissionDenied, ValidationError


@pytest.fixture(autouse=True)
def verification_key(monkeypatch):
    """Register refuses without a verification key; MockAuth's link stub still fails."""
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())


class TestRegisterValidation:
    async def test_missing_email_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _register(mock_auth, "users", {"password": "password123"})

    async def test_missing_password_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _register(mock_auth, "users", {"email": "a@b.com"})

    async def test_invalid_email_format_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _register(mock_auth, "users", {
                "email": "not-an-email", "password": "password123"
            })

    async def test_short_password_raises_weak_password(self, mock_auth):
        with pytest.raises(KirakException) as ei:
            await _register(mock_auth, "users", {
                "email": "user@example.com", "password": "short"
            })
        assert ei.value.code == "WEAK_PASSWORD"
        assert ei.value.status_code == 400


class TestRegisterDuplicateEmail:
    async def test_duplicate_email_raises_409(self, mock_auth):
        mock_auth.kirak.configure("exists", {"data": {"exists": True}})
        with pytest.raises(KirakException) as ei:
            await _register(mock_auth, "users", {
                "email": "existing@example.com", "password": "StrongPass123!"
            })
        assert ei.value.code == "EMAIL_ALREADY_EXISTS"
        assert ei.value.status_code == 409


class TestRegisterExistsProbeResilience:
    async def test_probe_permission_denied_still_registers(self, mock_auth, monkeypatch):
        """A denied exists probe must not abort signup -- fall through to create."""
        mock_auth.kirak.configure(
            "exists", PermissionDenied("Role system not authorized to check existence of users")
        )
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 3}})
        result = await _register(mock_auth, "users", {
            "email": "probe@example.com", "password": "StrongPass123!"
        })
        assert result["statusCode"] == 200
        assert result["data"]["user"]["email"] == "probe@example.com"


class TestRegisterSuccess:
    async def test_successful_registration_returns_canonical_envelope(self, mock_auth, monkeypatch):
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 1}})
        result = await _register(mock_auth, "users", {
            "email": "new@example.com",
            "password": "StrongPass123!",
            "first_name": "New",
            "last_name": "User",
        })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        user = result["data"]["user"]
        assert user["email"] == "new@example.com"
        assert user["role"] == "user"
        assert user["is_verified"] is False
        assert result["data"]["verification_email_sent"] is False

    async def test_role_is_always_user(self, mock_auth, monkeypatch):
        """Role injection via payload must be blocked -- role must always be 'user'."""
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 2}})
        result = await _register(mock_auth, "users", {
            "email": "admin@example.com",
            "password": "StrongPass123!",
            "role": "admin",  # attacker-controlled field -- should be ignored
        })
        assert result["data"]["user"]["role"] == "user"

    async def test_no_kirak_instance_raises_500(self, mock_auth):
        mock_auth.kirak = None
        with pytest.raises(KirakException) as ei:
            await _register(mock_auth, "users", {
                "email": "user@example.com", "password": "StrongPass123!"
            })
        assert ei.value.status_code == 500


class TestRegisterRefusesWithoutVerificationLinks:
    """Email verification is always required, so a user who can never get a verification link
    could never sign in, so register refuses before creating anyone."""

    def _track_create(self, mock_auth):
        mock_auth.kirak.create = AsyncMock(return_value={"statusCode": 200, "data": {"id": 1}})

    async def test_no_base_url(self, mock_auth):
        mock_auth.kirak.manifest.base_url = ""
        self._track_create(mock_auth)
        with pytest.raises(KirakException) as ei:
            await _register(mock_auth, "users", {"email": "a@example.com", "password": "StrongPass123!"})
        assert ei.value.code == "CONFIGURATION_ERROR"
        assert "base_url" in ei.value.message
        mock_auth.kirak.create.assert_not_awaited()

    async def test_no_verification_key(self, mock_auth, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", "")
        self._track_create(mock_auth)
        with pytest.raises(KirakException) as ei:
            await _register(mock_auth, "users", {"email": "a@example.com", "password": "StrongPass123!"})
        assert ei.value.code == "CONFIGURATION_ERROR"
        assert "KIRAK_AUTH_VERIFICATION_KEY" in ei.value.message
        mock_auth.kirak.create.assert_not_awaited()


class TestRegisterToleratesNotificationFailure:
    async def test_verification_email_failure_does_not_block_registration(self, mock_auth):
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 5}})
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": "https://x/verify?token=abc"}}
        )
        mock_auth.notifications.send_email = AsyncMock(
            side_effect=KirakException("smtp down", code="EMAIL_ERROR", status_code=500)
        )
        result = await _register(mock_auth, "users", {
            "email": "new2@example.com",
            "password": "StrongPass123!",
            "first_name": "New",
        })
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["data"]["verification_email_sent"] is False

    async def test_verification_email_success_sets_flag_true(self, mock_auth):
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 6}})
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": "https://x/verify?token=abc"}}
        )
        mock_auth.notifications.send_email = AsyncMock(
            return_value={"statusCode": 200, "status": "success", "data": {}}
        )
        result = await _register(mock_auth, "users", {
            "email": "new3@example.com",
            "password": "StrongPass123!",
            "first_name": "New",
        })
        assert result["data"]["verification_email_sent"] is True


class TestVerificationLinkOnALocalApp:
    """A new project has no email set up, and login refuses an unverified user, so a
    developer could not sign in. When no email could be sent and base_url is a local address, the link
    is printed to the server console (the logs mask its token)."""

    LINK = "http://localhost:8000/auth/verify-email?token=abc.def.ghi"

    def _prepare(self, mock_auth, base_url, notifications=True):
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 7}})
        mock_auth.kirak.manifest.base_url = base_url
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": self.LINK}})
        if notifications:
            mock_auth.notifications.send_email = AsyncMock(
                side_effect=KirakException("smtp down", code="EMAIL_ERROR", status_code=500))
        else:
            mock_auth.notifications = None

    async def _register(self, mock_auth):
        return await _register(mock_auth, "users", {"email": "dev@example.com", "password": "StrongPass123!"})

    @pytest.mark.parametrize("base_url", ["http://localhost:8000", "http://127.0.0.1:8000", "http://[::1]:8000",
                                          "http://app.localhost"])
    async def test_printed_without_notifications(self, mock_auth, capsys, base_url):
        self._prepare(mock_auth, base_url, notifications=False)
        result = await self._register(mock_auth)
        assert result["data"]["verification_email_sent"] is False
        assert self.LINK in capsys.readouterr().err

    async def test_printed_when_the_email_fails(self, mock_auth, capsys):
        self._prepare(mock_auth, "http://localhost:8000")
        await self._register(mock_auth)
        assert self.LINK in capsys.readouterr().err

    @pytest.mark.parametrize("base_url", ["https://api.example.com", "http://localhost.example.com"])
    async def test_never_printed_for_a_public_app(self, mock_auth, capsys, base_url):
        self._prepare(mock_auth, base_url, notifications=False)
        await self._register(mock_auth)
        assert "token=" not in capsys.readouterr().err

    async def test_not_printed_when_the_email_is_sent(self, mock_auth, capsys):
        self._prepare(mock_auth, "http://localhost:8000")
        mock_auth.notifications.send_email = AsyncMock(return_value={"statusCode": 200, "status": "success"})
        await self._register(mock_auth)
        assert "token=" not in capsys.readouterr().err
