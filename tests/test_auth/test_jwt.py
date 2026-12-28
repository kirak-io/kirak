"""Tests for kirak/auth/utils/jwt.py"""
import time
from datetime import datetime, timezone

import jwt
import pytest

from kirak.auth.utils.jwt import decode_token, generate_access_token, generate_refresh_token

_USER = {"id": 42, "email": "user@example.com", "role": "user"}


class TestGenerateAccessToken:
    def test_returns_string(self):
        token = generate_access_token(_USER)
        assert isinstance(token, str)
        assert len(token) > 20

    def test_payload_contains_expected_claims(self):
        token = generate_access_token(_USER)
        payload = jwt.decode(
            token,
            "test-secret-key-must-be-at-least-32-bytes!!",
            algorithms=["HS256"],
        )
        assert payload["sub"] == "42"
        assert payload["email"] == "user@example.com"
        assert payload["role"] == "user"
        assert payload["type"] == "access"
        assert "jti" in payload

    def test_token_is_not_expired(self):
        token = generate_access_token(_USER)
        payload = jwt.decode(
            token,
            "test-secret-key-must-be-at-least-32-bytes!!",
            algorithms=["HS256"],
        )
        assert payload["exp"] > time.time()

    def test_raises_without_secret(self, monkeypatch):
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        with pytest.raises(ValueError, match="KIRAK_AUTH_JWT_SECRET_KEY"):
            generate_access_token(_USER)


class TestGenerateRefreshToken:
    def test_returns_string(self):
        token = generate_refresh_token(_USER)
        assert isinstance(token, str)

    def test_type_claim_is_refresh(self):
        token = generate_refresh_token(_USER)
        payload = jwt.decode(
            token,
            "test-secret-key-must-be-at-least-32-bytes!!",
            algorithms=["HS256"],
        )
        assert payload["type"] == "refresh"

    def test_back_to_back_tokens_are_unique(self):
        # Without a jti claim, two refresh tokens issued for the same user in
        # the same second are byte-identical -> identical token_hash -> a
        # duplicate-key crash when both are persisted (login then refresh).
        a = generate_refresh_token(_USER)
        b = generate_refresh_token(_USER)
        assert a != b
        payload_a = jwt.decode(a, "test-secret-key-must-be-at-least-32-bytes!!", algorithms=["HS256"])
        payload_b = jwt.decode(b, "test-secret-key-must-be-at-least-32-bytes!!", algorithms=["HS256"])
        assert payload_a["jti"] != payload_b["jti"]

    def test_expiry_longer_than_access(self):
        access = generate_access_token(_USER)
        refresh = generate_refresh_token(_USER)
        access_payload = jwt.decode(
            access, "test-secret-key-must-be-at-least-32-bytes!!", algorithms=["HS256"]
        )
        refresh_payload = jwt.decode(
            refresh, "test-secret-key-must-be-at-least-32-bytes!!", algorithms=["HS256"]
        )
        assert refresh_payload["exp"] > access_payload["exp"]


class TestDecodeToken:
    def test_decodes_valid_access_token(self):
        token = generate_access_token(_USER)
        payload = decode_token(token, "access")
        assert payload["email"] == "user@example.com"
        assert payload["type"] == "access"

    def test_decodes_valid_refresh_token(self):
        token = generate_refresh_token(_USER)
        payload = decode_token(token, "refresh")
        assert payload["sub"] == "42"
        assert payload["type"] == "refresh"

    def test_rejects_access_token_as_refresh(self):
        token = generate_access_token(_USER)
        with pytest.raises(jwt.InvalidTokenError):
            decode_token(token, "refresh")

    def test_rejects_refresh_token_as_access(self):
        token = generate_refresh_token(_USER)
        with pytest.raises(jwt.InvalidTokenError):
            decode_token(token, "access")

    def test_rejects_expired_token(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_ACCESS_TOKEN_EXPIRE_HOURS", "0")
        # Generate with 0-hour expiry -- will be expired immediately (exp = now + 0)
        # Use PyJWT directly to create a past-expired token
        import os
        from datetime import timedelta
        payload = {
            "sub": "42",
            "email": "user@example.com",
            "role": "user",
            "type": "access",
            "jti": "test-jti",
            "exp": datetime.now(timezone.utc) - timedelta(seconds=10),
            "iat": datetime.now(timezone.utc) - timedelta(seconds=20),
        }
        secret = os.getenv("KIRAK_AUTH_JWT_SECRET_KEY", "")
        expired_token = jwt.encode(payload, secret, algorithm="HS256")
        with pytest.raises(jwt.ExpiredSignatureError):
            decode_token(expired_token, "access")

    def test_rejects_tampered_token(self):
        token = generate_access_token(_USER)
        tampered = token[:-5] + "XXXXX"
        with pytest.raises(jwt.InvalidTokenError):
            decode_token(tampered, "access")

    def test_rejects_token_signed_with_wrong_key(self):
        payload = {
            "sub": "42",
            "email": "user@example.com",
            "type": "access",
            "jti": "abc",
            "exp": int(time.time()) + 3600,
            "iat": int(time.time()),
        }
        wrong_token = jwt.encode(payload, "totally-different-wrong-key", algorithm="HS256")
        with pytest.raises(jwt.InvalidTokenError):
            decode_token(wrong_token, "access")
