# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Mobile social sign-in trusts only a provider token issued to this app, and a
social sign-in links to an existing account only when the provider verified the email.
"""
import hashlib
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from social_core.backends.apple import AppleIdAuth
from social_core.backends.facebook import FacebookOAuth2
from social_core.backends.github import GithubOAuth2
from social_core.backends.google import GoogleOAuth2
from social_core.backends.open_id_connect import OpenIdConnectAuth
from social_core.backends.twitter import TwitterOAuth
from social_core.backends.twitter_oauth2 import TwitterOAuth2

from kirak.auth.operations.social_login import _social_mobile_auth
from kirak.auth.social import mobile, pipeline
from kirak.auth.social.pipeline import SocialIdentity
from kirak.auth.social.strategy import _DEFAULT_PIPELINE
from kirak.core.exceptions import AuthenticationError, KirakException, ValidationError

VICTIM = {"id": 1, "email": "admin@example.com", "role": "admin", "is_verified": True}
PROVIDER_USER = {"id": 2, "email": "alice@example.com", "role": "user", "is_verified": True}
IDENTITY = SocialIdentity(provider="google-oauth2", uid="g-123", details={"email": PROVIDER_USER["email"]},
                          email_verified=True)


class _Recorder:
    """Stands in for the strategy (Google's verified claims go to the pipeline through it)
    and records how each backend was asked to sign the user in. The provider part ends in a
    SocialIdentity; the account part (accounts.sign_in) is stubbed by the fixture."""

    def __init__(self):
        self.calls = []
        self.error = None

    def authenticate(self, backend=None, response=None):
        self.calls.append(("authenticate", response))
        return IDENTITY


REC = _Recorder()


class _Fake:
    """Real backend classes (the mobile route dispatches on them) without network calls."""

    settings: dict = {}

    def __init__(self, strategy, redirect_uri=None):
        self.strategy = REC
        self.request = strategy  # the real strategy, with the request data and session
        self.redirect_uri = redirect_uri

    def setting(self, name, default=None):
        return type(self).settings.get(name, default)

    def do_auth(self, token, response=None):
        REC.calls.append(("do_auth", token, response))
        if REC.error:
            raise REC.error
        return IDENTITY

    def auth_complete(self):
        # social-core's code exchange; records what it would send and validate the state with.
        REC.calls.append(("auth_complete", self.request.request_data(), dict(self.request._session),
                          self.redirect_uri, self.REDIRECT_STATE))
        return IDENTITY


class _Google(_Fake, GoogleOAuth2):
    settings = {"KEY": "web-client-id"}


class _Apple(_Fake, AppleIdAuth):
    def decode_id_token(self, id_token):
        """social-core's check (Apple's signature, audience and issuer), with this test's key
        in place of Apple's published keys."""
        return jwt.decode(id_token, _KEY.public_key(), algorithms=["RS256"],
                          audience="com.example.app", issuer="https://appleid.apple.com")


class _Facebook(_Fake, FacebookOAuth2):
    settings = {"APPSECRET_PROOF": True}


class _GitHub(_Fake, GithubOAuth2):
    pass


class _Twitter(_Fake, TwitterOAuth):
    """OAuth 1: no ID token, no code Kirak could exchange."""


class _TwitterOAuth2(_Fake, TwitterOAuth2):
    """An OAuth 2 backend that does PKCE (BaseOAuth2PKCE): it sends the code_verifier it is given."""


_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = {**jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True), "kid": "o1", "alg": "RS256"}
OIDC_ISSUER = "https://idp.example.com"


class _Oidc(_Fake, OpenIdConnectAuth):
    """Any social-core OpenID Connect backend: keys and issuer come from its discovery document."""
    name = "acme-oidc"
    settings = {"KEY": "oidc-client"}

    def find_valid_key(self, id_token):
        if REC.error:
            raise REC.error
        return dict(_JWK)

    def id_token_issuer(self):
        return OIDC_ISSUER


_BACKENDS = {"google-oauth2": _Google, "apple-id": _Apple, "facebook": _Facebook, "github": _GitHub,
             "twitter": _Twitter, "twitter-oauth2": _TwitterOAuth2, "acme-oidc": _Oidc}


def _auth(enabled=tuple(_BACKENDS)):
    kirak = MagicMock()
    kirak.update = AsyncMock(return_value={"statusCode": 200})
    kirak.create = AsyncMock(return_value={"statusCode": 200})
    kirak.fetch = AsyncMock(return_value={"statusCode": 200, "data": []})  # no MFA authenticators
    return SimpleNamespace(
        kirak=kirak,
        _enabled_providers={name: name for name in enabled},
        config=SimpleNamespace(jwt_algorithm="HS256", access_token_expire_hours=1, refresh_token_expire_days=14,
                               jwt_secret_key="test-secret-key-must-be-at-least-32-bytes!!"),
        logger=logging.getLogger("kirak.test"),
    )


