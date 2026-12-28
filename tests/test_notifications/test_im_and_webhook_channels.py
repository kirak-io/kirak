# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""im and webhook channels, and the Twilio, Apple Push, Huawei, Slack, Discord, Telegram providers."""

import asyncio
import hashlib
import hmac
import importlib.util
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

_twilio_installed = importlib.util.find_spec("twilio") is not None
_aioapns_installed = importlib.util.find_spec("aioapns") is not None

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import NotificationsManifest
from kirak.notifications.notifications import Notifications
from kirak.notifications.preferences import NoOpPreferences
from kirak.notifications.operations.send_im import _send_im
from kirak.notifications.operations.send_webhook import _send_webhook
from kirak.notifications.providers.base import IMProvider, WebhookProvider
from kirak.notifications.services.discord import DiscordProvider
from kirak.notifications.services.huawei import HuaweiProvider
from kirak.notifications.services.slack import SlackProvider
from kirak.notifications.services.telegram import TelegramProvider
from kirak.notifications.services.webhook import GenericWebhookProvider, sign
from kirak.notifications.utils import http as http_utils


class _Requests(list):
    """Captured requests; respond(fn) sets the handler(request) -> httpx.Response."""

    def __init__(self):
        super().__init__()
        self.handler = lambda request: httpx.Response(200, json={})

    def respond(self, fn):
        self.handler = fn


@pytest.fixture
def resolves_to(monkeypatch):
    """Make every DNS lookup answer the given address."""
    def answer(address):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET

        async def getaddrinfo(self, host, port, **kwargs):
            return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    return answer


@pytest.fixture
def http(monkeypatch):
    seen = _Requests()
    real_client = http_utils.http.client

    def handler(request):
        seen.append(request)
        return seen.handler(request)

    def client_factory(**kwargs):
        return real_client(**{**kwargs, "transport": httpx.MockTransport(handler)})

    monkeypatch.setattr(http_utils.http, "client", client_factory)
    return seen


def _json(request):
    return json.loads(request.content)


class TestTelegram:
    async def test_sends_to_the_bot_api_and_returns_the_message_id(self, http):
        http.respond(lambda r: httpx.Response(200, json={"ok": True, "result": {"message_id": 42}}))
        provider = TelegramProvider({"bot_token": "T0KEN"})
        result = await provider.send("123", "hello")
        assert result == {"message": "Message sent via Telegram", "id": "42"}
        assert str(http[0].url) == "https://api.telegram.org/botT0KEN/sendMessage"
        assert _json(http[0]) == {"chat_id": "123", "text": "hello"}

    async def test_platform_error_becomes_im_error(self, http):
        http.respond(lambda r: httpx.Response(400, json={"ok": False, "error_code": 400, "description": "chat not found"}))
        with pytest.raises(KirakException) as exc_info:
            await TelegramProvider({"bot_token": "T"}).send("1", "x")
        assert (exc_info.value.code, exc_info.value.status_code) == ("IM_ERROR", 400)
        assert "chat not found" in exc_info.value.details["reason"]
        assert exc_info.value.details["provider_code"] == "400"

    async def test_connection_failure_becomes_im_error(self, http):
        def boom(request):
            raise httpx.ConnectError("no route")
        http.respond(boom)
        with pytest.raises(KirakException) as exc_info:
            await TelegramProvider({"bot_token": "T"}).send("1", "x")
        assert exc_info.value.code == "IM_ERROR"

    def test_bot_token_is_required(self):
        with pytest.raises(ConfigurationError):
            TelegramProvider({"name": "alerts"})


class TestSlack:
    async def test_posts_with_a_bearer_token_and_blocks(self, http):
        http.respond(lambda r: httpx.Response(200, json={"ok": True, "ts": "1.2", "channel": "C1"}))
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
        result = await SlackProvider({"bot_token": "xoxb-1"}).send("C1", "hi", blocks=blocks)
        assert result["id"] == "1.2" and result["channel"] == "C1"
        assert http[0].headers["Authorization"] == "Bearer xoxb-1"
        assert _json(http[0]) == {"channel": "C1", "text": "hi", "blocks": blocks}

    async def test_blocks_are_omitted_when_not_given(self, http):
        http.respond(lambda r: httpx.Response(200, json={"ok": True, "ts": "1"}))
        await SlackProvider({"bot_token": "x"}).send("C1", "hi")
        assert "blocks" not in _json(http[0])

    async def test_ok_false_becomes_im_error_with_the_slack_error_code(self, http):
        http.respond(lambda r: httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))
        with pytest.raises(KirakException) as exc_info:
            await SlackProvider({"bot_token": "x"}).send("C9", "hi")
        assert exc_info.value.code == "IM_ERROR"
        assert exc_info.value.details["provider_code"] == "channel_not_found"

    async def test_non_json_response_is_an_error_not_a_crash(self, http):
        http.respond(lambda r: httpx.Response(502, text="bad gateway"))
        with pytest.raises(KirakException) as exc_info:
            await SlackProvider({"bot_token": "x"}).send("C9", "hi")
        assert exc_info.value.code == "IM_ERROR"


