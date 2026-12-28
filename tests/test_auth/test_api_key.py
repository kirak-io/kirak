"""Tests for API key generation, hashing, and auth flow."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.auth.utils.api_key import generate_api_key, hash_api_key, is_well_formed_api_key, verify_api_key
from kirak.core.exceptions import AuthenticationError, PermissionDenied, ValidationError


# ---------------------------------------------------------------------------
# generate / hash / verify utilities
# ---------------------------------------------------------------------------

class TestGenerateApiKey:
    def test_returns_three_strings(self):
        raw, hsh, prefix = generate_api_key()
        assert isinstance(raw, str)
        assert isinstance(hsh, str)
        assert isinstance(prefix, str)

    def test_raw_key_is_kirak_prefix_base62_body_and_checksum(self):
        raw, _, _ = generate_api_key()
        assert re.fullmatch(r"kirak_[0-9A-Za-z]{49}", raw)

    def test_prefix_is_first_14_chars(self):
        raw, _, prefix = generate_api_key()
        assert prefix == raw[:14]

    def test_generated_key_is_well_formed(self):
        raw, _, _ = generate_api_key()
        assert is_well_formed_api_key(raw)

    def test_changed_character_fails_the_checksum(self):
        raw, _, _ = generate_api_key()
        flipped = "B" if raw[10] == "A" else "A"
        assert not is_well_formed_api_key(raw[:10] + flipped + raw[11:])

    @pytest.mark.parametrize("value", [
        "", "kk_" + "a" * 64, "kirak_", "kirak_" + "a" * 48, "kirak_" + "a" * 50, "kirak_" + "-" * 49,
    ])
    def test_malformed_keys_are_rejected(self, value):
        assert not is_well_formed_api_key(value)

    def test_hash_is_64_hex_chars(self):
        _, hsh, _ = generate_api_key()
        assert len(hsh) == 64
        assert all(c in "0123456789abcdef" for c in hsh)

    def test_two_keys_are_unique(self):
        raw1, _, _ = generate_api_key()
        raw2, _, _ = generate_api_key()
        assert raw1 != raw2

    def test_hash_verifies_correctly(self):
        raw, hsh, _ = generate_api_key()
        assert verify_api_key(raw, hsh) is True

    def test_wrong_key_does_not_verify(self):
        raw, hsh, _ = generate_api_key()
        assert verify_api_key("kirak_wrong_key", hsh) is False

    def test_same_raw_key_produces_same_hash(self):
        raw, _, _ = generate_api_key()
        h1 = hash_api_key(raw)
        h2 = hash_api_key(raw)
        assert h1 == h2

    def test_hash_differs_between_keys(self):
        raw1, h1, _ = generate_api_key()
        raw2, h2, _ = generate_api_key()
        assert h1 != h2


class TestApiKeySecret:
    """KIRAK_AUTH_API_KEY_SECRET keys the API key hash, so rotating the JWT secret does not
    invalidate API keys. Without it the JWT secret is used, as before."""

    def test_hash_uses_the_api_key_secret(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        raw, hsh, _ = generate_api_key()
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "a-rotated-jwt-secret-of-at-least-32-bytes")
        assert hash_api_key(raw) == hsh

    def test_hash_falls_back_to_the_jwt_secret(self, monkeypatch):
        monkeypatch.delenv("KIRAK_AUTH_API_KEY_SECRET", raising=False)
        raw, hsh, _ = generate_api_key()
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        assert hash_api_key(raw) != hsh

    @staticmethod
    def _startup_warnings(monkeypatch, caplog, count):
        from cryptography.fernet import Fernet
        import kirak.auth.utils.api_key as api_key_mod
        from kirak.auth.auth import Auth
        monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
        monkeypatch.setattr(api_key_mod, "_secret_warned", False)
        with caplog.at_level("WARNING", logger="kirak.auth.utils.api_key"):
            for _ in range(count):
                Auth()
        return [r for r in caplog.records if "KIRAK_AUTH_API_KEY_SECRET" in r.getMessage()]

    def test_startup_warns_once_when_unset(self, monkeypatch, caplog):
        monkeypatch.delenv("KIRAK_AUTH_API_KEY_SECRET", raising=False)
        assert len(self._startup_warnings(monkeypatch, caplog, 2)) == 1

    def test_startup_does_not_warn_when_set(self, monkeypatch, caplog):
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        assert self._startup_warnings(monkeypatch, caplog, 1) == []


# ---------------------------------------------------------------------------
# create_api_key operation
# ---------------------------------------------------------------------------

class TestCreateApiKey:
    def _make_auth(self):
        auth = MagicMock()
        auth.logger = MagicMock()
        auth.kirak = MagicMock()
        auth.kirak.create = AsyncMock(return_value={"statusCode": 200, "data": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"}})
        return auth

    @pytest.mark.asyncio
    async def test_creates_key_and_returns_raw_key_once(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {"name": "Test Key", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
        result = await _create_api_key(auth, "auth", params, {})
        assert result["status"] == "success"
        assert result["statusCode"] == 200
        api_key = result["data"]["api_key"]
        assert api_key.startswith("kirak_")
        assert result["data"]["key_prefix"] == api_key[:14]
        # Verify the stored hash matches the returned raw key
        stored_hash = auth.kirak.create.call_args[0][1]["token_hash"]
        assert verify_api_key(api_key, stored_hash)

    @pytest.mark.asyncio
    async def test_rejects_when_caller_missing(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        with pytest.raises(AuthenticationError):
            await _create_api_key(auth, "auth", {}, {})

    @pytest.mark.asyncio
    async def test_non_admin_cannot_create_for_other_user(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {
            "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063",
            "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"},
        }
        with pytest.raises(PermissionDenied):
            await _create_api_key(auth, "auth", params, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_admin_can_create_for_other_user(self, role):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {
            "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063",
            "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": role},
        }
        result = await _create_api_key(auth, "auth", params, {})
        assert result["status"] == "success"
        call_data = auth.kirak.create.call_args[0][1]
        assert call_data["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"
        assert call_data["token_type"] == "api_key"

    @pytest.mark.asyncio
    async def test_token_hash_not_in_response(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
        result = await _create_api_key(auth, "auth", params, {})
        assert "token_hash" not in result.get("data", {})

    @pytest.mark.asyncio
    async def test_default_expiry_is_stored_as_datetime(self):
        # MySQL DATETIME rejects ISO strings with "T" and an offset; the driver needs a datetime.
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        result = await _create_api_key(auth, "auth", {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})
        stored = auth.kirak.create.call_args[0][1]["expires_at"]
        assert isinstance(stored, datetime)
        assert timedelta(days=364) < stored - datetime.now(timezone.utc) <= timedelta(days=365)
        assert result["data"]["expires_at"] == stored.isoformat()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("given,expected", [
        ("2027-12-31T23:59:59Z", datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone.utc)),
        ("2027-12-31T23:59:59+05:30", datetime(2027, 12, 31, 18, 29, 59, tzinfo=timezone.utc)),
        ("2027-12-31T23:59:59", datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone.utc)),
    ])
    async def test_given_expiry_is_stored_as_utc_datetime(self, given, expected):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {"expires_at": given, "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
        await _create_api_key(auth, "auth", params, {})
        stored = auth.kirak.create.call_args[0][1]["expires_at"]
        assert stored == expected
        assert stored.utcoffset() == timedelta(0)

    @pytest.mark.asyncio
    async def test_invalid_expiry_is_rejected_before_insert(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        params = {"expires_at": "next year", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
        with pytest.raises(ValidationError):
            await _create_api_key(auth, "auth", params, {})
        auth.kirak.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_response_includes_inserted_id(self):
        from kirak.auth.operations.create_api_key import _create_api_key
        auth = self._make_auth()
        result = await _create_api_key(auth, "auth", {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})
        assert result["data"]["id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"


# ---------------------------------------------------------------------------
# list_api_keys operation
# ---------------------------------------------------------------------------

class TestListApiKeys:
    def _make_auth(self, rows=None):
        auth = MagicMock()
        auth.logger = MagicMock()
        auth.kirak = MagicMock()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        default_row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "name": "App Key", "key_prefix": "kk_abcdefgh",
                       "expires_at": None, "last_used_at": None, "created_at": now}
        auth.kirak.fetch = AsyncMock(return_value={
            "statusCode": 200,
            "data": rows if rows is not None else [default_row],
        })
        return auth

    @pytest.mark.asyncio
    async def test_returns_keys_without_hash(self):
        from kirak.auth.operations.list_api_keys import _list_api_keys
        auth = self._make_auth()
        params = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}
        result = await _list_api_keys(auth, "auth", params, {})
        assert result["status"] == "success"
        for key in result["data"]:
            assert "token_hash" not in key

    @pytest.mark.asyncio
    async def test_rejects_unauthenticated(self):
        from kirak.auth.operations.list_api_keys import _list_api_keys
        auth = self._make_auth()
        with pytest.raises(AuthenticationError):
            await _list_api_keys(auth, "auth", {}, {})

    @pytest.mark.asyncio
    async def test_dates_fetched_as_strings_are_returned(self):
        # kirak.fetch serializes DATETIME columns to ISO strings.
        from kirak.auth.operations.list_api_keys import _list_api_keys
        row = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "name": "App Key", "key_prefix": "kk_abcdefgh", "expires_at": "2027-12-31T23:59:59",
               "last_used_at": "2026-09-29T06:00:00", "created_at": "2026-09-01T10:00:00"}
        auth = self._make_auth(rows=[row])
        params = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}
        result = await _list_api_keys(auth, "auth", params, {})
        key = result["data"][0]
        assert key["expires_at"] == "2027-12-31T23:59:59+00:00"
        assert key["last_used_at"] == "2026-09-29T06:00:00+00:00"
        assert key["created_at"] == "2026-09-01T10:00:00+00:00"

    @pytest.mark.asyncio
    async def test_non_admin_cannot_list_other_user_keys(self):
        from kirak.auth.operations.list_api_keys import _list_api_keys
        auth = self._make_auth()
        params = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"}
        with pytest.raises(PermissionDenied):
            await _list_api_keys(auth, "auth", params, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_admin_can_list_other_user_keys(self, role):
        from kirak.auth.operations.list_api_keys import _list_api_keys
        auth = self._make_auth()
        params = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": role}, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063"}
        result = await _list_api_keys(auth, "auth", params, {})
        assert result["status"] == "success"


class TestRevokeApiKey:
    def _make_auth(self, row=None):
        auth = MagicMock()
        auth.logger = MagicMock()
        auth.kirak = MagicMock()
        auth.kirak.fetch = AsyncMock(return_value={
            "statusCode": 200, "data": [row] if row else []
        })
        auth.kirak.destroy = AsyncMock(return_value={"statusCode": 200, "data": {"deleted_count": 1}})
        return auth

    @pytest.mark.asyncio
    async def test_unauthenticated_raises(self):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        with pytest.raises(AuthenticationError):
            await _revoke_api_key(self._make_auth(), "auth", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {})

    @pytest.mark.asyncio
    async def test_missing_param_raises_validation_error(self):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        from kirak.core.exceptions import ValidationError
        with pytest.raises(ValidationError):
            await _revoke_api_key(self._make_auth(), "auth",
                                  {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})

    @pytest.mark.asyncio
    async def test_unknown_key_raises_not_found(self):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        from kirak.core.exceptions import NotFoundError
        with pytest.raises(NotFoundError):
            await _revoke_api_key(self._make_auth(row=None), "auth",
                                  {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})

    @pytest.mark.asyncio
    async def test_success_returns_canonical_envelope(self):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        auth = self._make_auth(row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_hash": "h"})
        result = await _revoke_api_key(auth, "auth",
                                       {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})
        assert result["status"] == "success"
        assert result["data"]["id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005"

    @pytest.mark.asyncio
    async def test_a_revocation_is_audited(self, audit_events):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        auth = self._make_auth(row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "token_hash": "h"})
        await _revoke_api_key(auth, "auth", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})
        assert [(e["event_type"], e["actor_id"]) for e in audit_events] == [("auth.api_key_revoked", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")]
        assert json.loads(audit_events[0]["metadata"]) == {"key_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "key_owner_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}

    @pytest.mark.asyncio
    async def test_non_admin_cannot_revoke_other_user_key(self):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        auth = self._make_auth(row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "token_hash": "h"})
        with pytest.raises(PermissionDenied):
            await _revoke_api_key(auth, "auth",
                                  {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["admin", "system"])
    async def test_admin_can_revoke_other_user_key(self, role):
        from kirak.auth.operations.revoke_api_key import _revoke_api_key
        auth = self._make_auth(row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0063", "token_hash": "h"})
        result = await _revoke_api_key(auth, "auth",
                                       {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": role}}, {})
        assert result["status"] == "success"


# ---------------------------------------------------------------------------
# API key lookup + Redis cache
# ---------------------------------------------------------------------------

class TestGetCurrentUserByApiKey:
    # sentinel: no token_row argument -> use default valid token
    _NO_TOKEN = object()

    def _make_auth(self, user_row=None, token_row=_NO_TOKEN):
        auth = MagicMock()
        auth.logger = MagicMock()
        auth.kirak = MagicMock()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        _default_token = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "expires_at": None}
        _default_user = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "user@example.com", "role": "user", "created_at": now}
        _token = _default_token if token_row is TestGetCurrentUserByApiKey._NO_TOKEN else token_row

        async def _fake_fetch(model, where=None, **options):
            params = {**(where or {}), **options}
            if model == "auth_tokens":
                return {"statusCode": 200, "data": [_token] if _token is not None else []}
            return {"statusCode": 200, "data": [user_row or _default_user]}

        auth.kirak.fetch = AsyncMock(side_effect=_fake_fetch)
        auth.kirak.update = AsyncMock(return_value={"statusCode": 200})
        return auth

    @pytest.mark.asyncio
    async def test_valid_key_returns_current_user(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, hsh, prefix = generate_api_key()
        auth = self._make_auth()
        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value=""):
            result = await _get_current_user_by_api_key(auth, raw)
        assert result is not None
        assert result["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"
        assert result["role"] == "user"
        assert result["status_code"] == 200

    @pytest.mark.asyncio
    async def test_lookup_uses_only_the_current_hash(self, monkeypatch):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        raw, hsh, _ = generate_api_key()
        auth = self._make_auth()
        with patch("kirak.auth.operations.get_current_user.run_in_background"):
            await _get_current_user_by_api_key(auth, raw)
        token_params = next(c.args[1] for c in auth.kirak.fetch.call_args_list if c.args[0] == "auth_tokens")
        assert token_params["token_hash"] == hsh
        assert "token_hash__in" not in token_params
        assert token_params["token_type"] == "api_key"

    @pytest.mark.asyncio
    async def test_key_is_cached_under_its_hash(self, monkeypatch):
        # revoke_api_key purges kirak:apikey:<stored token_hash>, so the cache must use it
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        raw, hsh, _ = generate_api_key()
        auth = self._make_auth(token_row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "expires_at": None, "token_hash": hsh})
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=None)
        with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_client)):
            with patch("kirak.auth.operations.get_current_user.run_in_background"):
                result = await _get_current_user_by_api_key(auth, raw)
        assert result is not None
        assert mock_client.set.call_args[0][0] == f"kirak:apikey:{hsh}"

    @pytest.mark.asyncio
    async def test_a_jwt_secret_hash_is_not_read_once_the_api_key_secret_is_set(self, monkeypatch):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://localhost")
        monkeypatch.delenv("KIRAK_AUTH_API_KEY_SECRET", raising=False)
        raw, jwt_secret_hash, _ = generate_api_key()
        monkeypatch.setenv("KIRAK_AUTH_API_KEY_SECRET", "api-key-secret")
        auth = self._make_auth(token_row=None)
        cached = json.dumps({"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "user@example.com", "role": "user"})
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=lambda k: cached if k == f"kirak:apikey:{jwt_secret_hash}" else None)
        with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_client)):
            result = await _get_current_user_by_api_key(auth, raw)
        assert result is None

    @pytest.mark.asyncio
    async def test_expired_key_returns_none(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
        auth = self._make_auth(token_row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "expires_at": past})
        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value=""):
            result = await _get_current_user_by_api_key(auth, raw)
        assert result is None

    @pytest.mark.asyncio
    async def test_key_with_a_bad_checksum_is_refused_without_a_lookup(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        tampered = raw[:-1] + ("A" if raw[-1] != "A" else "B")
        auth = self._make_auth()
        result = await _get_current_user_by_api_key(auth, tampered)
        assert result is None
        auth.kirak.fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_key_returns_none(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        auth = self._make_auth(token_row=None)
        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value=""):
            result = await _get_current_user_by_api_key(auth, raw)
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("expires_at,valid", [("2999-12-31T23:59:59", True), ("2000-01-01T00:00:00", False)])
    async def test_expiry_fetched_as_string_is_checked(self, expires_at, valid):
        # kirak.fetch serializes DATETIME columns to ISO strings.
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        auth = self._make_auth(token_row={"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "expires_at": expires_at})
        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value=""):
            result = await _get_current_user_by_api_key(auth, raw)
        assert (result is not None) == valid

    @pytest.mark.asyncio
    async def test_redis_cache_hit_skips_db(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        from kirak.auth.operations.get_current_user import _signed_cache_entry
        from kirak.auth.utils.api_key import hash_api_key
        raw, hsh, _ = generate_api_key()
        auth = self._make_auth()

        mock_client = AsyncMock()

        # The patch replaces os.getenv everywhere, the app's secret included, so sign inside it.
        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value="redis://localhost"):
            mock_client.get = AsyncMock(return_value=json.dumps(_signed_cache_entry(
                hash_api_key(raw), {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "user@example.com", "role": "user"})))
            with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_client)):
                result = await _get_current_user_by_api_key(auth, raw)

        assert result["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"
        # DB should NOT have been called
        auth.kirak.fetch.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("forge", ["unsigned", "raised_role", "other_key"])
    async def test_a_forged_cache_entry_is_ignored(self, forge):
        """Someone who can write Redis cannot raise a key's role or move an entry between keys."""
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key, _signed_cache_entry
        from kirak.auth.utils.api_key import hash_api_key
        raw, _, _ = generate_api_key()
        auth = self._make_auth()
        entry = {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "email": "user@example.com", "role": "user"}
        mock_client = AsyncMock()

        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value="redis://localhost"):
            if forge == "unsigned":
                cached = {**entry, "role": "admin"}
            elif forge == "raised_role":
                cached = {**_signed_cache_entry(hash_api_key(raw), entry), "role": "admin"}
            else:
                cached = _signed_cache_entry(hash_api_key(generate_api_key()[0]), {**entry, "role": "admin"})
            mock_client.get = AsyncMock(return_value=json.dumps(cached))
            with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_client)):
                result = await _get_current_user_by_api_key(auth, raw)

        mock_client.get.assert_awaited()   # the forged entry was read
        auth.kirak.fetch.assert_called()   # the database decides, not the forged entry
        assert result is None or result.get("role") != "admin"

    @pytest.mark.asyncio
    async def test_result_cached_in_redis_on_db_hit(self):
        from kirak.auth.operations.get_current_user import _get_current_user_by_api_key
        raw, _, _ = generate_api_key()
        auth = self._make_auth()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=None)  # cache miss
        mock_client.set = AsyncMock()

        with patch("kirak.auth.operations.get_current_user.os.getenv", return_value="redis://localhost"):
            with patch("kirak.auth.utils.redis_client.get_redis_client", AsyncMock(return_value=mock_client)):
                with patch("kirak.auth.operations.get_current_user.run_in_background"):
                    result = await _get_current_user_by_api_key(auth, raw)

        assert result is not None
        mock_client.set.assert_called_once()
        cache_key_arg = mock_client.set.call_args[0][0]
        assert cache_key_arg.startswith("kirak:apikey:")


