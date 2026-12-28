"""
A browser social sign-in can return to an app: the callback redirects to an allowed
redirect_to with a one-time code, bound to the app by PKCE, which the app exchanges for
tokens (kirak/auth/social/redirect.py). Codes are encrypted (Fernet); a used code id and a
used ID token nonce are recorded in the token blacklist (use_once).
"""
import base64
import hashlib
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("fakeredis", reason="fakeredis not installed")

from cryptography.fernet import Fernet
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from kirak.auth.auth import Auth
from kirak.auth.operations.social_login import _social_callback, _social_exchange_code, _social_login
from kirak.auth.router import get_router
from kirak.auth.social import redirect
from kirak.auth.social.pipeline import SocialIdentity
from kirak.core.oauth import encode_oauth_state, verify_and_decode_oauth_state
from kirak.auth.utils.token_blacklist import TokenBlacklist, use_once
from kirak.core.error_response import create_error_response
from kirak.core.exceptions import KirakException
from kirak.validation.manifest import check_manifest_basic
from tests.db_engines import sqlite_engine

SECRET = "test-secret-key-must-be-at-least-32-bytes!!"
KEY = Fernet.generate_key().decode()
APP_URL = "com.example.app://auth"
WEB_URL = "https://app.example.com/auth/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
USER = {"id": 7, "email": "alice@example.com", "role": "user", "is_active": True}


# ---------------------------------------------------------------------------
# The token blacklist on a real SQL database: the CRUD engine on a SQLite file
# ---------------------------------------------------------------------------

BLACKLIST_MODELS = {"auth_token_blacklist": json.loads(
    (Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())["auth_token_blacklist"]}


@pytest.fixture()
async def kirak(monkeypatch, tmp_path):
    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    engine = await sqlite_engine(tmp_path / "kirak.db", BLACKLIST_MODELS)
    yield engine
    await engine.db.disconnect()


@pytest.fixture()
def redis_kirak(monkeypatch):
    monkeypatch.setenv("KIRAK_REDIS_URL", "redis://fake")
    client = FakeAsyncRedis(decode_responses=True)
    # Patched where RedisTokenBlacklist looks it up (bound at its import).
    with patch("kirak.auth.utils.redis_token_blacklist.get_redis_client", AsyncMock(return_value=client)):
        yield SimpleNamespace(db=None)


@pytest.fixture()
def store(request):
    """The fixture named by the test's parameter, set up before the test's event loop runs."""
    return request.getfixturevalue(request.param)


def _soon():
    return datetime.now(timezone.utc) + timedelta(seconds=60)


# ---------------------------------------------------------------------------
# use_once: one-time ids in the token blacklist
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("store", ["kirak", "redis_kirak"], indirect=True)
class TestUseOnce:
    async def test_first_use_only(self, store, request):
        k = store
        assert await use_once(k, "nonce:abc", _soon()) is True
        assert await use_once(k, "nonce:abc", _soon()) is False
        assert await use_once(k, "nonce:other", _soon()) is True

    async def test_a_used_id_does_not_read_as_a_revoked_token_id_of_another_kind(self, store, request):
        k = store
        await use_once(k, "sign_in_code:x", _soon())
        assert await use_once(k, "nonce:x", _soon()) is True


async def test_store_failure_is_503_not_unused(kirak):
    kirak.db.acquire = MagicMock(side_effect=RuntimeError("db down"))
    with pytest.raises(KirakException) as exc_info:
        await use_once(kirak, "nonce:n", _soon())
    assert (exc_info.value.code, exc_info.value.status_code) == ("AUTH_UNAVAILABLE", 503)


async def test_add_if_absent_stores_naive_utc(kirak, tmp_path):
    await TokenBlacklist(kirak).add_if_absent("j1", datetime(2030, 1, 1, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))))
    with sqlite3.connect(tmp_path / "kirak.db") as raw:
        stored = raw.execute("SELECT expires_at FROM auth_token_blacklist").fetchone()[0]
    assert stored.startswith("2030-01-01 00:00:00")


