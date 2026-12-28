"""Tests for kirak/auth/utils/otp.py -- pure functions only."""
from datetime import datetime, timezone

from kirak.auth.utils.otp import generate_otp, get_otp_expiry, hash_otp


class TestGenerateOtp:
    def test_default_length_is_6(self):
        otp = generate_otp()
        assert len(otp) == 6

    def test_custom_length(self):
        assert len(generate_otp(8)) == 8

    def test_is_numeric(self):
        otp = generate_otp()
        assert otp.isdigit()

    def test_different_calls_produce_different_values(self):
        otps = {generate_otp() for _ in range(20)}
        assert len(otps) > 1  # very unlikely to get 20 identical OTPs


class TestHashOtp:
    def test_returns_64_char_hex(self):
        digest = hash_otp("123456", "+15550001")
        assert len(digest) == 64
        assert all(c in "0123456789abcdef" for c in digest)

    def test_deterministic(self):
        assert hash_otp("123456", "+15550001") == hash_otp("123456", "+15550001")

    def test_different_inputs_produce_different_hashes(self):
        assert hash_otp("000000", "+15550001") != hash_otp("111111", "+15550001")

    def test_not_a_plain_hash_of_the_code(self):
        """A plain SHA-256 of a 6-digit code can be written by anyone with Redis access,
        or recovered by trying every code."""
        import hashlib
        assert hash_otp("123456", "+15550001") != hashlib.sha256(b"123456").hexdigest()

    def test_bound_to_the_phone_and_purpose(self):
        sign_in = hash_otp("123456", "+15550001")
        assert sign_in != hash_otp("123456", "+15550002")
        assert sign_in != hash_otp("123456", "link:7:+15550001")

    def test_keyed_with_the_apps_secret(self, monkeypatch):
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "a" * 40)
        first = hash_otp("123456", "+15550001")
        monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "b" * 40)
        assert hash_otp("123456", "+15550001") != first


class TestGetOtpExpiry:
    def test_returns_future_datetime(self):
        expiry = get_otp_expiry()
        assert expiry > datetime.now(timezone.utc)

    def test_default_is_10_minutes(self):
        from datetime import timedelta
        before = datetime.now(timezone.utc)
        expiry = get_otp_expiry()
        after = datetime.now(timezone.utc)
        # Should be ~10 minutes in the future
        lower = before + timedelta(minutes=9, seconds=59)
        upper = after + timedelta(minutes=10, seconds=1)
        assert lower <= expiry <= upper

    def test_custom_minutes(self):
        from datetime import timedelta
        before = datetime.now(timezone.utc)
        expiry = get_otp_expiry(minutes=30)
        lower = before + timedelta(minutes=29, seconds=59)
        assert expiry >= lower