def _google_token(**overrides):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": "web-client-id", "sub": "g-123",
              "email": PROVIDER_USER["email"], "email_verified": True, "iat": now, "exp": now + 600}
    claims.update(overrides)
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "k1"})


def _oidc_token(**overrides):
    now = int(time.time())
    claims = {"iss": OIDC_ISSUER, "aud": "oidc-client", "sub": "o-123", "email": PROVIDER_USER["email"],
              "email_verified": True, "iat": now, "exp": now + 600}
    claims.update(overrides)
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "o1"})


def _apple_token(**overrides):
    # Verified by _Apple.decode_id_token before the nonce is spent (see TestAppleVerification).
    now = int(time.time())
    claims = {"iss": "https://appleid.apple.com", "aud": "com.example.app", "sub": "a-123",
              "iat": now, "exp": now + 600}
    claims.update(overrides)
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "a1"})


@pytest.fixture()
def backend(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-secret-key-must-be-at-least-32-bytes!!")
    REC.calls, REC.error = [], None
    _Google.settings = {"KEY": "web-client-id"}
    _Facebook.settings = {"APPSECRET_PROOF": True}
    _Oidc.settings = {"KEY": "oidc-client"}
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda _token: SimpleNamespace(key=_KEY.public_key()))
    monkeypatch.setattr(mobile, "_google_keys", keys)
    used = set()

    async def use_once(_kirak, jti, _expires_at):
        if jti in used:
            return False
        used.add(jti)
        return True

    with patch("kirak.auth.operations.social_login._load_backend_class", side_effect=_BACKENDS.get), \
            patch("kirak.auth.operations.social_login.use_once", use_once), \
            patch("kirak.auth.operations.social_login.accounts.sign_in",
                  AsyncMock(side_effect=lambda *_args: dict(PROVIDER_USER))):
        yield REC


class TestMobileSignIn:
    async def test_body_email_is_not_identity(self, backend):
        # The old route signed in whoever's email the body named.
        result = await _social_mobile_auth(_auth(), "auth", {
            "provider": "google-oauth2", "id_token": _google_token(),
            "email": VICTIM["email"], "provider_user_id": "anything",
        })
        [(kind, claims)] = backend.calls
        assert kind == "authenticate" and claims["sub"] == "g-123"
        assert result["data"]["user"]["email"] == PROVIDER_USER["email"]

    async def test_google_access_token_is_refused(self, backend):
        # Any app's Google access token works with Google's user API: never proof of this app.
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "google-oauth2", "access_token": "tok"})
        assert exc_info.value.code == "MOBILE_SIGN_IN_NOT_SUPPORTED"
        assert backend.calls == []

    async def test_nothing_sent_names_what_is_accepted(self, backend):
        with pytest.raises(ValidationError, match="id_token or code is required"):
            await _social_mobile_auth(_auth(), "auth", {"provider": "google-oauth2"})

    async def test_google_token_for_another_app_is_refused(self, backend):
        # A token issued to another app's client id must not sign anyone in here.
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {
                "provider": "google-oauth2", "id_token": _google_token(aud="other-app"),
            })
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"
        assert backend.calls == []

    async def test_apple_id_token_reaches_the_backend(self, backend):
        # AppleIdAuth.do_auth verifies response["id_token"] (signature, issuer, audience).
        token = _apple_token()
        await _social_mobile_auth(_auth(), "auth", {"provider": "apple-id", "id_token": token})
        assert backend.calls == [("do_auth", token, {"id_token": token})]

    async def test_facebook_access_token_reaches_the_backend(self, backend):
        await _social_mobile_auth(_auth(), "auth", {"provider": "facebook", "access_token": "fb"})
        assert backend.calls == [("do_auth", "fb", None)]

    async def test_facebook_without_appsecret_proof_is_refused(self, backend):
        _Facebook.settings = {"APPSECRET_PROOF": False}
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "facebook", "access_token": "fb"})
        assert exc_info.value.code == "MOBILE_SIGN_IN_NOT_SUPPORTED"
        assert backend.calls == []

    async def test_provider_without_an_app_binding_is_refused(self, backend):
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "github", "access_token": "gh"})
        assert exc_info.value.code == "MOBILE_SIGN_IN_NOT_SUPPORTED"
        assert exc_info.value.status_code == 400
        assert backend.calls == []

    async def test_provider_must_be_enabled(self, backend):
        with pytest.raises(ValidationError, match="not enabled"):
            await _social_mobile_auth(_auth(enabled=()), "auth", {"provider": "apple-id", "id_token": "t"})
        assert backend.calls == []

    async def test_a_token_the_provider_rejects_fails(self, backend):
        backend.error = RuntimeError("401 from provider")
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "facebook", "access_token": "bad"})
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"

    async def test_device_token_is_stored(self, backend):
        auth = _auth()
        await _social_mobile_auth(auth, "auth", {"provider": "apple-id", "id_token": _apple_token(), "device_token": "d1"})
        _, where, data = auth.kirak.update.await_args.args
        assert where == {"id": PROVIDER_USER["id"]}
        assert data["device_token"] == "d1"


