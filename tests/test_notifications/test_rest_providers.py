# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""REST providers without an SDK: Mailgun, Postmark, SparkPost, Brevo, SendGrid, Resend (email); Vonage,
Plivo, MessageBird, Africa's Talking, Termii, FastSMS (SMS); Expo (push). Sends go to the http
fixture, credential checks to check_http; nothing leaves the process."""

import base64
import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.notifications.services.africastalking import AfricastalkingProvider
from kirak.notifications.services.brevo import BrevoProvider
from kirak.notifications.services.expo import ExpoProvider
from kirak.notifications.services.fastsms import FastsmsProvider
from kirak.notifications.services.mailgun import MailgunProvider
from kirak.notifications.services.messagebird import MessagebirdProvider
from kirak.notifications.services.plivo import PlivoProvider
from kirak.notifications.services.postmark import PostmarkProvider
from kirak.notifications.services.resend import ResendProvider
from kirak.notifications.services.sendgrid import SendgridProvider
from kirak.notifications.services.sparkpost import SparkpostProvider
from kirak.notifications.services.termii import TermiiProvider
from kirak.notifications.services.vonage import VonageProvider
from kirak.notifications.utils import http as http_utils

SECRET = "0123456789abcdefSECRET"
EMAIL = dict(to_email="to@example.com", from_email="from@example.com", subject="Hi",
             html_body="<p>Hello</p>", text_body="Hello")


class _Requests(list):
    def __init__(self):
        super().__init__()
        self.handler = lambda request: httpx.Response(200, json={})

    def respond(self, fn):
        self.handler = fn


@pytest.fixture
def http(monkeypatch):
    seen = _Requests()
    real_client = http_utils.http.client

    def handler(request):
        seen.append(request)
        return seen.handler(request)

    monkeypatch.setattr(http_utils.http, "client",
                        lambda **kwargs: real_client(**{**kwargs, "transport": httpx.MockTransport(handler)}))
    return seen


def _json(request):
    return json.loads(request.content)


def _form(request):
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def _basic(request):
    return base64.b64decode(request.headers["Authorization"].split()[1]).decode()


def _reply(status, body=None):
    return lambda request: httpx.Response(status, json=body if body is not None else {})


def _sms_module(sender=None):
    return SimpleNamespace(config=SimpleNamespace(sms_from_number=sender))


@pytest.fixture
def attachment(tmp_path):
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.4 data")
    return str(path)


# --------------------------------------------------------------------------- email

class TestMailgun:
    def _provider(self, **config):
        return MailgunProvider({"domain": "mg.example.com", "api_key": SECRET, **config})

    async def test_sends_a_form_with_basic_auth(self, http):
        http.respond(_reply(200, {"id": "<abc@mg.example.com>", "message": "Queued. Thank you."}))
        result = await self._provider().send(**EMAIL)
        request = http[0]
        assert str(request.url) == "https://api.mailgun.net/v3/mg.example.com/messages"
        assert _basic(request) == f"api:{SECRET}"
        assert _form(request) == {"from": "from@example.com", "to": "to@example.com", "subject": "Hi",
                                  "text": "Hello", "html": "<p>Hello</p>"}
        assert result == {"message": "Email sent via Mailgun", "id": "<abc@mg.example.com>"}

    async def test_eu_region_uses_the_eu_host(self, http):
        await self._provider(region="eu").send(**EMAIL)
        assert http[0].url.host == "api.eu.mailgun.net"

    async def test_attachments_are_multipart_files(self, http, attachment):
        await self._provider().send(**EMAIL, attachments=[attachment])
        assert b'name="attachment"; filename="report.pdf"' in http[0].content
        assert b"%PDF-1.4 data" in http[0].content

    async def test_refused_send_is_email_error(self, http):
        http.respond(_reply(400, {"message": "'from' parameter is not a valid address"}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_ERROR", 400)
        assert ei.value.message == "The provider rejected the request"
        assert ei.value.details["kind"] == "rejected"
        assert "not a valid address" in ei.value.details["reason"]
        assert ei.value.details["provider_status"] == 400

    def test_unknown_region_is_refused(self):
        with pytest.raises(ConfigurationError, match="region"):
            self._provider(region="asia")

    def test_domain_is_required(self):
        with pytest.raises(ConfigurationError, match="domain"):
            MailgunProvider({"api_key": SECRET})

    @pytest.mark.parametrize("state,status", [("active", pc.OK), ("unverified", pc.WARNING)])
    async def test_check_reads_the_domain(self, check_http, state, status):
        requests = check_http(_reply(200, {"domain": {"state": state}}))
        assert (await self._provider().check()).status == status
        assert str(requests[0].url) == "https://api.mailgun.net/v3/domains/mg.example.com"

    @pytest.mark.parametrize("http_status,code", [(401, pc.CREDENTIALS_INVALID), (404, pc.RESOURCE_NOT_FOUND)])
    async def test_check_failures(self, check_http, http_status, code):
        check_http(_reply(http_status))
        assert (await self._provider().check()).code == code


class TestPostmark:
    def _provider(self, **config):
        return PostmarkProvider({"server_token": SECRET, **config})

    async def test_sends_json_with_the_server_token(self, http, attachment):
        http.respond(_reply(200, {"ErrorCode": 0, "MessageID": "m-1"}))
        result = await self._provider().send(**EMAIL, attachments=[attachment])
        body = _json(http[0])
        assert str(http[0].url) == "https://api.postmarkapp.com/email"
        assert http[0].headers["X-Postmark-Server-Token"] == SECRET
        assert (body["From"], body["To"], body["MessageStream"]) == ("from@example.com", "to@example.com", "outbound")
        assert body["Attachments"][0]["Name"] == "report.pdf"
        assert base64.b64decode(body["Attachments"][0]["Content"]) == b"%PDF-1.4 data"
        assert result["id"] == "m-1"

    async def test_message_stream_is_configurable(self, http):
        http.respond(_reply(200, {"ErrorCode": 0}))
        await self._provider(message_stream="broadcast").send(**EMAIL)
        assert _json(http[0])["MessageStream"] == "broadcast"

    async def test_error_code_is_the_provider_code(self, http):
        http.respond(_reply(422, {"ErrorCode": 300, "Message": "Invalid email request"}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert ei.value.details["provider_code"] == "300"

    async def test_check(self, check_http):
        requests = check_http(_reply(200, {"Name": "Production"}))
        assert (await self._provider().check()).status == pc.OK
        assert str(requests[0].url) == "https://api.postmarkapp.com/server"

    async def test_check_rejected(self, check_http):
        check_http(_reply(401, {"ErrorCode": 10}))
        assert (await self._provider().check()).code == pc.CREDENTIALS_INVALID


class TestSparkpost:
    def _provider(self, **config):
        return SparkpostProvider({"api_key": SECRET, **config})

    async def test_sends_a_transmission_with_the_bare_key(self, http):
        http.respond(_reply(200, {"results": {"id": "t-1", "total_accepted_recipients": 1}}))
        result = await self._provider().send(**EMAIL)
        body = _json(http[0])
        assert str(http[0].url) == "https://api.sparkpost.com/api/v1/transmissions"
        assert http[0].headers["Authorization"] == SECRET
        assert body["recipients"] == [{"address": {"email": "to@example.com"}}]
        assert body["content"]["from"] == "from@example.com"
        assert result["id"] == "t-1"

    async def test_eu_region(self, http):
        http.respond(_reply(200, {"results": {"id": "t-1"}}))
        await self._provider(region="eu").send(**EMAIL)
        assert http[0].url.host == "api.eu.sparkpost.com"

    async def test_first_error_is_reported(self, http):
        http.respond(_reply(422, {"errors": [{"code": "7001", "message": "Invalid domain"}]}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert ei.value.status_code == 400 and "Invalid domain" in ei.value.details["reason"]
        assert ei.value.details["provider_code"] == "7001"

    @pytest.mark.parametrize("http_status,status", [(200, pc.OK), (403, pc.UNVERIFIED), (401, pc.FAILED)])
    async def test_check(self, check_http, http_status, status):
        check_http(_reply(http_status))
        assert (await self._provider().check()).status == status

    async def test_a_sender_name_is_sent_as_its_own_field(self, http):
        """The sender's display name (email_from_name) reaches the API."""
        http.respond(_reply(200, {"results": {"id": "t-1"}}))
        await self._provider().send(**{**EMAIL, "from_email": "=?utf-8?q?Caf=C3=A9?= <from@example.com>"})
        assert _json(http[0])["content"]["from"] == {"email": "from@example.com", "name": "Caf\u00e9"}