# ---------------------------------------------------------------------------
# Allowlist and PKCE
# ---------------------------------------------------------------------------

class TestSignInRequest:
    def test_listed_url_with_s256_challenge_passes(self):
        redirect.check_sign_in_request([APP_URL], APP_URL, CHALLENGE, "S256")
        redirect.check_sign_in_request([APP_URL], APP_URL, CHALLENGE, None)  # S256 by default

    @pytest.mark.parametrize("url", [APP_URL + "/", "com.example.app://other", "https://evil.example.com",
                                     APP_URL + "?x=1", "COM.EXAMPLE.APP://auth"])
    def test_only_an_exact_listed_url_passes(self, url):
        with pytest.raises(KirakException) as exc_info:
            redirect.check_sign_in_request([APP_URL], url, CHALLENGE, "S256")
        assert (exc_info.value.code, exc_info.value.status_code) == ("INVALID_REDIRECT", 400)

    def test_nothing_passes_without_an_allowlist(self):
        with pytest.raises(KirakException):
            redirect.check_sign_in_request([], APP_URL, CHALLENGE, "S256")

    @pytest.mark.parametrize("challenge,method", [("", "S256"), ("short", "S256"), (CHALLENGE, "plain")])
    def test_a_s256_challenge_is_required(self, challenge, method):
        with pytest.raises(KirakException) as exc_info:
            redirect.check_sign_in_request([APP_URL], APP_URL, challenge, method)
        assert exc_info.value.code == "INVALID_REDIRECT"


def _issue():
    return redirect.issue_code(KEY, 7, APP_URL, CHALLENGE, "login", "ios")


@pytest.mark.parametrize("store", ["kirak", "redis_kirak"], indirect=True)
class TestCodes:
    async def test_right_verifier_redeems_once(self, store, request):
        k = store
        code = _issue()
        record = await redirect.redeem_code(k, KEY, code, VERIFIER, APP_URL)
        assert (record["user_id"], record["flow"], record["platform"]) == (7, "login", "ios")
        with pytest.raises(KirakException) as exc_info:
            await redirect.redeem_code(k, KEY, code, VERIFIER, APP_URL)
        assert (exc_info.value.code, exc_info.value.status_code) == ("INVALID_GRANT", 400)

    async def test_wrong_verifier_fails_and_burns_the_code(self, store, request):
        k = store
        code = _issue()
        with pytest.raises(KirakException):
            await redirect.redeem_code(k, KEY, code, "w" * 43, APP_URL)
        with pytest.raises(KirakException):
            await redirect.redeem_code(k, KEY, code, VERIFIER, APP_URL)


class TestCodeContents:
    def test_code_is_encrypted(self):
        code = _issue()
        assert APP_URL.encode() not in base64.urlsafe_b64decode(code)
        assert CHALLENGE not in code
        assert redirect.issue_code(KEY, 7, APP_URL, CHALLENGE, None, None) != redirect.issue_code(
            KEY, 7, APP_URL, CHALLENGE, None, None)  # every code has its own id

    async def test_other_redirect_to_fails(self, kirak):
        with pytest.raises(KirakException):
            await redirect.redeem_code(kirak, KEY, _issue(), VERIFIER, WEB_URL)

    async def test_code_made_with_another_key_fails(self, kirak):
        code = redirect.issue_code(Fernet.generate_key().decode(), 7, APP_URL, CHALLENGE, None, None)
        with pytest.raises(KirakException) as exc_info:
            await redirect.redeem_code(kirak, KEY, code, VERIFIER, APP_URL)
        assert exc_info.value.code == "INVALID_GRANT"

    async def test_tampered_code_fails(self, kirak):
        code = _issue()
        tampered = code[:-5] + ("A" if code[-5] != "A" else "B") + code[-4:]
        with pytest.raises(KirakException):
            await redirect.redeem_code(kirak, KEY, tampered, VERIFIER, APP_URL)

    async def test_code_older_than_60_seconds_fails(self, kirak):
        def encrypt_61_seconds_ago(fernet, data):
            return fernet.encrypt_at_time(data, int(time.time()) - 61)

        with patch.object(Fernet, "encrypt", encrypt_61_seconds_ago):
            code = _issue()
        with pytest.raises(KirakException) as exc_info:
            await redirect.redeem_code(kirak, KEY, code, VERIFIER, APP_URL)
        assert exc_info.value.code == "INVALID_GRANT"

    @pytest.mark.parametrize("verifier", ["", "short", "x" * 129, "has space" + "x" * 40])
    async def test_malformed_verifier_fails(self, kirak, verifier):
        with pytest.raises(KirakException):
            await redirect.redeem_code(kirak, KEY, _issue(), verifier, APP_URL)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def test_state_carries_redirect_to_and_challenge():
    state = encode_oauth_state(SECRET, platform="ios", redirect_to=APP_URL, code_challenge=CHALLENGE)
    params = verify_and_decode_oauth_state(state, SECRET)
    assert (params.redirect_to, params.code_challenge) == (APP_URL, CHALLENGE)