# ---------------------------------------------------------------------------
# Bearer routing in get_auth_dependency: a JWT or an API key, by prefix
# ---------------------------------------------------------------------------

class TestAuthDependencyRouting:
    def _make_request(self, headers_dict):
        request = MagicMock()
        request.state.kirak_oauth_tokens = None
        request.headers = MagicMock()
        request.headers.get = lambda k, default="": headers_dict.get(k, default)
        request.cookies = {}
        return request

    def _make_auth(self):
        auth = MagicMock()
        auth.logger = MagicMock()
        return auth

    @pytest.mark.asyncio
    async def test_a_bearer_jwt_goes_to_jwt_auth(self):
        from kirak.auth.operations.get_current_user import get_auth_dependency
        jwt_user = {"success": True, "data": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}, "status_code": 200}
        with patch("kirak.auth.operations.get_current_user._authenticate_bearer", AsyncMock(return_value=jwt_user)):
            with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key", AsyncMock()) as mock_api:
                request = self._make_request({"authorization": "Bearer some.jwt.token"})
                result = await get_auth_dependency(self._make_auth())(None, request)
        mock_api.assert_not_called()
        assert result["data"]["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"

    @pytest.mark.asyncio
    async def test_a_bearer_api_key_goes_to_key_auth(self):
        from kirak.auth.operations.get_current_user import get_auth_dependency
        raw, _, _ = generate_api_key()
        api_user = {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a", "role": "user", "email": "u@example.com", "token": None, "status_code": 200}
        with patch("kirak.auth.operations.get_current_user._authenticate_bearer", AsyncMock()) as mock_jwt:
            with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key",
                       AsyncMock(return_value=api_user)) as mock_api:
                request = self._make_request({"authorization": f"Bearer {raw}"})
                result = await get_auth_dependency(self._make_auth())(None, request)
        mock_jwt.assert_not_called()
        assert mock_api.await_args.args[1] == raw
        assert result["user_id"] == "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"

    @pytest.mark.asyncio
    async def test_the_x_api_key_header_is_not_read(self):
        from kirak.auth.operations.get_current_user import get_auth_dependency
        raw, _, _ = generate_api_key()
        with patch("kirak.auth.operations.get_current_user._get_current_user_by_api_key", AsyncMock()) as mock_api:
            with patch("kirak.auth.operations.get_current_user.cookie_token", return_value=None):
                request = self._make_request({"x-api-key": raw})
                result = await get_auth_dependency(self._make_auth())(None, request)
        mock_api.assert_not_called()
        assert result["role"] == "guest"

    @pytest.mark.asyncio
    async def test_a_malformed_bearer_api_key_is_401(self):
        from kirak.auth.operations.get_current_user import get_auth_dependency
        auth = self._make_auth()
        auth.kirak = MagicMock()
        auth.kirak.fetch = AsyncMock()
        request = self._make_request({"authorization": "Bearer kirak_not-a-real-key"})
        with pytest.raises(AuthenticationError) as exc:
            await get_auth_dependency(auth)(None, request)
        assert exc.value.code == "INVALID_API_KEY"
        auth.kirak.fetch.assert_not_called()