class TestDiscord:
    async def test_posts_to_the_channel_with_a_bot_authorization(self, http):
        http.respond(lambda r: httpx.Response(200, json={"id": "999"}))
        result = await DiscordProvider({"bot_token": "BT"}).send("555", "hi")
        assert result["id"] == "999"
        assert str(http[0].url) == "https://discord.com/api/v10/channels/555/messages"
        assert http[0].headers["Authorization"] == "Bot BT"
        assert _json(http[0]) == {"content": "hi"}

    async def test_http_error_becomes_im_error(self, http):
        http.respond(lambda r: httpx.Response(403, json={"code": 50013, "message": "Missing Permissions"}))
        with pytest.raises(KirakException) as exc_info:
            await DiscordProvider({"bot_token": "BT"}).send("555", "hi")
        assert exc_info.value.code == "IM_ERROR"
        assert exc_info.value.details["provider_code"] == "50013"


class TestGenericWebhook:
    SECRET = "s3cret"

    async def test_body_is_signed_so_a_receiver_can_verify_it(self, http):
        http.respond(lambda r: httpx.Response(204))
        provider = GenericWebhookProvider({"url": "https://hooks.example.com/k", "secret_key": self.SECRET})
        result = await provider.send(None, "order.shipped", {"order_id": 7})
        assert result["status_code"] == 204

        request = http[0]
        timestamp = request.headers["X-Kirak-Timestamp"]
        expected = hmac.new(self.SECRET.encode(), timestamp.encode() + b"." + request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Kirak-Signature"] == f"sha256={expected}"
        body = _json(request)
        assert body["event"] == "order.shipped" and body["data"] == {"order_id": 7}
        assert str(body["timestamp"]) == timestamp

    def test_sign_is_bound_to_the_timestamp(self):
        assert sign("k", "1", b"{}") != sign("k", "2", b"{}")

    async def test_unsigned_when_no_secret_is_configured(self, http):
        http.respond(lambda r: httpx.Response(200))
        await GenericWebhookProvider({"url": "https://hooks.example.com/k"}).send(None, "e", {})
        assert "X-Kirak-Signature" not in http[0].headers

    async def test_non_2xx_becomes_webhook_error_with_the_status(self, http):
        http.respond(lambda r: httpx.Response(500, text="oops"))
        with pytest.raises(KirakException) as exc_info:
            await GenericWebhookProvider({"url": "https://hooks.example.com/k"}).send(None, "e", {})
        assert (exc_info.value.code, exc_info.value.status_code) == ("WEBHOOK_ERROR", 502)
        assert exc_info.value.details["provider_status"] == 500
        assert "oops" not in str(exc_info.value.details)

    async def test_per_call_url_is_refused_by_default(self, http):
        provider = GenericWebhookProvider({"url": "https://hooks.example.com/k"})
        with pytest.raises(KirakException) as exc_info:
            await provider.send("http://169.254.169.254/", "e", {})
        assert exc_info.value.code == "WEBHOOK_URL_NOT_ALLOWED"
        assert exc_info.value.status_code == 400
        assert http == []

    async def test_no_url_anywhere_is_400_when_the_call_must_name_one(self, http):
        """An instance with allow_url_override and no url, called without to, answered
        500 CONFIGURATION_ERROR although the caller only had to pass to."""
        provider = GenericWebhookProvider({"allow_url_override": True})
        with pytest.raises(KirakException) as exc_info:
            await provider.send(None, "e", {})
        assert (exc_info.value.code, exc_info.value.status_code) == ("MISSING_TO", 400)
        assert http == []

    async def test_per_call_url_is_used_when_the_instance_allows_it(self, http, resolves_to):
        resolves_to("93.184.216.34")
        http.respond(lambda r: httpx.Response(200))
        provider = GenericWebhookProvider({"allow_url_override": True})
        await provider.send("https://customer.example.com/h", "e", {})
        assert str(http[0].url) == "https://customer.example.com/h"

    @pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.0.10", "169.254.169.254", "::1",
                                         "fd00::1", "::ffff:127.0.0.1", "100.64.0.1"])
    async def test_per_call_url_to_a_private_address_is_refused(self, http, resolves_to, address):
        resolves_to(address)
        provider = GenericWebhookProvider({"allow_url_override": True})
        with pytest.raises(KirakException) as exc_info:
            await provider.send("https://rebound.example.com/h", "e", {})
        assert (exc_info.value.code, exc_info.value.status_code) == ("WEBHOOK_URL_NOT_ALLOWED", 400)
        assert http == []

    async def test_per_call_url_must_be_https(self, http, resolves_to):
        resolves_to("93.184.216.34")
        provider = GenericWebhookProvider({"allow_url_override": True})
        with pytest.raises(KirakException) as exc_info:
            await provider.send("http://customer.example.com/h", "e", {})
        assert exc_info.value.code == "WEBHOOK_URL_NOT_ALLOWED"
        assert http == []

    async def test_the_configured_url_is_not_checked(self, http):
        """The url in kirak.json is the developer's own: a local receiver over http stays allowed."""
        http.respond(lambda r: httpx.Response(200))
        await GenericWebhookProvider({"url": "http://127.0.0.1:9000/h"}).send(None, "e", {})
        assert str(http[0].url) == "http://127.0.0.1:9000/h"

    async def test_url_must_be_http_or_https(self, http):
        provider = GenericWebhookProvider({"url": "file:///etc/passwd"})
        with pytest.raises(KirakException) as exc_info:
            await provider.send(None, "e", {})
        assert exc_info.value.code == "WEBHOOK_ERROR"

    async def test_missing_url_is_a_configuration_error(self):
        with pytest.raises(ConfigurationError):
            await GenericWebhookProvider({"name": "billing"}).send(None, "e", {})