def test_state_without_redirect_has_none():
    params = verify_and_decode_oauth_state(encode_oauth_state(SECRET), SECRET)
    assert (params.redirect_to, params.code_challenge) == (None, None)


# ---------------------------------------------------------------------------
# kirak.json auth.redirect_urls
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [APP_URL, WEB_URL, "http://localhost:5173/auth", "http://127.0.0.1/cb"])
def test_valid_redirect_urls(url):
    assert check_manifest_basic({"auth": {"redirect_urls": [url]}}) == []


@pytest.mark.parametrize("url", ["/auth/callback", "app.example.com", "http://app.example.com/cb",
                                 "https://app.example.com/cb?x=1", "https://app.example.com/cb#f",
                                 "https://*.example.com/cb"])
def test_invalid_redirect_urls(url):
    problems = check_manifest_basic({"auth": {"redirect_urls": [url]}})
    assert [(p.code, p.path) for p in problems] == [("invalid_redirect_url", "auth.redirect_urls.0")]


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

class _Backend:
    """A social-core backend that redirects to a fixed URL and never calls a provider."""
    name = "github"

    def __init__(self, strategy, redirect_uri=None):
        self.strategy = strategy

    def auth_url(self):
        return "https://provider.example.com/authorize"

    def auth_complete(self, *args, **kwargs):
        return SocialIdentity(provider="github", uid="gh-7", details={"email": USER["email"]})


def _rows(user):
    """fetch: the user, and no MFA authenticators (auth_mfa)."""
    async def _fetch(model, where=None, **options):
        _params = {**(where or {}), **options}
        return {"statusCode": 200, "data": [] if model == "auth_mfa" else [dict(user)]}
    return _fetch


def _auth(kirak, redirect_urls=(APP_URL,)):
    kirak.update = AsyncMock(return_value={"statusCode": 200})
    kirak.create = AsyncMock(return_value={"statusCode": 200})
    kirak.fetch = AsyncMock(side_effect=_rows(USER))
    kirak.manifest = SimpleNamespace(base_url="https://api.example.com", auth=SimpleNamespace(social={}))
    return SimpleNamespace(own_redirect_urls=[],
        kirak=kirak,
        _enabled_providers={"github": "github"},
        mount_path="/auth",
        config=SimpleNamespace(jwt_secret_key=SECRET, jwt_algorithm="HS256", access_token_expire_hours=1,
                               access_token_expire_minutes=None, refresh_token_expire_days=14,
                               redirect_urls=list(redirect_urls), verification_key=KEY),
        logger=logging.getLogger("kirak.test"),
    )


@pytest.fixture()
def no_provider(monkeypatch):
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", SECRET)

    # The account part (accounts.sign_in) is tested in test_social_accounts.py.
    with patch("kirak.auth.operations.social_login._load_backend_class", return_value=_Backend), \
            patch("kirak.auth.operations.social_login.accounts.sign_in",
                  AsyncMock(side_effect=lambda *_args: dict(USER))):
        yield


