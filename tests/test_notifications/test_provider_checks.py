# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential checks of the notification providers. HTTP goes to the check_http fixture,
AWS calls to tests.aws_fake.mock_client, SMTP and APNs to fakes; nothing is sent."""
import json
import smtplib
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

pytest.importorskip("aioapns", reason="aioapns not installed")
pytest.importorskip("twilio", reason="twilio not installed")

import httpx
import jwt

from kirak.core import provider_check as pc
from kirak.core.exceptions import ConfigurationError
from kirak.notifications.services import firebase as firebase_module
from kirak.notifications.services import smtp as smtp_module
from kirak.notifications.services.apn import CHECK_DEVICE_TOKEN, ApnProvider
from kirak.notifications.services.aws_ses import AwsSesProvider
from kirak.notifications.services.aws_sns import AwsSnsProvider
from kirak.notifications.services.discord import DiscordProvider
from kirak.notifications.services.firebase import FirebaseProvider
from kirak.notifications.services.huawei import HuaweiProvider
from kirak.notifications.services.sendgrid import SendgridProvider
from kirak.notifications.services.slack import SlackProvider
from kirak.notifications.services.smtp import SmtpProvider
from kirak.notifications.services.telegram import TelegramProvider
from kirak.notifications.services.twilio import TwilioProvider
from kirak.notifications.services.webhook import GenericWebhookProvider
from tests.aws_fake import mock_client

SECRET = "0123456789abcdefSECRET"
NS = 'xmlns="http://ses.amazonaws.com/doc/2010-12-01/"'
AWS = {"access_key": "AKIDEXAMPLE", "secret_key": SECRET, "aws_region": "us-east-1"}


def _json(status, body=None, **kwargs):
    return httpx.Response(status, json=body if body is not None else {}, **kwargs)


def _aws_error(code):
    return (403, {}, f"<ErrorResponse><Error><Type>Sender</Type><Code>{code}</Code><Message>no</Message></Error>"
                     "</ErrorResponse>")


@pytest.mark.usefixtures("aws_env")
class TestAws:
    @pytest.mark.parametrize("daily,status", [(200.0, pc.WARNING), (50000.0, pc.OK)])
    async def test_ses_quota_and_sandbox(self, daily, status):
        provider = AwsSesProvider(AWS)
        mock_client(provider.client, [(200, {}, f"<GetSendQuotaResponse {NS}><GetSendQuotaResult><Max24HourSend>"
                                                f"{daily}</Max24HourSend><MaxSendRate>1.0</MaxSendRate><SentLast24Hours>"
                                                "0.0</SentLast24Hours></GetSendQuotaResult></GetSendQuotaResponse>")])
        result = await provider.check()
        assert result.status == status

    @pytest.mark.parametrize("sandbox,status", [(True, pc.WARNING), (False, pc.OK)])
    async def test_sns_sandbox(self, sandbox, status):
        provider = AwsSnsProvider(AWS)
        mock_client(provider.client, [(200, {}, "<GetSMSSandboxAccountStatusResponse><GetSMSSandboxAccountStatusResult>"
                                                f"<IsInSandbox>{str(sandbox).lower()}</IsInSandbox>"
                                                "</GetSMSSandboxAccountStatusResult></GetSMSSandboxAccountStatusResponse>")])
        assert (await provider.check()).status == status

    async def test_aws_error(self):
        provider = AwsSesProvider(AWS)
        mock_client(provider.client, [_aws_error("InvalidClientTokenId")])
        assert (await provider.check()).code == pc.CREDENTIALS_INVALID

    @pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException"])
    async def test_ses_send_only_user_is_unverified_not_failed(self, code):
        """A least-privilege IAM user may send but not read the quota; the check said
        failed, so a deploy gating on it refused a working config."""
        provider = AwsSesProvider(AWS)
        mock_client(provider.client, [_aws_error(code)])
        result = await provider.check()
        assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE)
        assert "ses:GetSendQuota" in result.message

    @pytest.mark.parametrize("cls", [AwsSesProvider, AwsSnsProvider])
    def test_half_a_key_pair_is_refused_when_built(self, cls):
        with pytest.raises(ConfigurationError, match="missing: secret_key"):
            cls({"access_key": "AKIDEXAMPLE", "aws_region": "us-east-1"})

    @pytest.mark.parametrize("cls", [AwsSesProvider, AwsSnsProvider])
    def test_a_missing_region_is_named_when_built(self, cls):
        """boto3 raised NoRegionError and the app did not start, naming no setting."""
        with pytest.raises(ConfigurationError, match="missing: aws_region"):
            cls({"access_key": "AKIDEXAMPLE", "secret_key": SECRET})


class TestSendgrid:
    async def test_needs_mail_send(self, check_http):
        requests = check_http(lambda request: _json(200, {"scopes": ["mail.send", "user.profile.read"]}))
        assert (await SendgridProvider({"api_key": SECRET}).check()).status == pc.OK
        assert str(requests[0].url) == "https://api.sendgrid.com/v3/scopes"
        assert requests[0].headers["Authorization"] == f"Bearer {SECRET}"

    async def test_without_mail_send(self, check_http):
        check_http(lambda request: _json(200, {"scopes": ["user.profile.read"]}))
        assert (await SendgridProvider({"api_key": SECRET}).check()).code == pc.PERMISSION_DENIED

    async def test_rejected(self, check_http):
        check_http(lambda request: _json(401, {"errors": [{"message": "authorization required"}]}))
        assert (await SendgridProvider({"api_key": SECRET}).check()).code == pc.CREDENTIALS_INVALID


class _FakeSmtp:
    error = None
    seen = []

    def __init__(self, host, port, timeout=None):
        _FakeSmtp.seen.append(("connect", host, port, timeout))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        _FakeSmtp.seen.append(("quit",))

    def starttls(self):
        _FakeSmtp.seen.append(("starttls",))

    def login(self, username, password):
        _FakeSmtp.seen.append(("login", username))
        if _FakeSmtp.error:
            raise _FakeSmtp.error

    def send_message(self, *args):  # pragma: no cover - a check must never get here
        raise AssertionError("check() sent a message")


class TestSmtp:
    @pytest.fixture(autouse=True)
    def fake_smtp(self, monkeypatch):
        _FakeSmtp.error, _FakeSmtp.seen = None, []
        monkeypatch.setattr(smtp_module.smtplib, "SMTP", _FakeSmtp)

    def _provider(self, **config):
        return SmtpProvider({"smtp_host": "mail.example.com", "username": "app", "password": SECRET, **config})

    async def test_logs_in_and_quits(self):
        result = await self._provider().check(timeout=4)
        assert result.status == pc.OK
        assert _FakeSmtp.seen == [("connect", "mail.example.com", 587, 4), ("starttls",), ("login", "app"), ("quit",)]

    async def test_rejected_login(self):
        _FakeSmtp.error = smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")
        assert (await self._provider().check()).code == pc.CREDENTIALS_INVALID

    async def test_without_login(self):
        result = await self._provider(username=None, password=None, smtp_use_tls=False).check()
        assert result.status == pc.OK
        assert _FakeSmtp.seen == [("connect", "mail.example.com", 587, pc.DEFAULT_CHECK_TIMEOUT), ("quit",)]

    async def test_a_send_returns_the_message_id_it_set(self, monkeypatch):
        """SMTP returned "id": None; the Message-ID header is the id."""
        sent = []

        class _Server(_FakeSmtp):
            def send_message(self, message):
                sent.append(message)

        monkeypatch.setattr(smtp_module.smtplib, "SMTP", _Server)
        result = await self._provider().send("to@example.com", "Kirak <from@example.com>", "Hi", "<p>h</p>", "h")
        assert result["id"] and result["id"] == sent[0]["Message-ID"]
        assert result["id"].endswith("@example.com>")


class TestMissingKeyFiles:
    """A key file that is not there raised a raw FileNotFoundError ([Errno 2]) from
    check() and send_push; a ConfigurationError naming the setting is reported as failed."""

    def test_apn(self, tmp_path):
        with pytest.raises(ConfigurationError, match="apn_key_path"):
            ApnProvider({"apn_key_path": str(tmp_path / "missing.p8"), "apn_key_id": "K1", "apn_team_id": "T1",
                         "apn_bundle_id": "com.example.app"})


class TestTwilio:
    @pytest.mark.parametrize("account,status,code", [
        ({"status": "active", "type": "Full"}, pc.OK, None),
        ({"status": "active", "type": "Trial"}, pc.WARNING, pc.TEST_MODE_KEY),
        ({"status": "suspended", "type": "Full"}, pc.FAILED, pc.PERMISSION_DENIED),
    ])
    async def test_account(self, check_http, account, status, code):
        requests = check_http(lambda request: _json(200, account))
        result = await TwilioProvider({"account_sid": "AC123", "auth_token": SECRET}).check()
        assert (result.status, result.code) == (status, code)
        assert str(requests[0].url) == "https://api.twilio.com/2010-04-01/Accounts/AC123.json"


def _fcm_error(status, fcm_status, error_code=None):
    error = {"code": status, "message": "refused", "status": fcm_status}
    if error_code:
        error["details"] = [{"@type": firebase_module.FCM_ERROR_TYPE, "errorCode": error_code}]
    return _json(status, {"error": error})


class TestFirebase:
    def _route(self, send_reply):
        def route(request):
            if request.url.host == "oauth2.googleapis.com":
                return _json(200, {"access_token": "tok", "expires_in": 3600})
            return send_reply
        return route

    @pytest.mark.parametrize("reply,status,code", [
        (_fcm_error(400, "INVALID_ARGUMENT", "INVALID_ARGUMENT"), pc.OK, None),
        (_fcm_error(404, "NOT_FOUND", "UNREGISTERED"), pc.OK, None),
        (_fcm_error(403, "PERMISSION_DENIED"), pc.FAILED, pc.PERMISSION_DENIED),
        (_fcm_error(404, "NOT_FOUND"), pc.FAILED, pc.RESOURCE_NOT_FOUND),
        (_fcm_error(503, "UNAVAILABLE"), pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
    ])
    async def test_dry_run(self, check_http, firebase_credentials, firebase_key, reply, status, code):
        requests = check_http(self._route(reply))
        result = await FirebaseProvider({"credentials_json": firebase_credentials}).check()
        assert (result.status, result.code) == (status, code)

        oauth, dry_run = requests
        form = parse_qs(oauth.content.decode())
        assert form["grant_type"] == [firebase_module.JWT_BEARER_GRANT]
        claims = jwt.decode(form["assertion"][0], firebase_key.public_key(), algorithms=["RS256"],
                            audience=firebase_module.TOKEN_URL)
        assert (claims["iss"], claims["scope"]) == ("fcm@proj-1.iam.gserviceaccount.com", firebase_module.SCOPE)
        assert jwt.get_unverified_header(form["assertion"][0])["kid"] == "key-1"

        assert str(dry_run.url) == "https://fcm.googleapis.com/v1/projects/proj-1/messages:send"
        assert dry_run.headers["Authorization"] == "Bearer tok"
        assert json.loads(dry_run.content) == {"validate_only": True,
                                               "message": {"token": firebase_module.CHECK_DEVICE_TOKEN}}

    async def test_rejected_key(self, check_http, firebase_credentials):
        requests = check_http(lambda request: _json(400, {"error": "invalid_grant",
                                                          "error_description": "Invalid JWT Signature."}))
        result = await FirebaseProvider({"credentials_json": firebase_credentials}).check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "invalid_grant")
        assert len(requests) == 1


class TestFirebaseCredentials:
    """credentials_json is checked when the instance is created; its text (a private key) never
    appears in the error."""

    def _account(self, firebase_credentials, **changes):
        account = {**json.loads(firebase_credentials), **changes}
        return json.dumps({key: value for key, value in account.items() if value is not None})

    @pytest.mark.parametrize("changes,problem", [
        ({"private_key": None}, "missing private_key"),
        ({"client_email": None}, "missing client_email"),
        ({"project_id": None}, "no project_id"),
        ({"private_key": "-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----\n"}, "not a PEM"),
    ])
    def test_refused(self, firebase_credentials, changes, problem):
        secret = self._account(firebase_credentials, **changes)
        with pytest.raises(ConfigurationError, match=problem) as exc_info:
            FirebaseProvider({"credentials_json": secret})
        assert "PRIVATE KEY" not in str(exc_info.value)

    @pytest.mark.parametrize("secret", ["./firebase-key.json", "[]"])
    def test_not_a_key_file_contents(self, secret):
        with pytest.raises(ConfigurationError, match="credentials_json is not JSON"):
            FirebaseProvider({"credentials_json": secret})

    def test_missing(self):
        with pytest.raises(ConfigurationError, match="missing: credentials_json"):
            FirebaseProvider({})

    def test_project_id_setting_overrides_the_key_file(self, firebase_credentials):
        secret = self._account(firebase_credentials, project_id=None)
        provider = FirebaseProvider({"credentials_json": secret, "firebase_project_id": "proj-2"})
        assert provider._project_id == "proj-2"


class TestApn:
    @pytest.fixture
    def key_path(self, tmp_path):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        path = tmp_path / "AuthKey.p8"
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        return str(path)

    @pytest.mark.parametrize("reason,status,code", [
        ("BadDeviceToken", pc.OK, None),
        ("InvalidProviderToken", pc.FAILED, pc.CREDENTIALS_INVALID),
        ("TopicDisallowed", pc.FAILED, pc.PERMISSION_DENIED),
        ("TooManyRequests", pc.UNVERIFIED, pc.CHECK_INCONCLUSIVE),
    ])
    async def test_push_to_an_invalid_token(self, key_path, reason, status, code):
        provider = ApnProvider({"apn_key_path": key_path, "apn_key_id": "K1", "apn_team_id": "T1",
                                "apn_bundle_id": "com.example.app"})
        sent = []

        async def send_notification(request):
            sent.append(request.device_token)
            return SimpleNamespace(is_successful=False, description=reason, status="400")
        provider.client.send_notification = send_notification
        result = await provider.check()
        assert (result.status, result.code) == (status, code)
        assert sent == [CHECK_DEVICE_TOKEN]

    async def test_sandbox_is_test_mode(self, key_path):
        provider = ApnProvider({"apn_key_path": key_path, "apn_key_id": "K1", "apn_team_id": "T1",
                                "apn_bundle_id": "com.example.app", "apn_use_sandbox": True})
        assert (await provider.check(live=False)).code == pc.TEST_MODE_KEY


class TestHuawei:
    async def test_token(self, check_http):
        requests = check_http(lambda request: _json(200, {"access_token": "t", "expires_in": 3600}))
        assert (await HuaweiProvider({"app_id": "123", "client_secret": SECRET}).check()).status == pc.OK
        assert requests[0].method == "POST"
        assert b"grant_type=client_credentials" in requests[0].content

    async def test_rejected(self, check_http):
        check_http(lambda request: _json(400, {"error": 1101, "sub_error": 20152,
                                               "error_description": "invalid client secret"}))
        result = await HuaweiProvider({"app_id": "123", "client_secret": SECRET}).check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "1101")


class TestChat:
    @pytest.mark.parametrize("scopes,code", [("chat:write,users:read", None), ("users:read", pc.PERMISSION_DENIED)])
    async def test_slack_scopes(self, check_http, scopes, code):
        requests = check_http(lambda request: _json(200, {"ok": True, "team": "Acme"},
                                                    headers={"x-oauth-scopes": scopes}))
        result = await SlackProvider({"bot_token": SECRET}).check()
        assert result.code == code
        assert (requests[0].method, str(requests[0].url)) == ("POST", "https://slack.com/api/auth.test")

    async def test_slack_rejected_is_a_200(self, check_http):
        check_http(lambda request: _json(200, {"ok": False, "error": "invalid_auth"}))
        result = await SlackProvider({"bot_token": SECRET}).check()
        assert (result.code, result.detail["provider_code"]) == (pc.CREDENTIALS_INVALID, "invalid_auth")

    async def test_discord(self, check_http):
        requests = check_http(lambda request: _json(200, {"username": "kirak-bot"}))
        result = await DiscordProvider({"bot_token": SECRET}).check()
        assert (result.status, result.detail["bot"]) == (pc.OK, "kirak-bot")
        assert requests[0].headers["Authorization"] == f"Bot {SECRET}"

    @pytest.mark.parametrize("status", [401, 404])
    async def test_telegram_rejected_and_the_token_never_shows(self, check_http, status):
        requests = check_http(lambda request: _json(status, {"ok": False, "description": "Unauthorized"}))
        result = await TelegramProvider({"bot_token": SECRET}).check()
        assert result.code == pc.CREDENTIALS_INVALID
        assert str(requests[0].url) == f"https://api.telegram.org/bot{SECRET}/getMe"
        assert SECRET not in repr(result)

    async def test_telegram_unreachable_masks_the_token_in_the_url(self, check_http):
        def fail(request):
            raise httpx.ConnectError(f"cannot reach {request.url}")
        check_http(fail)
        result = await TelegramProvider({"bot_token": SECRET}).check()
        assert result.code == pc.PROVIDER_UNREACHABLE
        assert SECRET not in result.message


class TestWebhook:
    async def test_no_live_check(self, check_http):
        requests = check_http(lambda request: _json(200))
        result = await GenericWebhookProvider({"url": "https://hooks.example.com/in"}).check()
        assert (result.code, requests) == (pc.CHECK_NOT_SUPPORTED, [])

    @pytest.mark.parametrize("config,code", [
        ({"url": "ftp://hooks.example.com"}, pc.CREDENTIALS_MALFORMED),
        ({}, pc.CREDENTIALS_MISSING),
    ])
    async def test_offline(self, config, code):
        result = await GenericWebhookProvider(config).check()
        assert (result.code, result.layer) == (code, pc.OFFLINE)

    async def test_no_url_is_fine_when_every_call_names_one(self):
        result = await GenericWebhookProvider({"allow_url_override": True}).check(live=False)
        assert result.status == pc.OK