class TestHuawei:
    TOKEN_URL = "oauth-login.cloud.huawei.com"

    def _provider(self):
        return HuaweiProvider({"app_id": "app1", "client_secret": "sec"})

    def _router(self, push_replies):
        """Token endpoint always succeeds; the push endpoint answers from push_replies in order."""
        replies = list(push_replies)

        def route(request):
            if self.TOKEN_URL in str(request.url):
                return httpx.Response(200, json={"access_token": f"tok-{len(replies)}", "expires_in": 3600})
            return httpx.Response(200, json=replies.pop(0))
        return route

    async def test_success_reports_every_token_delivered(self, http):
        http.respond(self._router([{"code": "80000000", "msg": "Success", "requestId": "r1"}]))
        result = await self._provider().send(["a", "b"], "T", "B", data={"k": "v"})
        assert result["success_count"] == 2 and result["failure_count"] == 0
        push = http[-1]
        assert str(push.url) == "https://push-api.cloud.huawei.com/v1/app1/messages:send"
        message = _json(push)["message"]
        assert message["token"] == ["a", "b"] and message["data"] == '{"k": "v"}'

    async def test_token_is_cached_between_sends(self, http):
        ok = {"code": "80000000", "msg": "Success"}
        http.respond(self._router([ok, ok]))
        provider = self._provider()
        await provider.send(["a"], "T", "B")
        await provider.send(["a"], "T", "B")
        assert sum(self.TOKEN_URL in str(r.url) for r in http) == 1

    async def test_rejected_token_is_refreshed_and_the_send_retried(self, http):
        http.respond(self._router([
            {"code": "80200003", "msg": "expired"},
            {"code": "80000000", "msg": "Success"},
        ]))
        result = await self._provider().send(["a"], "T", "B")
        assert result["success_count"] == 1
        assert sum(self.TOKEN_URL in str(r.url) for r in http) == 2

    async def test_partial_success_is_reported_not_raised(self, http):
        msg = json.dumps({"success": 1, "failure": 1, "illegal_tokens": ["b"]})
        http.respond(self._router([{"code": "80100000", "msg": msg}]))
        result = await self._provider().send(["a", "b"], "T", "B")
        assert (result["success_count"], result["failure_count"]) == (1, 1)
        assert result["failures"] == [
            {"token": "b", "error": "INVALID_TOKEN", "gateway_error": "illegal_token", "invalid_token": True}]

    async def test_nothing_delivered_raises_push_error(self, http):
        http.respond(self._router([{"code": "80300007", "msg": "invalid token"}]))
        with pytest.raises(KirakException) as exc_info:
            await self._provider().send(["a"], "T", "B")
        assert exc_info.value.code == "PUSH_ERROR"
        assert exc_info.value.details["provider_code"] == "80300007"

    async def test_oauth_failure_becomes_push_error(self, http):
        http.respond(lambda r: httpx.Response(401, json={"error": "invalid_client", "error_description": "bad secret"}))
        with pytest.raises(KirakException) as exc_info:
            await self._provider().send(["a"], "T", "B")
        assert (exc_info.value.code, exc_info.value.status_code) == ("PUSH_ERROR", 502)
        assert "bad secret" in exc_info.value.details["reason"]