class TestBrevo:
    async def test_a_sender_name_is_sent_as_its_own_field(self, http):
        """The sender's display name (email_from_name) reaches the API."""
        http.respond(_reply(201, {"messageId": "<m@brevo>"}))
        await BrevoProvider({"api_key": SECRET}).send(**{**EMAIL, "from_email": "Kirak <from@example.com>"})
        assert _json(http[0])["sender"] == {"email": "from@example.com", "name": "Kirak"}

    async def test_sends_with_the_api_key_header(self, http, attachment):
        http.respond(_reply(201, {"messageId": "<m@brevo>"}))
        result = await BrevoProvider({"api_key": SECRET}).send(**EMAIL, attachments=[attachment])
        body = _json(http[0])
        assert str(http[0].url) == "https://api.brevo.com/v3/smtp/email"
        assert http[0].headers["api-key"] == SECRET
        assert body["sender"] == {"email": "from@example.com"}
        assert body["to"] == [{"email": "to@example.com"}]
        assert (body["htmlContent"], body["textContent"]) == ("<p>Hello</p>", "Hello")
        assert body["attachment"][0]["name"] == "report.pdf"
        assert result["id"] == "<m@brevo>"

    async def test_refused(self, http):
        http.respond(_reply(400, {"code": "invalid_parameter", "message": "sender is invalid"}))
        with pytest.raises(KirakException) as ei:
            await BrevoProvider({"api_key": SECRET}).send(**EMAIL)
        assert ei.value.details["provider_code"] == "invalid_parameter"

    async def test_check(self, check_http):
        requests = check_http(_reply(200, {"email": "owner@example.com"}))
        assert (await BrevoProvider({"api_key": SECRET}).check()).status == pc.OK
        assert str(requests[0].url) == "https://api.brevo.com/v3/account"