@pytest.mark.usefixtures("backend")
class TestGoogleIdToken:
    def test_valid_token_returns_its_claims(self):
        claims = mobile.verify_google_id_token(_google_token(), ["web-client-id"])
        assert claims["email_verified"] is True

    @pytest.mark.parametrize("overrides", [
        {"aud": "other-app"},
        {"iss": "https://evil.example.com"},
        {"exp": int(time.time()) - 60},
    ])
    def test_wrong_audience_issuer_or_expired_is_refused(self, overrides):
        with pytest.raises(AuthenticationError):
            mobile.verify_google_id_token(_google_token(**overrides), ["web-client-id"])

    def test_audience_defaults_to_the_client_id(self):
        assert mobile.id_token_audience(_Google(None)) == ["web-client-id"]

    def test_audience_setting_lists_more_client_ids(self):
        _Google.settings = {"KEY": "web-client-id", "AUDIENCE": ["web-client-id", "ios-client-id"]}
        audience = mobile.id_token_audience(_Google(None))
        assert audience == ["web-client-id", "ios-client-id"]
        assert mobile.verify_google_id_token(_google_token(aud="ios-client-id"), audience)["aud"] == "ios-client-id"


class TestAnyBackend:
    """Every social-core backend whose native sign-in returns an ID token or a code."""

    async def test_code_is_exchanged_like_the_web_callback(self, backend):
        await _social_mobile_auth(_auth(), "auth", {
            "provider": "github", "code": "gh-code", "redirect_uri": "com.example.app://oauth"})
        [(kind, data, session, redirect_uri, redirect_state)] = backend.calls
        assert kind == "auth_complete"
        assert data["code"] == "gh-code"
        # The state social-core validates is ours.
        assert session["github_state"] == data["state"]
        assert "github_code_verifier" not in session
        assert (redirect_uri, redirect_state) == ("com.example.app://oauth", False)

    async def test_the_pkce_verifier_reaches_a_backend_that_does_pkce(self, backend):
        await _social_mobile_auth(_auth(), "auth", {
            "provider": "twitter-oauth2", "code": "tw-code", "code_verifier": "v" * 43,
            "redirect_uri": "com.example.app://oauth"})
        [(_kind, data, session, _redirect_uri, _redirect_state)] = backend.calls
        assert session["twitter-oauth2_state"] == data["state"]
        assert session["twitter-oauth2_code_verifier"] == "v" * 43

    async def test_a_verifier_for_a_backend_without_pkce_is_refused(self, backend):
        """social-core's GitHub backend never sends the verifier, so a code obtained with a
        code_challenge could not be exchanged; the caller is told instead of getting a bare 401."""
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {
                "provider": "github", "code": "gh-code", "code_verifier": "v" * 43})
        assert (exc_info.value.code, exc_info.value.status_code) == ("MOBILE_SIGN_IN_NOT_SUPPORTED", 400)
        assert "PKCE" in exc_info.value.message
        assert "code_verifier" in exc_info.value.message
        assert backend.calls == []

    async def test_a_verifier_is_refused_when_pkce_is_switched_off_for_the_backend(self, backend):
        _TwitterOAuth2.settings = {"USE_PKCE": False}
        try:
            with pytest.raises(KirakException) as exc_info:
                await _social_mobile_auth(_auth(), "auth", {
                    "provider": "twitter-oauth2", "code": "c", "code_verifier": "v" * 43})
        finally:
            _TwitterOAuth2.settings = {}
        assert exc_info.value.code == "MOBILE_SIGN_IN_NOT_SUPPORTED"

    @pytest.mark.parametrize("provider", ["google-oauth2", "apple-id", "facebook"])
    async def test_an_empty_verifier_is_not_a_verifier(self, backend, provider):
        await _social_mobile_auth(_auth(), "auth", {"provider": provider, "code": "c", "code_verifier": "  "})
        assert [call[0] for call in backend.calls] == ["auth_complete"]

    async def test_google_and_apple_accept_a_code_too(self, backend):
        for provider in ("google-oauth2", "apple-id"):
            await _social_mobile_auth(_auth(), "auth", {"provider": provider, "code": "c"})
        assert [call[0] for call in backend.calls] == ["auth_complete", "auth_complete"]

    async def test_bare_access_token_of_an_oauth2_backend_is_refused(self, backend):
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "github", "access_token": "gh"})
        assert exc_info.value.code == "MOBILE_SIGN_IN_NOT_SUPPORTED"
        assert backend.calls == []

    async def test_oauth1_backend_is_refused(self, backend):
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "twitter", "code": "c"})
        assert (exc_info.value.code, exc_info.value.status_code) == ("MOBILE_SIGN_IN_NOT_SUPPORTED", 400)

    async def test_oidc_id_token_signs_in(self, backend):
        token = _oidc_token()
        result = await _social_mobile_auth(_auth(), "auth", {"provider": "acme-oidc", "id_token": token})
        [(kind, response)] = backend.calls
        assert kind == "authenticate"
        assert response["sub"] == "o-123" and response["access_token"] == token
        assert result["data"]["accessToken"]

    @pytest.mark.parametrize("overrides", [{"aud": "other-app"}, {"iss": "https://evil.example.com"},
                                           {"exp": int(time.time()) - 120}])
    async def test_oidc_token_for_another_app_or_issuer_is_refused(self, backend, overrides):
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "acme-oidc", "id_token": _oidc_token(**overrides)})
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"
        assert backend.calls == []

    async def test_oidc_audience_setting_lists_more_client_ids(self, backend):
        _Oidc.settings = {"KEY": "oidc-client", "AUDIENCE": ["oidc-client", "ios-client"]}
        await _social_mobile_auth(_auth(), "auth", {"provider": "acme-oidc", "id_token": _oidc_token(aud="ios-client")})
        assert len(backend.calls) == 1

    async def test_oidc_nonce_is_checked_and_spent(self, backend):
        body = {"provider": "acme-oidc", "id_token": _oidc_token(nonce=HASHED_NONCE), "nonce": RAW_NONCE}
        await _social_mobile_auth(_auth(), "auth", body)
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", body)
        assert exc_info.value.code == "NONCE_REUSED"

    async def test_unreachable_identity_provider_is_503(self, backend):
        backend.error = requests.ConnectionError("timed out")
        with pytest.raises(KirakException) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "acme-oidc", "id_token": _oidc_token()})
        assert (exc_info.value.code, exc_info.value.status_code) == ("AUTH_UNAVAILABLE", 503)