@pytest.mark.skipif(not _twilio_installed, reason="twilio not installed")
class TestTwilio:
    def _provider(self, **config):
        from kirak.notifications.services.twilio import TwilioProvider
        provider = TwilioProvider({"account_sid": "AC1", "auth_token": "tok", **config})
        provider.client = MagicMock()
        provider.client.messages.create.return_value = SimpleNamespace(sid="SM1")
        return provider

    async def test_sends_from_the_configured_number(self):
        provider = self._provider(from_number="+15550001")
        result = await provider.send("+15550002", "hi")
        assert result["id"] == "SM1"
        provider.client.messages.create.assert_called_once_with(to="+15550002", body="hi", from_="+15550001")

    async def test_messaging_service_wins_over_a_number(self):
        provider = self._provider(from_number="+15550001", messaging_service_sid="MG1")
        await provider.send("+15550002", "hi")
        assert provider.client.messages.create.call_args.kwargs["messaging_service_sid"] == "MG1"
        assert "from_" not in provider.client.messages.create.call_args.kwargs

    async def test_falls_back_to_the_module_wide_sender(self):
        provider = self._provider()
        provider.notifications = SimpleNamespace(config=SimpleNamespace(sms_from_number="+15559999"))
        await provider.send("+15550002", "hi")
        assert provider.client.messages.create.call_args.kwargs["from_"] == "+15559999"

    async def test_no_sender_anywhere_is_an_error(self):
        with pytest.raises(KirakException) as exc_info:
            await self._provider().send("+15550002", "hi")
        assert exc_info.value.code == "SMS_ERROR"

    async def test_twilio_rest_error_becomes_sms_error(self):
        from twilio.base.exceptions import TwilioRestException
        provider = self._provider(from_number="+1")
        provider.client.messages.create.side_effect = TwilioRestException(400, "http://x", msg="bad number", code=21211)
        with pytest.raises(KirakException) as exc_info:
            await provider.send("nope", "hi")
        assert exc_info.value.code == "SMS_ERROR"
        assert exc_info.value.details["provider_code"] == 21211

    def test_credentials_are_required(self):
        from kirak.notifications.services.twilio import TwilioProvider
        with pytest.raises(ConfigurationError):
            TwilioProvider({"name": "t", "account_sid": "AC1"})


