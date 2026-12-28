"""A null, number, list or object where an auth operation reads a string is a 400, not a 500."""
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from kirak.auth.operations.change_password import _change_password
from kirak.auth.operations.create_api_key import _create_api_key
from kirak.auth.operations.generate_verification_link import _generate_verification_link
from kirak.auth.operations.login import _login
from kirak.auth.operations.logout import _logout
from kirak.auth.operations.refresh_token import _refresh_token
from kirak.auth.operations.register import _register
from kirak.auth.operations.request_otp import _request_otp
from kirak.auth.operations.request_reset_password import _request_reset_password
from kirak.auth.operations.reset_password import _reset_password
from kirak.auth.operations.revoke_api_key import _revoke_api_key
from kirak.auth.operations.verify_email import _verify_email
from kirak.auth.operations.verify_otp import _verify_otp
from kirak.auth.utils.validation import string_param, text_param
from kirak.core.exceptions import ValidationError
from tests.test_auth.test_route_client_info import _app, _no_rate_limit

_CALLER = {"_kirak_caller": {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}}
_PASSWORDS = {"current_password": "Old-pass1", "new_password": "New-pass1", "confirm_password": "New-pass1"}

# (operation, valid params, key that must be a string)
CASES = [
    (_register, {"email": "a@b.com", "password": "Passw0rd!"}, key)
    for key in ("email", "password", "first_name", "last_name")
] + [
    (_login, {"email": "a@b.com", "password": "Passw0rd!"}, key)
    for key in ("password", "device_token", "mfa_code")
] + [
    (_logout, {"token": "t"}, "token"),
    (_logout, {"token": "t"}, "logout_type"),
    (_refresh_token, {"refreshToken": "r"}, "refreshToken"),
    (_request_otp, {"phone_number": "+15550001111"}, "phone_number"),
    (_verify_otp, {"phone_number": "+15550001111", "otp": "123456"}, "phone_number"),
    (_verify_otp, {"phone_number": "+15550001111", "otp": "123456"}, "otp"),
    (_verify_email, {"token": "t"}, "token"),
    (_generate_verification_link, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@b.com", "type": "email_verification"}, "email"),
    (_generate_verification_link, {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "email": "a@b.com", "type": "email_verification"}, "type"),
    (_request_reset_password, {"email": "a@b.com"}, "email"),
    (_create_api_key, {**_CALLER, "name": "app"}, "name"),
    (_revoke_api_key, {**_CALLER, "key_prefix": "kk_1234567"}, "key_prefix"),
] + [
    (_change_password, {**_CALLER, **_PASSWORDS}, key) for key in _PASSWORDS
] + [
    (_reset_password, {"token": "t", "new_password": "New-pass1", "confirm_password": "New-pass1"}, key)
    for key in ("token", "new_password", "confirm_password")
]


@pytest.mark.parametrize("value", [5, ["x"], {"a": 1}])
@pytest.mark.parametrize("operation,params,key", CASES, ids=lambda v: getattr(v, "__name__", None))
async def test_a_non_string_field_is_a_validation_error(mock_auth, operation, params, key, value):
    with pytest.raises(ValidationError) as ei:
        await operation(mock_auth, "users", {**params, key: value})
    assert ei.value.message == f"{key} must be a string"


@pytest.mark.parametrize("path,key", [
    ("/auth/request-reset-password", "email"),
    ("/auth/request-otp", "phone_number"),
    ("/auth/verify-otp", "phone_number"),
])
async def test_a_route_reading_a_rate_limit_key_refuses_a_non_string(monkeypatch, path, key):
    app, _seen = _app(monkeypatch)
    with patch("kirak.core.utils.crud_rate_limit.enforce_rate_limit", _no_rate_limit):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with pytest.raises(ValidationError) as ei:
                await client.post(path, json={key: 5})
    assert ei.value.message == f"{key} must be a string"


def test_a_password_keeps_its_spaces():
    """string_param, not text_param: a password is used exactly as sent."""
    assert string_param({"password": " pw "}, "password") == " pw "
    assert text_param({"email": " a@b.com "}, "email") == "a@b.com"
    assert string_param({"password": None}, "password") == ""