class TestIdTokenSettings:
    def test_openid_connect_blocks_take_audience_and_nonce(self):
        from kirak.validation.manifest import check_manifest_basic
        social = {"okta-openidconnect": {"client_id": "x", "audience": ["x", "y"], "nonce": "required"}}
        assert check_manifest_basic({"auth": {"social": social}}) == []

    def test_oauth2_blocks_do_not(self):
        from kirak.validation.manifest import check_manifest_basic
        problems = check_manifest_basic({"auth": {"social": {"github": {"client_id": "x", "audience": ["x"]}}}})
        assert [p.code for p in problems] == ["social_setting_not_allowed"]


RAW_NONCE = "raw-nonce-from-the-app"
HASHED_NONCE = hashlib.sha256(RAW_NONCE.encode()).hexdigest()


class TestNonce:
    """The app gives SHA-256(raw) to the SDK and the raw nonce to Kirak; each nonce signs in once."""

    @pytest.mark.parametrize("provider,make_token", [("google-oauth2", _google_token), ("apple-id", _apple_token)])
    async def test_matching_nonce_signs_in_once(self, backend, provider, make_token):
        body = {"provider": provider, "id_token": make_token(nonce=HASHED_NONCE), "nonce": RAW_NONCE}
        await _social_mobile_auth(_auth(), "auth", body)
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", body)
        assert exc_info.value.code == "NONCE_REUSED"
        assert len(backend.calls) == 1

    @pytest.mark.parametrize("provider,make_token", [("google-oauth2", _google_token), ("apple-id", _apple_token)])
    async def test_wrong_nonce_is_refused(self, backend, provider, make_token):
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {
                "provider": provider, "id_token": make_token(nonce=HASHED_NONCE), "nonce": "other"})
        assert exc_info.value.code == "NONCE_MISMATCH"
        assert backend.calls == []

    async def test_raw_nonce_in_the_token_is_refused(self, backend):
        # The token must carry the hash; a token carrying the raw value was made wrongly.
        with pytest.raises(AuthenticationError):
            await _social_mobile_auth(_auth(), "auth", {
                "provider": "google-oauth2", "id_token": _google_token(nonce=RAW_NONCE), "nonce": RAW_NONCE})

    async def test_token_with_a_nonce_needs_it_sent(self, backend):
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {
                "provider": "google-oauth2", "id_token": _google_token(nonce=HASHED_NONCE)})
        assert exc_info.value.code == "NONCE_MISMATCH"
        assert backend.calls == []

    async def test_nonce_sent_for_a_token_without_one_is_refused(self, backend):
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {
                "provider": "google-oauth2", "id_token": _google_token(), "nonce": RAW_NONCE})
        assert exc_info.value.code == "NONCE_MISMATCH"

    async def test_optional_mode_accepts_no_nonce(self, backend):
        await _social_mobile_auth(_auth(), "auth", {"provider": "google-oauth2", "id_token": _google_token()})
        assert len(backend.calls) == 1

    async def test_required_mode_refuses_no_nonce(self, backend):
        _Google.settings = {"KEY": "web-client-id", "NONCE": "required"}
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "google-oauth2", "id_token": _google_token()})
        assert exc_info.value.code == "NONCE_REQUIRED"
        assert backend.calls == []

    async def test_malformed_apple_token_fails_before_the_backend(self, backend):
        with pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", {"provider": "apple-id", "id_token": "not-a-jwt"})
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"
        assert backend.calls == []