@pytest.mark.skipif(not _aioapns_installed, reason="aioapns not installed")
class TestApn:
    @pytest.fixture(autouse=True)
    def key_file(self, tmp_path):
        # The provider checks the key file exists; APNs itself is mocked, so its content is not read.
        self.key_path = str(tmp_path / "k.p8")
        (tmp_path / "k.p8").write_text("key")

    def _provider(self, results):
        from kirak.notifications.services.apn import ApnProvider
        with patch("kirak.notifications.services.apn.APNs") as apns:
            provider = ApnProvider({
                "apn_key_path": self.key_path, "apn_key_id": "K1", "apn_team_id": "T1",
                "apn_bundle_id": "com.acme.app",
            })
        provider.client.send_notification = AsyncMock(side_effect=results)
        provider.apns_class = apns
        return provider

    @staticmethod
    def _result(ok, reason=None):
        return SimpleNamespace(is_successful=ok, description=reason, status="200" if ok else "410",
                               notification_id="apns-1" if ok else None)

    def test_key_settings_are_passed_to_the_client_and_sandbox_defaults_off(self):
        provider = self._provider([])
        provider.apns_class.assert_called_once_with(
            key=self.key_path, key_id="K1", team_id="T1", topic="com.acme.app", use_sandbox=False,
        )

    async def test_alert_payload_is_built_and_data_merged(self):
        provider = self._provider([self._result(True)])
        await provider.send(["tok"], "Title", "Body", data={"order": "7"})
        request = provider.client.send_notification.call_args.args[0]
        assert request.device_token == "tok"
        assert request.message == {"aps": {"alert": {"title": "Title", "body": "Body"}}, "order": "7"}

    async def test_partial_success_is_reported_not_raised(self):
        provider = self._provider([self._result(True), self._result(False, "Unregistered")])
        result = await provider.send(["a", "b"], "T", "B")
        assert (result["success_count"], result["failure_count"], result["ids"]) == (1, 1, ["apns-1"])
        assert result["failures"] == [
            {"token": "b", "error": "INVALID_TOKEN", "gateway_error": "Unregistered", "invalid_token": True}]

    async def test_nothing_delivered_raises_push_error(self):
        provider = self._provider([self._result(False, "BadDeviceToken")])
        with pytest.raises(KirakException) as exc_info:
            await provider.send(["a"], "T", "B")
        # The app can still drop the dead token: the failures are in the error's details
        assert exc_info.value.details["failures"] == [
            {"token": "a", "error": "INVALID_TOKEN", "gateway_error": "BadDeviceToken", "invalid_token": True}]
        assert exc_info.value.code == "PUSH_ERROR"
        assert exc_info.value.details["provider_code"] == "BadDeviceToken"

    async def test_client_exception_becomes_push_error(self):
        provider = self._provider([RuntimeError("connection reset")])
        with pytest.raises(KirakException) as exc_info:
            await provider.send(["a"], "T", "B")
        assert exc_info.value.code == "PUSH_ERROR"

    def test_key_settings_are_required(self):
        from kirak.notifications.services.apn import ApnProvider
        with pytest.raises(ConfigurationError):
            ApnProvider({"name": "ios", "apn_key_path": "/k.p8"})


class _FakeIM(IMProvider):
    TYPE_NAME = "fake_im"

    async def send(self, to, text, blocks=None, **kwargs):
        return {"success": True, "id": f"im-by-{self.instance_name}:{to}"}


class _FakeWebhook(WebhookProvider):
    TYPE_NAME = "fake_webhook"

    async def send(self, to, event, data, **kwargs):
        return {"delivered": event, "by": self.instance_name}


TWO_IM = {"default_provider": "ops", "providers": {"ops": {"type": "fake_im"}, "eng": {"type": "fake_im"}}}
ONE_WEBHOOK = {"default_provider": "billing", "providers": {"billing": {"type": "fake_webhook"}}}


def _notifications(im=None, webhook=None):
    manifest = NotificationsManifest(im=im or {}, webhook=webhook or {})
    module = Notifications(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(notifications=manifest)))
    module.register_provider("im", "fake_im", _FakeIM)
    module.register_provider("webhook", "fake_webhook", _FakeWebhook)
    return module


class _Prefs(NoOpPreferences):
    def __init__(self, channel_enabled=True, event_enabled=True):
        super().__init__({"marketing": {"channels": ["im", "webhook"]}})
        self._channel, self._event = channel_enabled, event_enabled

    async def is_channel_enabled(self, params):
        return {"data": {"enabled": self._channel}}

    async def is_event_enabled(self, params):
        return {"data": {"enabled": self._event, "source": "user"}}


