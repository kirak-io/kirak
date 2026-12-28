# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""check_social_backend(): the token request it builds (as login builds it), how each
provider's answer is classified, the offline checks, and that no secret leaves in a result.
HTTP goes to the check_http fixture; no network is used."""
from urllib.parse import parse_qs

import httpx
import pytest
import requests

from kirak.auth.social import check_social_backend
from kirak.auth.social.check import INVALID_CODE
from kirak.core import provider_check as pc

SECRET = "0123456789abcdefSECRET"
REDIRECT = "https://api.example.com/auth/google-oauth2/callback"
GOOGLE = ({"client_id": "cid.apps.googleusercontent.com", "redirect_uri": REDIRECT},
          {"SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": SECRET})


def _json(status, body):
    return httpx.Response(status, json=body)


def _form(request):
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


class TestGoogle:
    async def test_the_request_is_logins_token_request_with_an_invalid_code(self, check_http):
        requests_ = check_http(lambda request: _json(400, {"error": "invalid_grant"}))
        result = await check_social_backend("google-oauth2", *GOOGLE)
        assert result.status == pc.OK
        request = requests_[0]
        assert (request.method, str(request.url)) == ("POST", "https://accounts.google.com/o/oauth2/token")
        assert _form(request) == {"grant_type": "authorization_code", "code": INVALID_CODE,
                                  "client_id": "cid.apps.googleusercontent.com", "client_secret": SECRET,
                                  "redirect_uri": REDIRECT}

    @pytest.mark.parametrize("status,body,outcome,code", [
        (401, {"error": "invalid_client", "error_description": f"Unauthorized {SECRET}"}, pc.FAILED,
         pc.CREDENTIALS_INVALID),
        (400, {"error": "unauthorized_client"}, pc.FAILED, pc.CREDENTIALS_INVALID),
        (400, {"error": "redirect_uri_mismatch"}, pc.FAILED, pc.REDIRECT_URI_MISMATCH),
        (400, {"error": "invalid_scope"}, pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
        (503, {}, pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
    ])
    async def test_answers(self, check_http, status, body, outcome, code):
        check_http(lambda request: _json(status, body))
        result = await check_social_backend("google-oauth2", *GOOGLE)
        assert (result.status, result.code) == (outcome, code)
        assert SECRET not in repr(result)

    async def test_a_redirect_mismatch_without_redirect_uri_is_not_blamed_on_the_config(self, check_http):
        check_http(lambda request: _json(400, {"error": "redirect_uri_mismatch"}))
        result = await check_social_backend("google-oauth2", {"client_id": "cid"}, GOOGLE[1])
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)

    async def test_timeout(self, check_http):
        def slow(request):
            raise httpx.ReadTimeout("slow")
        check_http(slow)
        assert (await check_social_backend("google-oauth2", *GOOGLE)).code == pc.PROVIDER_TIMEOUT


class TestOffline:
    async def test_the_environment_is_never_read(self, monkeypatch, check_http):
        monkeypatch.setenv("SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET", SECRET)
        requests_ = check_http(lambda request: _json(400, {"error": "invalid_grant"}))
        result = await check_social_backend("google-oauth2", GOOGLE[0], {})
        assert (result.code, result.layer, requests_) == (pc.CREDENTIALS_MISSING, pc.OFFLINE, [])
        assert "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET" in result.message

    async def test_client_id_missing(self):
        result = await check_social_backend("google-oauth2", {}, GOOGLE[1])
        assert result.code == pc.CREDENTIALS_MISSING

    async def test_relative_redirect_uri(self):
        result = await check_social_backend("google-oauth2", {"client_id": "c", "redirect_uri": "/cb"}, GOOGLE[1])
        assert result.code == pc.CREDENTIALS_MALFORMED

    async def test_offline_only(self, check_http):
        requests_ = check_http(lambda request: _json(200, {}))
        result = await check_social_backend("google-oauth2", *GOOGLE, live=False)
        assert (result.status, result.layer, requests_) == (pc.OK, pc.OFFLINE, [])

    async def test_unknown_backend(self):
        assert (await check_social_backend("no-such-backend", {}, {})).code == pc.RESOURCE_NOT_FOUND


class TestGithub:
    """GitHub answers a failed exchange with HTTP 200 and its own error names."""

    SETTINGS = ({"client_id": "Iv1.abc"}, {"SOCIAL_AUTH_GITHUB_SECRET": SECRET})

    @pytest.mark.parametrize("error,outcome,code", [
        ("bad_verification_code", pc.OK, None),
        ("incorrect_client_credentials", pc.FAILED, pc.CREDENTIALS_INVALID),
        ("redirect_uri_mismatch", pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),   # no redirect_uri given
    ])
    async def test_json(self, check_http, error, outcome, code):
        requests_ = check_http(lambda request: _json(200, {"error": error}))
        result = await check_social_backend("github", *self.SETTINGS)
        assert (result.status, result.code) == (outcome, code)
        assert requests_[0].headers["Accept"] == "application/json"

    async def test_form_encoded(self, check_http):
        check_http(lambda request: httpx.Response(200, text="error=incorrect_client_credentials&error_description=x"))
        assert (await check_social_backend("github", *self.SETTINGS)).code == pc.CREDENTIALS_INVALID


    async def test_an_unknown_client_id_is_a_404(self, check_http):
        """GitHub answers HTTP 404 "Not Found" when no OAuth app has the client id."""
        check_http(lambda request: _json(404, {"error": "Not Found"}))
        result = await check_social_backend("github", *self.SETTINGS)
        assert (result.status, result.code) == (pc.FAILED, pc.CREDENTIALS_INVALID)
        assert result.detail["provider_status"] == 404

    async def test_a_404_is_still_inconclusive_for_another_provider(self, check_http):
        """Elsewhere a 404 can be a wrong URL, so it proves nothing about the credentials."""
        check_http(lambda request: _json(404, {"error": "Not Found"}))
        result = await check_social_backend("google-oauth2", *GOOGLE)
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)


class TestClientCredentials:
    async def test_facebook_gets_an_app_token(self, check_http):
        requests_ = check_http(lambda request: _json(200, {"access_token": "app|token", "token_type": "bearer"}))
        result = await check_social_backend("facebook", {"client_id": "123"},
                                            {"SOCIAL_AUTH_FACEBOOK_SECRET": SECRET})
        assert result.status == pc.OK
        request = requests_[0]
        assert (request.method, request.url.host, request.url.path.endswith("/oauth/access_token")) == \
            ("GET", "graph.facebook.com", True)
        assert dict(request.url.params) == {"client_id": "123", "client_secret": SECRET,
                                            "grant_type": "client_credentials"}

    async def test_facebook_rejects_the_secret(self, check_http):
        check_http(lambda request: _json(400, {"error": {"message": f"Error validating client secret. {SECRET}",
                                                         "type": "OAuthException", "code": 1}}))
        result = await check_social_backend("facebook", {"client_id": "123"},
                                            {"SOCIAL_AUTH_FACEBOOK_SECRET": SECRET})
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "1")
        assert SECRET not in repr(result)

    async def test_tiktok(self, check_http):
        requests_ = check_http(lambda request: _json(400, {"error": "invalid_client"}))
        result = await check_social_backend("tiktok", {"client_id": "ck"},
                                            {"SOCIAL_AUTH_TIKTOK_SECRET": SECRET})
        assert result.code == pc.CREDENTIALS_INVALID
        assert _form(requests_[0]) == {"client_key": "ck", "client_secret": SECRET, "grant_type": "client_credentials"}


class TestInstagram:
    """Instagram has no RFC error codes: the message decides."""

    @pytest.mark.parametrize("message,outcome,code", [
        ("Invalid authorization code", pc.OK, None),
        ("Error validating verification code. Please make sure your redirect_uri is identical",
         pc.FAILED, pc.REDIRECT_URI_MISMATCH),
        ("Invalid platform app", pc.FAILED, pc.CREDENTIALS_INVALID),
    ])
    async def test_messages(self, check_http, message, outcome, code):
        check_http(lambda request: _json(400, {"error_type": "OAuthException", "code": 400, "error_message": message}))
        result = await check_social_backend(
            "instagram", {"client_id": "1", "redirect_uri": "https://api.example.com/auth/instagram/callback"},
            {"SOCIAL_AUTH_INSTAGRAM_SECRET": SECRET})
        assert (result.status, result.code) == (outcome, code)
        assert message not in result.message


class TestApple:
    @pytest.fixture
    def private_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()

    SETTINGS = {"client_id": "com.example.web", "key_id": "KEY123", "team_id": "TEAM123",
                "redirect_uri": "https://api.example.com/auth/apple-id/callback"}

    async def test_signs_a_client_secret(self, check_http, private_key):
        requests_ = check_http(lambda request: _json(400, {"error": "invalid_grant"}))
        result = await check_social_backend("apple-id", self.SETTINGS, {"SOCIAL_AUTH_APPLE_ID_SECRET": private_key})
        assert result.status == pc.OK
        form = _form(requests_[0])
        assert str(requests_[0].url) == "https://appleid.apple.com/auth/token"
        assert (form["client_id"], form["client_secret"].count(".")) == ("com.example.web", 2)   # a JWT

    async def test_a_key_that_does_not_parse(self):
        result = await check_social_backend("apple-id", self.SETTINGS, {"SOCIAL_AUTH_APPLE_ID_SECRET": "not a key"})
        assert (result.code, result.layer) == (pc.CREDENTIALS_MALFORMED, pc.OFFLINE)

    async def test_key_id_and_team_id_are_needed(self, private_key):
        result = await check_social_backend("apple-id", {"client_id": "com.example.web"},
                                            {"SOCIAL_AUTH_APPLE_ID_SECRET": private_key})
        assert (result.code, result.message) == (pc.CREDENTIALS_MISSING, "Not set: key_id, team_id")


class TestOpenIdConnect:
    SETTINGS = ({"client_id": "okta-client", "api_url": "https://example.okta.com/oauth2"},
                {"SOCIAL_AUTH_OKTA_OPENIDCONNECT_SECRET": SECRET})

    async def test_token_endpoint_from_the_discovery_document(self, monkeypatch, check_http):
        from social_core.backends.okta_openidconnect import OktaOpenIdConnect
        monkeypatch.setattr(OktaOpenIdConnect, "oidc_config",
                            lambda self: {"token_endpoint": "https://example.okta.com/oauth2/v1/token"})
        requests_ = check_http(lambda request: _json(400, {"error": "invalid_grant"}))
        result = await check_social_backend("okta-openidconnect", *self.SETTINGS)
        assert result.status == pc.OK
        assert str(requests_[0].url) == "https://example.okta.com/oauth2/v1/token"

    async def test_discovery_unreachable(self, monkeypatch):
        from social_core.backends.okta_openidconnect import OktaOpenIdConnect
        from social_core.exceptions import AuthProviderError

        def unreachable(self):
            raise AuthProviderError(self, "Name or service not known", code="connection_failed")
        monkeypatch.setattr(OktaOpenIdConnect, "oidc_config", unreachable)
        result = await check_social_backend("okta-openidconnect", *self.SETTINGS)
        assert result.code == pc.PROVIDER_UNREACHABLE


class TestOtherProtocols:
    async def test_oauth1_request_token(self, monkeypatch):
        from social_core.backends.twitter import TwitterOAuth

        def unauthorized(self):
            response = requests.Response()
            response.status_code = 401
            raise requests.HTTPError(response=response)
        monkeypatch.setattr(TwitterOAuth, "unauthorized_token", unauthorized)
        result = await check_social_backend("twitter", {"client_id": "ck"}, {"SOCIAL_AUTH_TWITTER_SECRET": SECRET})
        assert result.code == pc.CREDENTIALS_INVALID

    async def test_openid2_has_offline_checks_only(self, check_http):
        requests_ = check_http(lambda request: _json(200, {}))
        result = await check_social_backend("steam", {}, {})
        assert (result.code, requests_) == (pc.CHECK_NOT_SUPPORTED, [])

    async def test_missing_packages(self):
        result = await check_social_backend("saml", {}, {})
        assert result.code == pc.CHECK_NOT_SUPPORTED