@pytest.mark.usefixtures("no_provider")
class TestOperations:
    async def test_login_puts_redirect_and_challenge_in_the_state(self, kirak):
        result = await _social_login(_auth(kirak), "auth", {
            "provider": "github", "redirect_to": APP_URL, "code_challenge": CHALLENGE})
        params = verify_and_decode_oauth_state(result["data"]["state"], SECRET)
        assert (params.redirect_to, params.code_challenge) == (APP_URL, CHALLENGE)

    async def test_login_refuses_an_unlisted_redirect(self, kirak):
        with pytest.raises(KirakException) as exc_info:
            await _social_login(_auth(kirak), "auth", {
                "provider": "github", "redirect_to": "https://evil.example.com", "code_challenge": CHALLENGE})
        assert exc_info.value.code == "INVALID_REDIRECT"

    async def test_callback_without_redirect_answers_with_tokens(self, kirak):
        auth = _auth(kirak)
        state = encode_oauth_state(SECRET, device_token="d1")
        result = await _social_callback(auth, "auth", {"provider": "github", "code": "c", "state": state,
                                                       "state_cookie": state})
        assert result["data"]["accessToken"] and result["data"]["refreshToken"]
        # The state's device token is stored, as on the mobile route.
        assert auth.kirak.update.await_args.args[2]["device_token"] == "d1"

    @pytest.mark.parametrize("cookie", [None, "", "other"])
    async def test_callback_without_redirect_needs_the_browsers_state_cookie(self, kirak, cookie):
        # Login CSRF: an attacker's callback link opened in another browser has no
        # cookie for the attacker's state, or the cookie of that browser's own sign-in.
        if cookie == "other":
            cookie = encode_oauth_state(SECRET)
        state = encode_oauth_state(SECRET)
        with pytest.raises(KirakException) as exc_info:
            await _social_callback(_auth(kirak), "auth", {"provider": "github", "code": "c", "state": state,
                                                          "state_cookie": cookie})
        assert (exc_info.value.code, exc_info.value.status_code) == ("VALIDATION_ERROR", 400)

    async def test_callback_with_redirect_needs_no_cookie(self, kirak):
        # PKCE binds that sign-in to the app; an auth browser may not keep the cookie.
        state = encode_oauth_state(SECRET, redirect_to=APP_URL, code_challenge=CHALLENGE)
        result = await _social_callback(_auth(kirak), "auth", {"provider": "github", "code": "c", "state": state})
        assert result["data"]["redirect_url"]

    @pytest.mark.parametrize("redirect_to", [None, APP_URL])
    async def test_a_state_signs_in_once(self, redis_kirak, redirect_to):
        state = encode_oauth_state(SECRET, redirect_to=redirect_to, code_challenge=CHALLENGE if redirect_to else None)
        params = {"provider": "github", "code": "c", "state": state, "state_cookie": state}
        await _social_callback(_auth(redis_kirak), "auth", dict(params))
        with pytest.raises(KirakException) as exc_info:
            await _social_callback(_auth(redis_kirak), "auth", dict(params))
        assert (exc_info.value.code, exc_info.value.status_code) == ("VALIDATION_ERROR", 400)

    async def test_callback_gives_the_form_fields_to_the_backend(self, kirak):
        # social-core's Apple backend reads the name from the request data (`user`), so the
        # strategy must carry the form fields along with the code and the state.
        seen = {}

        class _Recording(_Backend):
            def auth_complete(self, *args, **kwargs):
                seen.update(self.strategy.request_data())
                return super().auth_complete(*args, **kwargs)

        user = '{"name": {"firstName": "Ada", "lastName": "Lovelace"}}'
        state = encode_oauth_state(SECRET)
        with patch("kirak.auth.operations.social_login._load_backend_class", return_value=_Recording):
            await _social_callback(_auth(kirak), "auth", {
                "provider": "github", "code": "c", "state": state, "state_cookie": state,
                "post_data": {"code": "c", "state": state, "user": user}})
        assert seen["user"] == user and seen["code"] == "c"

    async def test_callback_with_redirect_issues_a_code_and_no_tokens(self, kirak):
        auth = _auth(kirak)
        state = encode_oauth_state(SECRET, platform="ios", redirect_to=APP_URL, code_challenge=CHALLENGE)
        result = await _social_callback(auth, "auth", {"provider": "github", "code": "c", "state": state})
        data = result["data"]
        assert "accessToken" not in data and "refreshToken" not in data
        assert data["user"]["user_id"] == USER["id"]
        url = urlsplit(data["redirect_url"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == APP_URL
        code = parse_qs(url.query)["code"][0]
        # The state, used once; no refresh token stored yet.
        assert [c.args[0] for c in auth.kirak.create.await_args_list] == ["auth_token_blacklist"]

        tokens = await _social_exchange_code(auth, "auth", {
            "code": code, "code_verifier": VERIFIER, "redirect_to": APP_URL})
        assert tokens["data"]["accessToken"] and tokens["data"]["platform"] == "ios"
        stored = [c.args[0] for c in auth.kirak.create.await_args_list]
        assert stored.count("auth_tokens") == 1  # the refresh token, at the exchange
        assert stored.count("auth_token_blacklist") == 2  # the state and the code, each used once

    async def test_exchange_refuses_an_inactive_account(self, kirak):
        auth = _auth(kirak)
        code = redirect.issue_code(KEY, USER["id"], APP_URL, CHALLENGE, None, None)
        auth.kirak.fetch = AsyncMock(return_value={"statusCode": 200, "data": [{**USER, "is_active": False}]})
        with pytest.raises(KirakException) as exc_info:
            await _social_exchange_code(auth, "auth", {"code": code, "code_verifier": VERIFIER, "redirect_to": APP_URL})
        assert exc_info.value.code == "ACCOUNT_INACTIVE"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _app(monkeypatch, callback, login=None):
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", SECRET)
    auth = Auth(kirak=None)
    auth.kirak = MagicMock()
    auth.kirak.manifest.rate_limit = SimpleNamespace(enabled=False, trusted_proxy_ips=[],
                                                     default_max_requests=100, default_window_seconds=60)
    auth._config = SimpleNamespace(cookie_name="", refresh_cookie_name="", cookie_domain="", jwt_secret_key=SECRET)

    async def op(_auth, _model_name, params=None, current_user=None):
        return await callback(params)

    async def login_op(_auth, _model_name, params=None, current_user=None):
        return await login(params)

    auth.operations["_social_callback"] = op
    if login:
        auth.operations["_social_login"] = login_op
    app = FastAPI()

    @app.exception_handler(KirakException)
    async def _kirak(request, exc):  # as create_kirak_app installs it
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    app.include_router(get_router(auth), prefix="/auth")
    return app


async def _get(app, path, params):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path, params=params)


async def _post_form(app, path, fields):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(path, data=fields)


def _recording_callback():
    """A sign-in operation that records the parameters it was called with and redirects to the app."""
    seen = {}

    async def callback(params):
        seen.update(params)
        return {"statusCode": 200, "data": {"redirect_url": APP_URL + "?code=abc"}}
    return callback, seen


def _redirect_state():
    return encode_oauth_state(SECRET, redirect_to=APP_URL, code_challenge=CHALLENGE)


def _login_answering(state):
    async def login(params):
        return {"statusCode": 200, "data": {"authorization_url": "https://provider.example.com/authorize",
                                            "state": state}}
    return login


class TestStateCookie:
    """A sign-in answered with JSON is tied to the browser that started it."""

    async def test_login_sets_the_state_cookie(self, monkeypatch):
        state = encode_oauth_state(SECRET)
        resp = await _get(_app(monkeypatch, AsyncMock(), login=_login_answering(state)), "/auth/github/login", {})
        cookie = resp.headers["set-cookie"]
        assert cookie.startswith(f"kirak_oauth_state={state};")
        # SameSite=None: Apple's callback is a cross-site form POST, which drops a Lax cookie.
        for attribute in ("HttpOnly", "Secure", "SameSite=none", "Path=/auth", "Max-Age=600"):
            assert attribute in cookie

    async def test_login_with_redirect_sets_no_cookie(self, monkeypatch):
        app = _app(monkeypatch, AsyncMock(), login=_login_answering(_redirect_state()))
        resp = await _get(app, "/auth/github/login", {"redirect_to": APP_URL, "code_challenge": CHALLENGE})
        assert "set-cookie" not in resp.headers

    async def test_callback_passes_the_cookie_and_clears_it(self, monkeypatch):
        seen = {}

        async def callback(params):
            seen.update(params)
            return {"statusCode": 200, "data": {"accessToken": "a", "refreshToken": "r"}}
        state = encode_oauth_state(SECRET)
        async with AsyncClient(transport=ASGITransport(app=_app(monkeypatch, callback)),
                               base_url="http://test") as client:
            resp = await client.get("/auth/github/callback", params={"code": "c", "state": state},
                                    headers={"cookie": f"kirak_oauth_state={state}"})
        assert resp.status_code == 200 and seen["state_cookie"] == state
        cookie = resp.headers["set-cookie"]
        assert cookie.startswith("kirak_oauth_state=") and "Max-Age=0" in cookie and "Path=/auth" in cookie


class TestCallbackRoute:
    async def test_success_redirects_to_the_app(self, monkeypatch):
        async def callback(params):
            return {"statusCode": 200, "data": {"redirect_url": APP_URL + "?code=abc"}}
        resp = await _get(_app(monkeypatch, callback), "/auth/github/callback",
                          {"code": "c", "state": _redirect_state()})
        assert resp.status_code == 303 and resp.headers["location"] == APP_URL + "?code=abc"

    async def test_form_post_signs_in_and_redirects_to_the_app(self, monkeypatch):
        # Apple sends its result as a form POST to the same callback URL as every other provider.
        callback, seen = _recording_callback()
        resp = await _post_form(_app(monkeypatch, callback), "/auth/apple-id/callback",
                                {"code": "c", "state": _redirect_state()})
        assert resp.status_code == 303 and resp.headers["location"] == APP_URL + "?code=abc"
        assert seen["provider"] == "apple-id" and seen["code"] == "c"

    async def test_form_post_passes_every_field_to_the_sign_in(self, monkeypatch):
        # Apple's `user` field (the name, sent on the first authorization only) is read by social-core.
        callback, seen = _recording_callback()
        user = '{"name": {"firstName": "Ada", "lastName": "Lovelace"}}'
        fields = {"code": "c", "state": _redirect_state(), "user": user}
        await _post_form(_app(monkeypatch, callback), "/auth/apple-id/callback", fields)
        assert seen["post_data"] == fields

    async def test_form_post_needs_no_python_multipart(self, monkeypatch):
        # The body is read without starlette's form parser, which needs the python-multipart package.
        monkeypatch.setattr("starlette.requests.parse_options_header", None)
        callback, _ = _recording_callback()
        resp = await _post_form(_app(monkeypatch, callback), "/auth/apple-id/callback",
                                {"code": "c", "state": _redirect_state()})
        assert resp.status_code == 303

    async def test_form_post_ignores_the_query_string(self, monkeypatch):
        callback, seen = _recording_callback()
        await _post_form(_app(monkeypatch, callback), "/auth/apple-id/callback?code=from-the-url",
                         {"code": "from-the-form", "state": _redirect_state()})
        assert seen["code"] == "from-the-form"

    async def test_form_post_cancel_redirects_with_an_error(self, monkeypatch):
        callback = AsyncMock()
        resp = await _post_form(_app(monkeypatch, callback), "/auth/apple-id/callback",
                                {"error": "user_cancelled_authorize", "state": _redirect_state()})
        assert resp.status_code == 303
        assert parse_qs(urlsplit(resp.headers["location"]).query)["error"] == ["SOCIAL_AUTH_CANCELLED"]
        callback.assert_not_awaited()

    async def test_post_with_another_content_type_is_a_400(self, monkeypatch):
        async with AsyncClient(transport=ASGITransport(app=_app(monkeypatch, AsyncMock())),
                               base_url="http://test") as client:
            resp = await client.post("/auth/apple-id/callback", json={"code": "c"})
        assert resp.status_code == 400 and resp.json()["error"] == "VALIDATION_ERROR"

    async def test_cancel_at_the_provider_redirects_with_an_error(self, monkeypatch):
        callback = AsyncMock()
        resp = await _get(_app(monkeypatch, callback), "/auth/github/callback",
                          {"error": "access_denied", "state": _redirect_state()})
        assert resp.status_code == 303
        query = parse_qs(urlsplit(resp.headers["location"]).query)
        assert query["error"] == ["SOCIAL_AUTH_CANCELLED"]
        callback.assert_not_awaited()

    async def test_sign_in_failure_redirects_with_its_code(self, monkeypatch):
        async def callback(params):
            raise KirakException("Email not verified", code="SOCIAL_EMAIL_NOT_VERIFIED", status_code=409)
        resp = await _get(_app(monkeypatch, callback), "/auth/github/callback",
                          {"code": "c", "state": _redirect_state()})
        assert parse_qs(urlsplit(resp.headers["location"]).query)["error"] == ["SOCIAL_EMAIL_NOT_VERIFIED"]

    async def test_invalid_state_is_never_redirected(self, monkeypatch):
        forged = encode_oauth_state("another-secret-of-at-least-32-bytes!!!!", redirect_to="https://evil.example.com",
                                    code_challenge=CHALLENGE)
        resp = await _get(_app(monkeypatch, AsyncMock()), "/auth/github/callback",
                          {"error": "access_denied", "state": forged})
        assert resp.status_code == 401 and "location" not in resp.headers

    async def test_cancel_without_redirect_is_json_not_422(self, monkeypatch):
        resp = await _get(_app(monkeypatch, AsyncMock()), "/auth/github/callback",
                          {"error": "access_denied", "state": encode_oauth_state(SECRET)})
        assert resp.status_code == 401
        assert resp.json()["error"] == "SOCIAL_AUTH_CANCELLED"

    @pytest.mark.parametrize("error", ["access_denied", "user_cancelled_authorize", "user_cancelled_login",
                                       "cancelled", "canceled", "user_denied", "denied"])
    async def test_every_cancel_code_is_a_cancel(self, monkeypatch, error):
        """LinkedIn sends user_cancelled_login when the user cancels at its login step."""
        resp = await _get(_app(monkeypatch, AsyncMock()), "/auth/linkedin-openidconnect/callback",
                          {"error": error, "state": encode_oauth_state(SECRET)})
        assert resp.status_code == 401
        assert resp.json()["error"] == "SOCIAL_AUTH_CANCELLED"

    @pytest.mark.parametrize("error", ["invalid_scope", "server_error", "temporarily_unavailable", "invalid_request"])
    async def test_other_provider_errors_are_failures(self, monkeypatch, error):
        resp = await _get(_app(monkeypatch, AsyncMock()), "/auth/github/callback",
                          {"error": error, "state": encode_oauth_state(SECRET)})
        assert resp.status_code == 401
        assert resp.json()["error"] == "SOCIAL_AUTH_FAILED"

    async def test_a_login_cancel_redirects_with_the_cancel_code(self, monkeypatch):
        resp = await _get(_app(monkeypatch, AsyncMock()), "/auth/linkedin-openidconnect/callback",
                          {"error": "user_cancelled_login", "state": _redirect_state()})
        assert resp.status_code == 303
        assert parse_qs(urlsplit(resp.headers["location"]).query)["error"] == ["SOCIAL_AUTH_CANCELLED"]