@pytest.mark.stub_answers  # _FakeIM and _FakeWebhook answer with placeholder data
class TestSendIm:
    async def test_default_provider_is_used(self):
        result = await _send_im(_notifications(im=TWO_IM), "notifications", {"to": "C1", "text": "hi"})
        assert result["data"]["id"] == "im-by-ops:C1"
        assert "success" not in result["data"]

    async def test_provider_param_selects_another_instance(self):
        params = {"to": "C1", "text": "hi", "provider": "eng"}
        result = await _send_im(_notifications(im=TWO_IM), "notifications", params)
        assert result["data"]["id"] == "im-by-eng:C1"

    async def test_unlisted_provider_is_a_400(self):
        params = {"to": "C1", "text": "hi", "provider": "slack"}
        with pytest.raises(KirakException) as exc_info:
            await _send_im(_notifications(im=TWO_IM), "notifications", params)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400

    async def test_channel_with_no_providers_is_not_configured(self):
        with pytest.raises(KirakException) as exc_info:
            await _send_im(_notifications(), "notifications", {"to": "C1", "text": "hi"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    @pytest.mark.parametrize("params,code", [
        (None, "MISSING_PARAMS"),
        ({"text": "hi"}, "MISSING_RECIPIENT"),
        ({"to": "C1"}, "MISSING_MESSAGE"),
    ])
    async def test_required_params(self, params, code):
        with pytest.raises(KirakException) as exc_info:
            await _send_im(_notifications(im=TWO_IM), "notifications", params)
        assert exc_info.value.code == code
        assert exc_info.value.status_code == 400

    async def test_opted_out_user_is_denied(self, monkeypatch):
        module = _notifications(im=TWO_IM)
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _Prefs(channel_enabled=False)))
        with pytest.raises(KirakException) as exc_info:
            await _send_im(module, "notifications", {"to": "C1", "text": "hi", "user_id": 1})
        assert exc_info.value.code == "PREFERENCE_DENIED"
        assert exc_info.value.details["reason"] == "user_opted_out_of_im"

    async def test_unknown_provider_error_is_wrapped_as_im_error(self):
        class Broken(_FakeIM):
            async def send(self, *args, **kwargs):
                raise RuntimeError("boom")
        module = _notifications(im={"default_provider": "b", "providers": {"b": {"type": "broken"}}})
        module.register_provider("im", "broken", Broken)
        with pytest.raises(KirakException) as exc_info:
            await _send_im(module, "notifications", {"to": "C1", "text": "hi"})
        assert exc_info.value.code == "IM_ERROR"

    async def test_success_false_from_a_custom_provider_is_an_error(self):
        class Legacy(_FakeIM):
            async def send(self, *args, **kwargs):
                return {"success": False, "error": "rate limited"}
        module = _notifications(im={"default_provider": "l", "providers": {"l": {"type": "legacy"}}})
        module.register_provider("im", "legacy", Legacy)
        with pytest.raises(KirakException) as exc_info:
            await _send_im(module, "notifications", {"to": "C1", "text": "hi"})
        assert exc_info.value.code == "PROVIDER_SEND_FAILED"


@pytest.mark.stub_answers  # _FakeIM and _FakeWebhook answer with placeholder data
class TestSendWebhook:
    async def test_delivers_with_the_default_provider(self):
        result = await _send_webhook(_notifications(webhook=ONE_WEBHOOK), "notifications", {"event": "order.paid"})
        assert result["data"] == {"delivered": "order.paid", "by": "billing"}

    async def test_event_is_required(self):
        with pytest.raises(KirakException) as exc_info:
            await _send_webhook(_notifications(webhook=ONE_WEBHOOK), "notifications", {"data": {}})
        assert exc_info.value.code == "MISSING_EVENT"

    async def test_unlisted_provider_is_a_400(self):
        params = {"event": "e", "provider": "other"}
        with pytest.raises(KirakException) as exc_info:
            await _send_webhook(_notifications(webhook=ONE_WEBHOOK), "notifications", params)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    async def test_opted_out_user_is_denied(self, monkeypatch):
        module = _notifications(webhook=ONE_WEBHOOK)
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _Prefs(event_enabled=False)))
        with pytest.raises(KirakException) as exc_info:
            await _send_webhook(module, "notifications", {"event": "e", "user_id": 1, "event_type": "marketing"})
        assert exc_info.value.code == "PREFERENCE_DENIED"
        assert exc_info.value.details["reason"] == "user_opted_out_of_marketing"