@pytest.mark.usefixtures("backend")
class TestGoogleKeysAndClock:
    def test_small_clock_skew_is_tolerated(self):
        now = int(time.time())
        mobile.verify_google_id_token(_google_token(iat=now + 30, exp=now - 30), ["web-client-id"])

    def test_large_clock_skew_is_refused(self):
        with pytest.raises(AuthenticationError):
            mobile.verify_google_id_token(_google_token(exp=int(time.time()) - 120), ["web-client-id"])

    def test_unreachable_google_is_503_not_a_bad_token(self, monkeypatch):
        def unreachable(_token):
            raise jwt.PyJWKClientConnectionError("timed out")
        monkeypatch.setattr(mobile, "_google_keys", SimpleNamespace(get_signing_key_from_jwt=unreachable))
        with pytest.raises(KirakException) as exc_info:
            mobile.verify_google_id_token(_google_token(), ["web-client-id"])
        assert (exc_info.value.code, exc_info.value.status_code) == ("AUTH_UNAVAILABLE", 503)


class TestAppleVerification:
    """An Apple ID token is verified before its nonce is spent, so a forged token
    cannot write a row that outlives its expiry; a verified token that lives longer than the
    nonce store keeps it is refused."""

    async def test_a_forged_token_spends_no_nonce(self, backend):
        forging_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(time.time())
        forged = jwt.encode({"iss": "https://appleid.apple.com", "aud": "com.example.app", "sub": "a-123",
                             "nonce": HASHED_NONCE, "iat": now, "exp": now + 10 * 365 * 86400},
                            forging_key, algorithm="RS256", headers={"kid": "a1"})
        body = {"provider": "apple-id", "id_token": forged, "nonce": RAW_NONCE}
        with patch("kirak.auth.operations.social_login.use_once", AsyncMock(return_value=True)) as spend, \
                pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", body)
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"
        spend.assert_not_awaited()
        assert backend.calls == []

    async def test_a_verified_token_that_lives_too_long_is_refused(self, backend):
        now = int(time.time())
        token = _apple_token(nonce=HASHED_NONCE, exp=now + 10 * 365 * 86400)
        body = {"provider": "apple-id", "id_token": token, "nonce": RAW_NONCE}
        with patch("kirak.auth.operations.social_login.use_once", AsyncMock(return_value=True)) as spend, \
                pytest.raises(AuthenticationError) as exc_info:
            await _social_mobile_auth(_auth(), "auth", body)
        assert exc_info.value.code == "SOCIAL_AUTH_FAILED"
        spend.assert_not_awaited()
        assert backend.calls == []


class TestLinkingByEmail:
    """Linking by a verified email is tested with the account part (test_social_accounts.py)."""

    def test_pipeline_no_longer_rewrites_the_role(self):
        assert not any(step.endswith(".set_role") for step in _DEFAULT_PIPELINE)
        assert not hasattr(pipeline, "set_role")
