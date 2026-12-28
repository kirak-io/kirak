"""Auth emails go through the app's own email provider, else an email relay (kirak/auth/utils/auth_email.py)."""
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations import close_account, email_change, register, request_reset_password
from kirak.auth.utils import auth_email
from kirak.core.exceptions import KirakException

RELAY_TOKEN_ENV = "KIRAK_AUTH_EMAIL_RELAY_TOKEN"
RELAY_URL = "https://relay.example.com/send"
RELAY_TOKEN = "relay-token-123"
LINK = "https://app.example.com/auth/verify-email?token=abc"


class FakeRelay:
    """Answers the relay POSTs and keeps them."""

    def __init__(self, status=200, body=None, error=None):
        self.status, self.body, self.error = status, body, error
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx.Response(self.status, json=self.body if self.body is not None else {"id": "m-1"})

    def sent(self):
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def relay(mock_auth, monkeypatch):
    fake = FakeRelay()
    mock_auth.kirak.manifest.auth.email_relay_url = RELAY_URL
    monkeypatch.setenv(RELAY_TOKEN_ENV, RELAY_TOKEN)
    monkeypatch.setattr(auth_email, "_client",
                        lambda url: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    return fake


class TestRelayClient:
    def test_on_cloudflare_workers_it_sends_through_fetch(self, monkeypatch):
        """Pyodide has no sockets: a plain httpx client fails there, so the relay was unreachable."""
        from kirak.core import http
        from kirak.core.fetch_transport import FetchTransport

        monkeypatch.setattr(http, "ON_WORKERS", True)
        assert isinstance(auth_email._client(RELAY_URL)._transport, FetchTransport)

    async def test_it_sends_only_to_the_relays_host(self):
        from kirak.core.http import HostNotAllowed

        async with auth_email._client(RELAY_URL) as client:
            with pytest.raises(HostNotAllowed):
                await client.post("https://elsewhere.example.com/send", json={})


@pytest.fixture(autouse=True)
def no_relay_env(monkeypatch):
    monkeypatch.delenv(RELAY_TOKEN_ENV, raising=False)


@pytest.fixture
def verification_key(monkeypatch):
    value = Fernet.generate_key().decode()
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", value)
    return value


def _no_provider(auth):
    auth.notifications = None
    return auth


class TestSendAuthEmail:
    async def test_the_apps_own_provider_wins_and_the_relay_is_not_called(self, mock_auth, relay):
        mock_auth.notifications.send_email = AsyncMock(return_value={"statusCode": 200})
        await auth_email.send_auth_email(mock_auth, auth_email.VERIFICATION, "a@x.io", {"verification_link": LINK})
        mock_auth.notifications.send_email.assert_awaited_once_with(
            {"to": "a@x.io", "template_name": "verification", "template_params": {"verification_link": LINK}})
        assert relay.requests == []

    async def test_a_notifications_module_without_an_email_provider_uses_the_relay(self, mock_auth, relay):
        mock_auth.notifications.has_provider = lambda channel: False
        mock_auth.notifications.send_email = AsyncMock()
        await auth_email.send_auth_email(mock_auth, auth_email.VERIFICATION, "a@x.io", {"verification_link": LINK})
        mock_auth.notifications.send_email.assert_not_awaited()
        assert len(relay.requests) == 1

    async def test_the_relay_gets_kind_to_params_and_the_bearer_token(self, mock_auth, relay):
        await auth_email.send_auth_email(_no_provider(mock_auth), auth_email.RESET_PASSWORD, "a@x.io",
                                         {"user_name": "A", "reset_link": LINK})
        request = relay.requests[0]
        assert (request.method, str(request.url)) == ("POST", RELAY_URL)
        assert request.headers["Authorization"] == f"Bearer {RELAY_TOKEN}"
        assert relay.sent() == [{"kind": "reset_password", "to": "a@x.io",
                                 "params": {"user_name": "A", "reset_link": LINK}}]

    async def test_without_provider_or_relay_it_is_not_configured(self, mock_auth):
        with pytest.raises(KirakException) as ei:
            await auth_email.send_auth_email(_no_provider(mock_auth), auth_email.VERIFICATION, "a@x.io", {})
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_NOT_CONFIGURED", 503)

    @pytest.mark.parametrize("missing", ["url", "token"])
    async def test_the_relay_needs_both_settings(self, mock_auth, relay, monkeypatch, missing):
        if missing == "url":
            mock_auth.kirak.manifest.auth.email_relay_url = ""
        else:
            monkeypatch.delenv(RELAY_TOKEN_ENV)
        assert auth_email.auth_email_available(_no_provider(mock_auth)) is False
        with pytest.raises(KirakException) as ei:
            await auth_email.send_auth_email(mock_auth, auth_email.VERIFICATION, "a@x.io", {})
        assert ei.value.code == "EMAIL_NOT_CONFIGURED"
        assert relay.requests == []

    async def test_a_429_is_relay_limit_reached(self, mock_auth, relay):
        relay.status, relay.body = 429, {"error": {"code": "LIMIT_REACHED", "message": "50 a day"}}
        with pytest.raises(KirakException) as ei:
            await auth_email.send_auth_email(_no_provider(mock_auth), auth_email.VERIFICATION, "a@x.io", {})
        assert (ei.value.code, ei.value.status_code) == ("RELAY_LIMIT_REACHED", 429)
        assert ei.value.details["relay_code"] == "LIMIT_REACHED"
        assert "50 a day" in ei.value.message

    async def test_another_refusal_is_relay_send_failed(self, mock_auth, relay):
        relay.status, relay.body = 400, {"error": {"code": "LINK_NOT_ALLOWED", "message": "bad host"}}
        with pytest.raises(KirakException) as ei:
            await auth_email.send_auth_email(_no_provider(mock_auth), auth_email.VERIFICATION, "a@x.io", {})
        assert (ei.value.code, ei.value.status_code) == ("RELAY_SEND_FAILED", 502)
        assert ei.value.details == {"relay_code": "LINK_NOT_ALLOWED", "status": 400}

    async def test_a_relay_that_cannot_be_reached_is_relay_unavailable(self, mock_auth, relay):
        relay.error = httpx.ConnectTimeout("timed out")
        with pytest.raises(KirakException) as ei:
            await auth_email.send_auth_email(_no_provider(mock_auth), auth_email.VERIFICATION, "a@x.io", {})
        assert (ei.value.code, ei.value.status_code) == ("RELAY_UNAVAILABLE", 502)


class TestRegisterWithTheRelay:
    def _prepare(self, mock_auth, base_url="https://app.example.com"):
        mock_auth.kirak.configure("exists", {"data": {"exists": False}})
        mock_auth.kirak.configure("create:users", {"statusCode": 200, "data": {"id": 9}})
        mock_auth.kirak.manifest.base_url = base_url
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": LINK}})
        return _no_provider(mock_auth)

    async def _register(self, mock_auth):
        return await register._register(mock_auth, "users", {"email": "new@x.io", "password": "StrongPass123!"})

    async def test_the_verification_email_goes_through_the_relay(self, mock_auth, relay, verification_key):
        result = await self._register(self._prepare(mock_auth))
        assert result["data"]["verification_email_sent"] is True
        assert relay.sent() == [{"kind": "verification", "to": "new@x.io", "params": {"verification_link": LINK}}]

    @pytest.mark.parametrize("status", [429, 500])
    async def test_a_refused_email_still_creates_the_user(self, mock_auth, relay, verification_key, status):
        relay.status, relay.body = status, {"error": {"code": "X", "message": "no"}}
        result = await self._register(self._prepare(mock_auth))
        assert result["statusCode"] == 200
        assert result["data"]["user"]["email"] == "new@x.io"
        assert result["data"]["verification_email_sent"] is False

    async def test_an_unreachable_relay_still_creates_the_user(self, mock_auth, relay, verification_key):
        relay.error = httpx.ConnectError("refused")
        result = await self._register(self._prepare(mock_auth))
        assert result["data"]["verification_email_sent"] is False

    async def test_a_local_app_without_relay_still_prints_the_link(self, mock_auth, verification_key, capsys):
        result = await self._register(self._prepare(mock_auth, base_url="http://localhost:8000"))
        assert result["data"]["verification_email_sent"] is False
        assert LINK in capsys.readouterr().err


class TestOtherAuthEmailsWithTheRelay:
    async def test_password_reset(self, mock_auth, relay):
        mock_auth.kirak.configure("fetch:users", {"data": [{"id": 3, "email": "a@x.io", "first_name": "Ann"}]})
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": LINK}})
        await request_reset_password._request_reset_password(_no_provider(mock_auth), "users", {"email": "a@x.io"})
        assert relay.sent() == [{"kind": "reset_password", "to": "a@x.io",
                                 "params": {"user_name": "Ann", "reset_link": LINK}}]

    async def test_password_reset_of_a_user_without_a_first_name_greets_the_address(self, mock_auth, relay):
        """The users row has first_name None (registered without a name): not "None"."""
        mock_auth.kirak.configure("fetch:users", {"data": [{"id": 3, "email": "ann@x.io", "first_name": None}]})
        mock_auth.generate_verification_link = AsyncMock(
            return_value={"success": True, "data": {"secure_link": LINK}})
        await request_reset_password._request_reset_password(_no_provider(mock_auth), "users", {"email": "ann@x.io"})
        assert relay.sent()[0]["params"]["user_name"] == "ann"

    async def test_email_change_works_with_the_relay_alone(self, mock_auth, relay, verification_key):
        mock_auth.kirak.fetch = AsyncMock(side_effect=lambda model, where=None, **o: {
            "statusCode": 200, "data": [{"id": 7, "email": "alice@x.io"}] if (where or {}).get("id") == 7 else []})
        result = await email_change._request_email_change(
            _no_provider(mock_auth), "auth", {"new_email": "new@x.io", "_kirak_caller": {"user_id": 7, "role": "user"}})
        assert result["statusCode"] == 200
        sent = relay.sent()[0]
        assert (sent["kind"], sent["to"]) == ("email_change", "new@x.io")
        assert "/auth/email/verify-change?token=" in sent["params"]["verification_link"]

    async def test_the_old_address_notice(self, mock_auth, relay):
        await email_change._notify_old_address(_no_provider(mock_auth), "alice@x.io", "new@x.io")
        sent = relay.sent()[0]
        assert (sent["kind"], sent["to"]) == ("email_changed", "alice@x.io")
        assert sent["params"]["new_email"] != "new@x.io"  # masked, as with the app's own provider

    async def test_account_closed(self, mock_auth, relay):
        await close_account._notify_closed(_no_provider(mock_auth), {"email": "a@x.io"},
                                           datetime(2027, 1, 2, 3, 4, tzinfo=timezone.utc))
        sent = relay.sent()[0]
        assert (sent["kind"], sent["to"]) == ("account_closed", "a@x.io")
        assert sent["params"]["purge_date"] == "02 January 2027, 03:04 UTC"

    async def test_without_provider_or_relay_nothing_is_sent_and_nothing_fails(self, mock_auth):
        await email_change._notify_old_address(_no_provider(mock_auth), "alice@x.io", "new@x.io")
        await close_account._notify_closed(mock_auth, {"email": "a@x.io"}, datetime.now(timezone.utc))