class TestWiring:
    def test_five_channels_each_have_a_provider_set(self):
        assert set(_notifications()._provider_sets) == {"email", "sms", "push", "im", "webhook"}

    def test_operations_are_registered_for_hooks_and_dispatch(self):
        module = _notifications()
        module._setup_module()
        assert {"_send_im", "_send_webhook"} <= set(module.operations)

    def test_secrets_are_scoped_to_channel_and_instance(self, monkeypatch):
        monkeypatch.setenv("KIRAK_NOTIFICATION_IM_OPS_SLACK_BOT_TOKEN", "xoxb-ops")
        monkeypatch.setenv("KIRAK_NOTIFICATION_IM_ENG_DISCORD_BOT_TOKEN", "discord-eng")
        module = _notifications(im={
            "default_provider": "ops_slack",
            "providers": {"ops_slack": {"type": "slack"}, "eng_discord": {"type": "discord"}},
        })
        assert module._get_im_provider("ops_slack").config["bot_token"] == "xoxb-ops"
        assert module._get_im_provider("eng_discord").config["bot_token"] == "discord-eng"

    def test_bot_token_in_kirak_json_is_rejected(self):
        module = _notifications(im={
            "default_provider": "s", "providers": {"s": {"type": "slack", "bot_token": "xoxb-leak"}},
        })
        with pytest.raises(ConfigurationError, match="environment variables"):
            module._get_im_provider("s")

    def test_webhook_secret_comes_from_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_NOTIFICATION_WEBHOOK_BILLING_SECRET_KEY", "whsec")
        module = _notifications(webhook={
            "default_provider": "billing",
            "providers": {"billing": {"type": "generic", "url": "https://hooks.example.com/k"}},
        })
        assert module._get_webhook_provider().config["secret_key"] == "whsec"

    def test_register_provider_rejects_a_class_from_the_wrong_channel(self):
        with pytest.raises(TypeError):
            _notifications().register_provider("im", "wrong", _FakeWebhook)

    def test_kirak_json_shape_validates_against_the_manifest_schema(self):
        from kirak import schemas
        schemas.validator("manifest").validate({
            "notifications": {
                "im": {"default_provider": "ops", "providers": {"ops": {"type": "slack"}}},
                "webhook": {"default_provider": "b", "providers": {"b": {"type": "generic", "url": "https://x"}}},
                "sms": {"default_provider": "tw", "providers": {"tw": {"type": "twilio", "from_number": "+1"}}},
                "push": {"default_provider": "ios", "providers": {"ios": {"type": "apn"}, "hw": {"type": "huawei"}}},
            }
        })


class TestSendMultiWithNewChannels:
    async def test_im_and_webhook_are_dispatched(self, monkeypatch):
        module = _notifications(im=TWO_IM, webhook=ONE_WEBHOOK)
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _Prefs()))
        module.send_im = AsyncMock(return_value={"status": "success", "data": {"id": "m"}})
        module.send_webhook = AsyncMock(return_value={"status": "success", "data": {}})
        result = await module.send_multi({
            "user_id": 1, "channels": ["im", "webhook"],
            "data": {"im": {"to": "C1", "text": "hi"}, "webhook": {"event": "e"}},
        })
        assert set(result["data"]["results"]) == {"im", "webhook"}
        assert module.send_im.call_args.args[0]["to"] == "C1"
        assert module.send_webhook.call_args.args[0]["user_id"] == 1

    async def test_a_failing_im_channel_is_reported_per_channel(self, monkeypatch):
        module = _notifications(webhook=ONE_WEBHOOK)
        monkeypatch.setattr(Notifications, "preferences", property(lambda self: _Prefs()))
        module.send_webhook = AsyncMock(return_value={"status": "success", "data": {}})
        result = await module.send_multi({
            "user_id": 1, "channels": ["im", "webhook"],
            "data": {"im": {"to": "C1", "text": "hi"}, "webhook": {"event": "e"}},
        })
        assert result["data"]["results"]["im"]["error"] == "PROVIDER_NOT_CONFIGURED"
        assert result["data"]["results"]["webhook"]["status"] == "success"


class TestSendInbox:
    async def test_send_inbox_is_checked_against_its_catalog_params(self):
        module = _notifications()
        with pytest.raises(KirakException) as exc_info:
            await module.send_inbox({"title": "t"})
        assert exc_info.value.code == "VALIDATION_ERROR"
        assert exc_info.value.details["fields"][0]["field"] == "user_id"

    def test_router_serves_the_inbox_path_only(self):
        module = _notifications()
        paths = {route.path for route in module.router().routes}
        assert {"/send-im", "/send-webhook", "/send-inbox"} <= paths
        assert "/send-notification" not in paths
        assert not hasattr(module, "send_notification")

    def test_the_catalog_lists_send_inbox(self):
        from kirak.catalog.specs.notifications import OPERATIONS
        inbox = next(op for op in OPERATIONS if op.name == "send_inbox")
        assert {p.name for p in inbox.params if p.required} == {"user_id", "title", "message"}
