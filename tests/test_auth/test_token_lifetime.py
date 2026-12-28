"""Access token lifetime: auth.access_token_expire_minutes wins over access_token_expire_hours."""
from types import SimpleNamespace

import jwt as pyjwt

from kirak.auth.utils.jwt import access_token_expire_seconds, generate_access_token
from kirak.auth.utils.social import build_user_response
from kirak.core.manifest import AuthManifest

_USER = {"id": 42, "email": "u@example.com", "role": "user"}


def test_minutes_setting_defaults_to_unset():
    assert AuthManifest().access_token_expire_minutes is None


def test_the_default_lifetime_is_fifteen_minutes():
    """A short access token limits how long a revoked session keeps working."""
    assert access_token_expire_seconds(AuthManifest()) == 15 * 60


def test_hours_set_alone_are_honoured_not_the_default():
    assert access_token_expire_seconds(AuthManifest(access_token_expire_hours=2)) == 7200


def test_no_lifetime_set_at_all_is_fifteen_minutes():
    config = SimpleNamespace(access_token_expire_hours=None, access_token_expire_minutes=None)
    assert access_token_expire_seconds(config) == 15 * 60


def test_hours_used_when_minutes_unset():
    config = SimpleNamespace(access_token_expire_hours=2, access_token_expire_minutes=None)
    assert access_token_expire_seconds(config) == 7200


def test_minutes_win_over_hours():
    config = SimpleNamespace(access_token_expire_hours=2, access_token_expire_minutes=5)
    assert access_token_expire_seconds(config) == 300


def test_config_without_minutes_attribute_uses_hours():
    assert access_token_expire_seconds(SimpleNamespace(access_token_expire_hours=1)) == 3600


def test_generated_token_lives_for_given_seconds():
    token = generate_access_token(_USER, expires_seconds=300)
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == 300


def test_social_response_reports_seconds():
    response = build_user_response(_USER, "refresh-token", "access-token", expires_in=300)
    assert response["data"]["expiresIn"] == 300
