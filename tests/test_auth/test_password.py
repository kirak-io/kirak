"""Tests for kirak/auth/utils/password.py"""
import json
from datetime import datetime, timezone, timedelta

import bcrypt
import pytest
from cryptography.fernet import Fernet

from kirak.auth.utils.password import (
    compare_passwords,
    hash_password,
    validate_password_requirements,
    validate_reset_token,
    verify_password,
)


class TestHashPassword:
    async def test_returns_bcrypt_hash(self):
        result = await hash_password("secret")
        assert result.startswith(("$2a$", "$2b$", "$2x$", "$2y$"))

    async def test_default_cost_factor_is_12(self):
        result = await hash_password("secret")
        assert result.startswith("$2b$12$")

    async def test_different_calls_produce_different_salts(self):
        h1 = await hash_password("secret")
        h2 = await hash_password("secret")
        assert h1 != h2

    async def test_produces_verifiable_hash(self):
        password = "my-password"
        hashed = await hash_password(password)
        assert bcrypt.checkpw(password.encode(), hashed.encode())


class TestVerifyPassword:
    async def test_correct_password_returns_true(self, test_password, test_bcrypt_hash):
        assert await verify_password(test_password, test_bcrypt_hash) is True

    async def test_wrong_password_returns_false(self, test_bcrypt_hash):
        assert await verify_password("wrong-password", test_bcrypt_hash) is False

    async def test_md5_hash_rejected(self):
        import hashlib
        md5_hash = hashlib.md5(b"password123").hexdigest()
        assert await verify_password("password123", md5_hash) is False

    async def test_empty_password_returns_false(self, test_bcrypt_hash):
        assert await verify_password("", test_bcrypt_hash) is False

    async def test_empty_hash_returns_false(self):
        assert await verify_password("password123", "") is False

    async def test_plain_text_hash_rejected(self):
        assert await verify_password("password123", "password123") is False

    async def test_sha256_hash_rejected(self):
        import hashlib
        sha_hash = hashlib.sha256(b"password123").hexdigest()
        assert await verify_password("password123", sha_hash) is False

    async def test_runs_off_the_event_loop(self):
        """A hash takes about 0.25 s; on the event loop it stopped every other request."""
        import asyncio

        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.005)
                ticks += 1

        task = asyncio.create_task(ticker())
        await hash_password("secret", rounds=12)
        task.cancel()
        assert ticks >= 5


class TestValidatePasswordRequirements:
    def test_valid_password_passes(self):
        ok, msg = validate_password_requirements("SecureP@ss1!")
        assert ok is True
        assert msg == ""

    def test_password_too_short_fails(self):
        ok, msg = validate_password_requirements("short")
        assert ok is False
        assert "12 characters" in msg

    def test_exactly_12_chars_passes(self):
        ok, _ = validate_password_requirements("Abcde1!xYzWq")
        assert ok is True


class TestMaximumLength:
    """bcrypt 5 raises on more than 72 bytes (4.x cut them off): refuse them before hashing."""

    def test_72_bytes_passes(self):
        password = "Abcde1!" + "x" * 65
        assert len(password.encode("utf-8")) == 72
        assert validate_password_requirements(password) == (True, "")

    def test_73_bytes_fails(self):
        ok, message = validate_password_requirements("Abcde1!" + "x" * 66)
        assert ok is False
        assert "72" in message

    def test_counts_utf8_bytes_not_characters(self):
        # 41 characters, but each "é" is 2 bytes: 75 bytes
        ok, message = validate_password_requirements("Abcde1!" + "é" * 34)
        assert ok is False
        assert "72" in message

    def test_applies_with_complexity_off(self):
        ok, _ = validate_password_requirements("x" * 73, complexity_enabled=False)
        assert ok is False

    async def test_every_accepted_password_can_be_hashed(self):
        password = "Abcde1!" + "x" * 65
        assert validate_password_requirements(password)[0] is True
        assert await verify_password(password, await hash_password(password, rounds=4)) is True

    async def test_a_longer_password_is_not_a_bcrypt_error(self):
        stored = await hash_password("Aa1!" + "x" * 68, rounds=4)
        assert await verify_password("Aa1!" + "x" * 68, stored) is True
        assert await verify_password("Aa1!" + "x" * 200, stored) is False


