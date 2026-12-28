"""Tests for kirak/auth/operations/logout.py"""
import pytest

from kirak.auth.operations.logout import _logout
from kirak.core.exceptions import KirakException, ValidationError, NotFoundError


class TestLogoutValidation:
    async def test_missing_token_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _logout(mock_auth, "auth", {})

    async def test_invalid_logout_type_raises_validation_error(self, mock_auth):
        with pytest.raises(ValidationError):
            await _logout(mock_auth, "auth", {"token": "abc", "logout_type": "nonsense"})

    async def test_no_kirak_instance_raises_500(self, mock_auth):
        mock_auth.kirak = None
        with pytest.raises(KirakException) as ei:
            await _logout(mock_auth, "auth", {"token": "abc"})
        assert ei.value.status_code == 500


class TestLogoutTokenNotFound:
    async def test_unknown_token_raises_not_found(self, mock_auth):
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": []})
        with pytest.raises(NotFoundError):
            await _logout(mock_auth, "auth", {"token": "unknown-token"})


class TestLogoutSuccess:
    async def test_single_logout_returns_canonical_envelope(self, mock_auth):
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_hash": "h"}]
        })
        mock_auth.kirak.configure("destroy:auth_tokens", {
            "statusCode": 200, "data": {"deleted_count": 1}
        })
        result = await _logout(mock_auth, "auth", {"token": "valid-token", "logout_type": "single"})
        assert result["statusCode"] == 200
        assert result["status"] == "success"
        assert result["data"]["deleted_tokens"] == 1
        assert result["data"]["logout_type"] == "single"

    async def test_a_logout_is_audited(self, mock_auth, audit_events):
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_hash": "h"}]})
        mock_auth.kirak.configure("destroy:auth_tokens", {"statusCode": 200, "data": {"deleted_count": 1}})
        await _logout(mock_auth, "auth", {"token": "valid-token", "logout_type": "single"})
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.logout", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]

    async def test_no_tokens_deleted_raises_not_found(self, mock_auth):
        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]
        })
        mock_auth.kirak.configure("destroy:auth_tokens", {
            "statusCode": 200, "data": {"deleted_count": 0}
        })
        with pytest.raises(NotFoundError):
            await _logout(mock_auth, "auth", {"token": "valid-token"})


class TestLogoutKeepsApiKeys:
    """Logging out of every device deletes refresh tokens only: API keys are not sessions."""

    @pytest.mark.parametrize("logout_type,expected_where", [
        ("all", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_type": "refresh"}),
        ("others", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_type": "refresh", "token_hash__ne": "HASH"}),
    ])
    async def test_deletes_only_refresh_tokens(self, mock_auth, logout_type, expected_where):
        import hashlib
        from unittest.mock import AsyncMock

        token_hash = hashlib.sha256(b"refresh-token").hexdigest()
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]})
        mock_auth.kirak.destroy = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 2}})
        await _logout(mock_auth, "auth", {"token": "refresh-token", "logout_type": logout_type})
        where = {k: (token_hash if v == "HASH" else v) for k, v in expected_where.items()}
        # Logging out everywhere disconnects the apps connected to the MCP servers too
        user = {"user_id": where["user_id"]}
        ended_apps = [("auth_tokens", {**user, "token_type": "oauth_refresh"}), ("auth_oauth_grants", user)]
        ended_apps = ended_apps if logout_type == "all" else []
        # Rotated refresh tokens first, then the live ones (which the response counts)
        assert [c.args for c in mock_auth.kirak.destroy.await_args_list] == [
            ("auth_tokens", {**where, "rotated_at__is_not_null": True}),
            ("auth_tokens", {**where, "rotated_at__is_null": True}),
        ] + ended_apps


class TestLogoutBySession:
    """A refresh token's session is its family, so logout works on whole families."""

    @pytest.mark.parametrize("logout_type,expected_where", [
        ("single", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "family_id": "fam-1"}),
        ("others", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_type": "refresh", "family_id__ne": "fam-1"}),
    ])
    async def test_uses_the_family(self, mock_auth, logout_type, expected_where):
        from unittest.mock import AsyncMock

        mock_auth.kirak.configure("fetch:auth_tokens", {
            "statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "family_id": "fam-1"}]})
        mock_auth.kirak.destroy = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 1}})
        await _logout(mock_auth, "auth", {"token": "refresh-token", "logout_type": logout_type})
        assert mock_auth.kirak.destroy.await_args_list[-1].args == (
            "auth_tokens", {**expected_where, "rotated_at__is_null": True})


class TestLogoutEndsTheSessionOnly:
    """Logout deletes the session's refresh tokens and writes nothing else: there is no
    per-request revocation, so the access token works until it expires."""

    def _setup(self, mock_auth, monkeypatch):
        from unittest.mock import MagicMock
        from starlette.requests import Request
        from kirak.auth.utils.jwt import generate_access_token

        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        access = generate_access_token({"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "u@example.com", "role": "user"})
        request = Request({"type": "http", "method": "POST", "path": "/auth/logout",
                           "headers": [(b"authorization", f"Bearer {access}".encode())]})
        monkeypatch.setattr("kirak.core.context.get_request_context", lambda: request)
        mock_auth.config = MagicMock(jwt_secret_key="test-secret-key-must-be-at-least-32-bytes!!")
        mock_auth.kirak.configure("fetch:auth_tokens", {"statusCode": 200, "data": [{"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}]})
        mock_auth.kirak.configure("destroy:auth_tokens", {"statusCode": 200, "data": {"deleted_count": 1}})
        return access

    async def test_only_the_session_is_deleted(self, mock_auth, monkeypatch):
        self._setup(mock_auth, monkeypatch)
        writes = []
        create, destroy = mock_auth.kirak.create, mock_auth.kirak.destroy

        async def tracked_create(model, *args, **kwargs):
            writes.append(("create", model))
            return await create(model, *args, **kwargs)

        async def tracked_destroy(model, *args, **kwargs):
            writes.append(("destroy", model))
            return await destroy(model, *args, **kwargs)

        mock_auth.kirak.create, mock_auth.kirak.destroy = tracked_create, tracked_destroy
        result = await _logout(mock_auth, "auth", {"token": "refresh-token"})
        assert result["statusCode"] == 200
        assert writes == [("destroy", "auth_tokens"), ("destroy", "auth_tokens")]

    async def test_the_access_token_still_authenticates_until_it_expires(self, mock_auth, monkeypatch):
        from kirak.auth.operations.get_current_user import _authenticate_token

        access = self._setup(mock_auth, monkeypatch)
        await _logout(mock_auth, "auth", {"token": "refresh-token"})
        caller = await _authenticate_token(mock_auth, "auth", access)
        assert caller["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