class TestSendgrid:
    def _provider(self):
        return SendgridProvider({"api_key": SECRET})

    async def test_sends_json_with_a_bearer_key(self, http):
        http.respond(lambda request: httpx.Response(202, headers={"X-Message-Id": "sg-1"}))
        result = await self._provider().send(**EMAIL)
        body = _json(http[0])
        assert str(http[0].url) == "https://api.sendgrid.com/v3/mail/send"
        assert http[0].headers["Authorization"] == f"Bearer {SECRET}"
        assert body["personalizations"] == [{"to": [{"email": "to@example.com"}]}]
        assert (body["from"], body["subject"]) == ({"email": "from@example.com"}, "Hi")
        # SendGrid requires text/plain before text/html
        assert body["content"] == [{"type": "text/plain", "value": "Hello"},
                                   {"type": "text/html", "value": "<p>Hello</p>"}]
        assert result == {"message": "Email sent via SendGrid", "id": "sg-1"}

    async def test_a_sender_name_is_sent_as_its_own_field(self, http):
        """The sender's display name (email_from_name) reaches SendGrid, decoded."""
        http.respond(_reply(202))
        await self._provider().send(**{**EMAIL, "from_email": "=?utf-8?q?Caf=C3=A9?= <from@example.com>"})
        assert _json(http[0])["from"] == {"email": "from@example.com", "name": "Café"}

    async def test_refused_send_is_email_error(self, http):
        http.respond(_reply(400, {"errors": [{"message": "Does not contain a valid address.", "field": "from.email"}]}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert (ei.value.code, ei.value.status_code, ei.value.details["kind"]) == ("EMAIL_ERROR", 400, "rejected")
        assert "valid address" in ei.value.details["reason"]

    async def test_a_refused_key_is_unavailable(self, http):
        http.respond(_reply(403, {"errors": [{"message": "access forbidden"}]}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert (ei.value.status_code, ei.value.details["kind"]) == (502, "unavailable")
        assert ei.value.details["provider_status"] == 403

    async def test_network_failure_is_unavailable(self, http):
        def refuse(request):
            raise httpx.ConnectError("unreachable", request=request)

        http.respond(refuse)
        with pytest.raises(KirakException) as ei:
            await self._provider().send(**EMAIL)
        assert (ei.value.code, ei.value.status_code) == ("EMAIL_ERROR", 502)

    def test_api_key_is_required(self):
        with pytest.raises(ConfigurationError, match="api_key"):
            SendgridProvider({"name": "sg"})


class TestResend:
    async def test_sends_with_a_bearer_key(self, http):
        http.respond(_reply(200, {"id": "r-1"}))
        result = await ResendProvider({"api_key": SECRET}).send(**EMAIL)
        body = _json(http[0])
        assert str(http[0].url) == "https://api.resend.com/emails"
        assert http[0].headers["Authorization"] == f"Bearer {SECRET}"
        assert body["to"] == ["to@example.com"]
        assert result["id"] == "r-1"

    async def test_refused(self, http):
        http.respond(_reply(422, {"statusCode": 422, "name": "validation_error", "message": "Invalid from"}))
        with pytest.raises(KirakException) as ei:
            await ResendProvider({"api_key": SECRET}).send(**EMAIL)
        assert ei.value.details["provider_code"] == "validation_error"

    async def test_sending_only_key_is_valid(self, check_http):
        check_http(_reply(401, {"statusCode": 401, "name": "restricted_api_key", "message": "restricted"}))
        assert (await ResendProvider({"api_key": SECRET}).check()).status == pc.OK

    async def test_invalid_key(self, check_http):
        check_http(_reply(400, {"statusCode": 400, "name": "validation_error", "message": "API key is invalid"}))
        assert (await ResendProvider({"api_key": SECRET}).check()).status != pc.OK


# --------------------------------------------------------------------------- sms

class TestVonage:
    def _provider(self, **config):
        return VonageProvider({"api_key": "key", "api_secret": SECRET, "from_number": "Acme", **config})

    async def test_sends_a_form_without_the_plus(self, http):
        http.respond(_reply(200, {"messages": [{"status": "0", "message-id": "v-1"}]}))
        result = await self._provider().send("+447700900000", "hi")
        assert str(http[0].url) == "https://rest.nexmo.com/sms/json"
        assert _form(http[0]) == {"api_key": "key", "api_secret": SECRET, "from": "Acme",
                                  "to": "447700900000", "text": "hi"}
        assert result["id"] == "v-1"

    async def test_non_zero_status_on_a_200_is_an_error(self, http):
        http.respond(_reply(200, {"messages": [{"status": "4", "error-text": "Bad Credentials"}]}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+447700900000", "hi")
        assert ei.value.code == "SMS_ERROR"
        # Status 4 is Vonage refusing Kirak's credentials inside a 200: unavailable, not the caller's fault.
        assert (ei.value.status_code, ei.value.details["kind"]) == (502, "unavailable")
        assert "Bad Credentials" in ei.value.details["reason"]
        assert ei.value.details["provider_code"] == "4"

    async def test_sender_falls_back_to_the_module_wide_number(self, http):
        http.respond(_reply(200, {"messages": [{"status": "0"}]}))
        provider = VonageProvider({"api_key": "key", "api_secret": SECRET}, _sms_module("+15550001111"))
        await provider.send("+447700900000", "hi")
        assert _form(http[0])["from"] == "+15550001111"

    async def test_no_sender_anywhere_is_an_error(self):
        provider = VonageProvider({"api_key": "key", "api_secret": SECRET}, _sms_module())
        with pytest.raises(KirakException, match="no sender"):
            await provider.send("+447700900000", "hi")

    async def test_check_and_the_secret_never_shows(self, check_http):
        requests = check_http(_reply(401))
        result = await self._provider().check()
        assert result.code == pc.CREDENTIALS_INVALID
        assert requests[0].url.path == "/account/get-balance"
        assert SECRET not in f"{result.message} {result.detail}"


class TestPlivo:
    def _provider(self):
        return PlivoProvider({"auth_id": "MAXXXX", "auth_token": SECRET, "from_number": "+15550001111"})

    async def test_sends_json_with_basic_auth(self, http):
        http.respond(_reply(202, {"message": "message(s) queued", "message_uuid": ["p-1"]}))
        result = await self._provider().send("+447700900000", "hi")
        assert str(http[0].url) == "https://api.plivo.com/v1/Account/MAXXXX/Message/"
        assert _basic(http[0]) == f"MAXXXX:{SECRET}"
        assert _json(http[0]) == {"src": "+15550001111", "dst": "+447700900000", "text": "hi"}
        assert result["id"] == "p-1"

    async def test_refused(self, http):
        http.respond(_reply(400, {"error": "invalid 'dst' parameter"}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+447700900000", "hi")
        assert ei.value.status_code == 400 and "invalid 'dst'" in ei.value.details["reason"]

    async def test_check(self, check_http):
        requests = check_http(_reply(200, {"account_type": "standard"}))
        assert (await self._provider().check()).status == pc.OK
        assert str(requests[0].url) == "https://api.plivo.com/v1/Account/MAXXXX/"


class TestMessagebird:
    def _provider(self):
        return MessagebirdProvider({"access_key": SECRET, "from_number": "Acme"})

    async def test_sends_with_the_access_key(self, http):
        http.respond(_reply(201, {"id": "mb-1"}))
        result = await self._provider().send("+447700900000", "hi")
        assert str(http[0].url) == "https://rest.messagebird.com/messages"
        assert http[0].headers["Authorization"] == f"AccessKey {SECRET}"
        assert _json(http[0]) == {"originator": "Acme", "recipients": ["447700900000"], "body": "hi"}
        assert result["id"] == "mb-1"

    async def test_first_error_is_reported(self, http):
        http.respond(_reply(401, {"errors": [{"code": 2, "description": "Request not allowed"}]}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+447700900000", "hi")
        assert (ei.value.status_code, ei.value.details["kind"]) == (502, "unavailable")
        assert "Request not allowed" in ei.value.details["reason"]
        assert ei.value.details["provider_code"] == "2"

    async def test_check(self, check_http):
        requests = check_http(_reply(200, {"amount": 10}))
        assert (await self._provider().check()).status == pc.OK
        assert requests[0].url.path == "/balance"


class TestAfricastalking:
    def _provider(self, username="acme", **config):
        return AfricastalkingProvider({"username": username, "api_key": SECRET, **config}, _sms_module())

    @staticmethod
    def _sent(status_code=101, status="Success"):
        return _reply(201, {"SMSMessageData": {"Message": "Sent to 1/1", "Recipients": [
            {"statusCode": status_code, "status": status, "messageId": "ATXid_1", "number": "+254711000000"}]}})

    async def test_sends_a_form_with_the_api_key_header(self, http):
        http.respond(self._sent())
        result = await self._provider(from_number="ACME").send("+254711000000", "hi")
        assert str(http[0].url) == "https://api.africastalking.com/version1/messaging"
        assert http[0].headers["apiKey"] == SECRET
        assert _form(http[0]) == {"username": "acme", "to": "+254711000000", "message": "hi", "from": "ACME"}
        assert result["id"] == "ATXid_1"

    async def test_sender_is_optional(self, http):
        http.respond(self._sent())
        await self._provider().send("+254711000000", "hi")
        assert "from" not in _form(http[0])

    async def test_sandbox_username_uses_the_sandbox_api(self, http):
        http.respond(self._sent())
        await self._provider(username="sandbox").send("+254711000000", "hi")
        assert http[0].url.host == "api.sandbox.africastalking.com"

    async def test_failed_recipient_is_an_error(self, http):
        http.respond(self._sent(status_code=405, status="UnknownError"))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+254711000000", "hi")
        assert "UnknownError" in ei.value.details["reason"]
        assert ei.value.details["provider_code"] == "405"

    async def test_check_reads_the_balance(self, check_http):
        requests = check_http(_reply(200, {"UserData": {"balance": "KES 100.00"}}))
        result = await self._provider().check()
        assert (result.status, result.detail["balance"]) == (pc.OK, "KES 100.00")
        assert str(requests[0].url) == "https://api.africastalking.com/version1/user?username=acme"

    async def test_sandbox_is_test_mode(self, check_http):
        check_http(_reply(200, {"UserData": {"balance": "KES 0"}}))
        result = await self._provider(username="sandbox").check()
        assert (result.status, result.code) == (pc.WARNING, pc.TEST_MODE_KEY)


class TestTermii:
    def _provider(self, **config):
        return TermiiProvider({"api_key": SECRET, "from_number": "Acme", **config})

    async def test_sends_json_to_the_account_base_url(self, http):
        http.respond(_reply(200, {"code": "ok", "message_id": "t-1", "message": "Successfully Sent"}))
        result = await self._provider(base_url="https://v3.api.termii.com/", channel="dnd").send("+2349012345678", "hi")
        assert str(http[0].url) == "https://v3.api.termii.com/api/sms/send"
        assert _json(http[0]) == {"api_key": SECRET, "to": "2349012345678", "from": "Acme", "sms": "hi",
                                  "type": "plain", "channel": "dnd"}
        assert result["id"] == "t-1"

    async def test_defaults(self, http):
        http.respond(_reply(200, {"code": "ok"}))
        await self._provider().send("+2349012345678", "hi")
        assert str(http[0].url) == "https://api.ng.termii.com/api/sms/send"
        assert _json(http[0])["channel"] == "generic"

    async def test_refused(self, http):
        http.respond(_reply(400, {"message": "ApplicationSenderId not found"}))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+2349012345678", "hi")
        assert ei.value.status_code == 400 and "ApplicationSenderId" in ei.value.details["reason"]

    def test_unknown_channel_is_refused(self):
        with pytest.raises(ConfigurationError, match="channel"):
            self._provider(channel="whatsapp")

    async def test_check(self, check_http):
        requests = check_http(_reply(200, {"balance": 12.5, "currency": "NGN"}))
        result = await self._provider().check()
        assert (result.status, result.detail["currency"]) == (pc.OK, "NGN")
        assert requests[0].url.path == "/api/get-balance"
        assert SECRET not in f"{result.message} {result.detail}"


class TestFastsms:
    def _provider(self):
        return FastsmsProvider({"token": SECRET, "from_number": "Acme"})

    async def test_sends_a_form_and_returns_the_message_id(self, http):
        http.respond(lambda request: httpx.Response(200, text="123456"))
        result = await self._provider().send("+447700900000", "hi")
        assert str(http[0].url) == "https://my.fastsms.co.uk/api"
        assert _form(http[0]) == {"Token": SECRET, "Action": "Send", "DestinationAddress": "447700900000",
                                  "SourceAddress": "Acme", "Body": "hi"}
        assert result["id"] == "123456"

    async def test_negative_answer_is_an_error(self, http):
        http.respond(lambda request: httpx.Response(200, text="-100"))
        with pytest.raises(KirakException) as ei:
            await self._provider().send("+447700900000", "hi")
        assert (ei.value.status_code, ei.value.details["kind"]) == (502, "unavailable")
        assert "Not enough credits" in ei.value.details["reason"]
        assert ei.value.details["provider_code"] == "-100"

    @pytest.mark.parametrize("answer,status,code", [("250.5", pc.OK, None),
                                                    ("-501", pc.FAILED, pc.CREDENTIALS_INVALID)])
    async def test_check_credits(self, check_http, answer, status, code):
        requests = check_http(lambda request: httpx.Response(200, text=answer))
        result = await self._provider().check()
        assert (result.status, result.code) == (status, code)
        assert _form(requests[0])["Action"] == "CheckCredits"


# --------------------------------------------------------------------------- push

class TestExpo:
    @staticmethod
    def _tickets(request):
        messages = _json(request)
        return httpx.Response(200, json={"data": [
            {"status": "ok", "id": f"id-{m['to']}"} if "bad" not in m["to"]
            else {"status": "error", "message": "not registered", "details": {"error": "DeviceNotRegistered"}}
            for m in messages]})

    async def test_sends_messages_and_reports_partial_success(self, http):
        http.respond(self._tickets)
        result = await ExpoProvider({}).send(["tok-a", "bad-b"], "Title", "Body", {"k": "v"})
        assert str(http[0].url) == "https://exp.host/--/api/v2/push/send"
        assert "Authorization" not in http[0].headers
        assert _json(http[0])[0] == {"to": "tok-a", "title": "Title", "body": "Body", "data": {"k": "v"}}
        assert (result["success_count"], result["failure_count"]) == (1, 1)
        assert result["ids"] == ["id-tok-a"]
        assert result["failures"] == [
            {"token": "bad-b", "error": "INVALID_TOKEN", "gateway_error": "DeviceNotRegistered", "invalid_token": True}]

    async def test_access_token_is_sent_when_set(self, http):
        http.respond(self._tickets)
        await ExpoProvider({"access_token": SECRET}).send(["tok-a"], "t", "b")
        assert http[0].headers["Authorization"] == f"Bearer {SECRET}"

    async def test_more_than_100_tokens_are_batched(self, http):
        http.respond(self._tickets)
        result = await ExpoProvider({}).send([f"tok-{i}" for i in range(150)], "t", "b")
        assert [len(_json(r)) for r in http] == [100, 50]
        assert result["success_count"] == 150

    async def test_nothing_delivered_raises_push_error(self, http):
        http.respond(self._tickets)
        with pytest.raises(KirakException) as ei:
            await ExpoProvider({}).send(["bad-a"], "t", "b")
        assert (ei.value.code, ei.value.details["provider_code"]) == ("PUSH_ERROR", "DeviceNotRegistered")

    async def test_request_error_raises_push_error(self, http):
        http.respond(_reply(400, {"errors": [{"code": "PUSH_TOO_MANY_EXPERIENCE_IDS", "message": "mixed"}]}))
        with pytest.raises(KirakException) as ei:
            await ExpoProvider({}).send(["tok-a"], "t", "b")
        assert ei.value.details["provider_code"] == "PUSH_TOO_MANY_EXPERIENCE_IDS"

    async def test_check_is_unverified(self):
        assert (await ExpoProvider({}).check()).status == pc.UNVERIFIED


# --------------------------------------------------------------------------- registry

@pytest.mark.parametrize("channel,type_name", [
    ("email", "mailgun"), ("email", "postmark"), ("email", "sparkpost"), ("email", "brevo"), ("email", "resend"),
    ("sms", "vonage"), ("sms", "plivo"), ("sms", "messagebird"), ("sms", "africastalking"), ("sms", "termii"),
    ("sms", "fastsms"), ("push", "expo"),
])
def test_every_new_type_is_a_builtin_of_its_channel(channel, type_name):
    from kirak.notifications.providers.registry import create_notification_registries
    assert create_notification_registries()[channel].resolve(type_name).TYPE_NAME == type_name