class TestSpecialCharacter:
    """Any character that is not a letter or a digit counts as special, and the message says so."""

    @pytest.mark.parametrize("password", [
        "Test-Passw0rd-xxxxxx",   # the password from the report: hyphens only
        "Test_Passw0rd_xxxxxx",
        "Test+Passw0rd+xxxxxx",
        "Test=Passw0rd/xxxxxx",
        "Test~Passw0rd~xxxxxx",
        "Test Passw0rd xxxxxx",   # a space
        "SecureP@ss1!!!",         # the characters that always counted
    ])
    def test_these_count_as_special(self, password):
        assert validate_password_requirements(password) == (True, "")

    @pytest.mark.parametrize("password", [
        "TestPassw0rdxxxxxx",     # letters and digits only
        "TestPassw0rdxxxxxx\u00e9",  # a non-ASCII letter is a letter, not a symbol
        "TestPassw0rd12345678",
    ])
    def test_letters_and_digits_alone_do_not(self, password):
        ok, message = validate_password_requirements(password)
        assert ok is False
        assert "special character" in message

    def test_the_message_says_what_counts_and_gives_examples(self):
        _, message = validate_password_requirements("TestPassw0rdxxxxxx")
        assert "not a letter or a digit" in message
        assert all(example in message for example in ("!", "-", "_", "+"))

    def test_the_other_rules_still_apply(self):
        assert validate_password_requirements("test-passw0rd-xxxxxx")[1].startswith("Password must contain at least one uppercase")
        assert validate_password_requirements("TEST-PASSW0RD-XXXXXX")[1].startswith("Password must contain at least one lowercase")
        assert validate_password_requirements("Test-Password-xxxxxx")[1].startswith("Password must contain at least one number")
        assert "12 characters" in validate_password_requirements("Te-1")[1]

    def test_with_complexity_off_only_the_length_applies(self):
        assert validate_password_requirements("testpasswordxxxxxx", complexity_enabled=False) == (True, "")


class TestComparePasswords:
    def test_matching_passwords(self):
        ok, msg = compare_passwords("secret", "secret")
        assert ok is True
        assert msg == ""

    def test_mismatched_passwords(self):
        ok, msg = compare_passwords("secret", "different")
        assert ok is False
        assert "do not match" in msg


class TestValidateResetToken:
    def _make_token(self, key: str, user_id: int = 1, email: str = "a@b.com",
                    expires_in_seconds: int = 3600) -> str:
        from cryptography.fernet import Fernet
        f = Fernet(key)
        data = {
            "user_id": user_id,
            "email": email,
            "exp": (datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds)).timestamp(),
        }
        return f.encrypt(json.dumps(data).encode()).decode()

    def test_valid_token_returns_data(self):
        key = Fernet.generate_key().decode()
        token = self._make_token(key)
        data, err = validate_reset_token(token, key)
        assert err == ""
        assert data["user_id"] == 1
        assert data["email"] == "a@b.com"

    def test_expired_token_returns_error(self):
        key = Fernet.generate_key().decode()
        token = self._make_token(key, expires_in_seconds=-1)
        data, err = validate_reset_token(token, key)
        assert data is None
        assert "expired" in err.lower()

    def test_wrong_key_returns_invalid(self):
        key1 = Fernet.generate_key().decode()
        key2 = Fernet.generate_key().decode()
        token = self._make_token(key1)
        data, err = validate_reset_token(token, key2)
        assert data is None
        assert "invalid" in err.lower()

    def test_garbage_token_returns_invalid(self):
        key = Fernet.generate_key().decode()
        data, err = validate_reset_token("notavalidtoken", key)
        assert data is None
        assert err != ""
