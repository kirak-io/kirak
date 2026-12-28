# SPDX-License-Identifier: Apache-2.0
"""Per-channel provider instances in the Notifications module: selection, contract, secrets."""

import json
import smtplib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import xml.etree.ElementTree as ET

import httpx

from kirak.core.aws import ClientError

from kirak.core.context import as_system
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import NotificationsManifest
from kirak.notifications.notifications import Notifications
from kirak.notifications.operations.send_email import _send_email
from kirak.notifications.operations.send_push import _send_push
from kirak.notifications.operations.send_sms import _send_sms
from kirak.notifications.providers.base import (
    EmailProvider, IMProvider, PushProvider, SMSProvider, WebhookProvider,
)

# Its providers are mocks or stand-ins with placeholder answers: these tests are about the operation's checks
pytestmark = pytest.mark.stub_answers


class _FakeEmail(EmailProvider):
    TYPE_NAME = "fake_email"
    SECRET_FIELDS = ("token",)

    async def send(self, to_email, from_email, subject, html_body, text_body, attachments=None, **kwargs):
        return {"success": True, "id": f"sent-by-{self.instance_name}"}


class _FailingEmail(_FakeEmail):
    TYPE_NAME = "failing_email"

    async def send(self, *args, **kwargs):
        raise KirakException("smtp down", code="EMAIL_ERROR", status_code=500)


class _FakeSms(SMSProvider):
    TYPE_NAME = "fake_sms"

    async def send(self, phone_number, message, **kwargs):
        return {"success": True, "id": f"sms-by-{self.instance_name}"}


class _FakePush(PushProvider):
    TYPE_NAME = "fake_push"

    async def send(self, tokens, title, body, data=None, **kwargs):
        return {"success": True, "id": f"push-by-{self.instance_name}"}


def _notifications(email=None, sms=None, push=None, **fields):
    manifest = NotificationsManifest(
        email=email or {}, sms=sms or {}, push=push or {},
        email_from_address="from@example.com", **fields,
    )
    instance = SimpleNamespace(manifest=SimpleNamespace(notifications=manifest))
    module = Notifications(kirak_instance=instance)
    module.register_provider("email", "fake_email", _FakeEmail)
    module.register_provider("email", "failing_email", _FailingEmail)
    module.register_provider("sms", "fake_sms", _FakeSms)
    module.register_provider("push", "fake_push", _FakePush)
    return module


TWO_EMAIL = {
    "default_provider": "primary",
    "providers": {"primary": {"type": "fake_email"}, "backup": {"type": "fake_email"}},
}
EMAIL_PARAMS = {"to": "u@example.com", "subject": "Hi", "text_body": "hello", "html_body": "<p>hello</p>"}


FAILING_EMAIL = {"default_provider": "bad", "providers": {"bad": {"type": "failing_email"}}}


class TestSendErrorHooks:
    """after_send_* runs only on success, so no hook saw a failed send; a delivery log
    or alert had to wrap every call. on_send_<channel>_error now runs before the error is raised."""

    def _module(self, email, **hooks):
        module = _notifications(email=email)
        module.hooks.setdefault("notifications", {}).update({name: [fn] for name, fn in hooks.items()})
        return module

    async def test_a_failed_send_runs_the_error_hook_then_raises(self):
        seen = []

        async def on_error(payload):
            seen.append(payload)

        after = AsyncMock()
        module = self._module(FAILING_EMAIL, on_send_email_error=on_error, after_send_email=after)
        with as_system():
            with pytest.raises(KirakException) as exc_info:
                await module.send_email(dict(EMAIL_PARAMS))
        assert exc_info.value.code == "EMAIL_ERROR"
        assert seen == [{
            "params": EMAIL_PARAMS, "provider": "bad",
            "error": {"code": "EMAIL_ERROR", "message": "smtp down", "status_code": 500, "details": {}},
        }]
        after.assert_not_called()

    async def test_a_successful_send_does_not_run_it(self):
        on_error = AsyncMock()
        module = self._module(TWO_EMAIL, on_send_email_error=on_error)
        with as_system():
            await module.send_email(dict(EMAIL_PARAMS))
        on_error.assert_not_called()

    async def test_an_error_hook_that_raises_does_not_hide_the_send_error(self):
        def on_error(payload):
            raise RuntimeError("delivery log down")

        module = self._module(FAILING_EMAIL, on_send_email_error=on_error)
        with as_system():
            with pytest.raises(KirakException) as exc_info:
                await module.send_email(dict(EMAIL_PARAMS))
        assert exc_info.value.code == "EMAIL_ERROR"


class TestMissingSender:
    async def test_error_names_the_kirak_json_setting_not_an_env_var(self):
        module = _notifications(email=TWO_EMAIL)
        module._manifest_section().email_from_address = None
        module._config = None
        with pytest.raises(KirakException) as exc_info:
            await _send_email(module, "notifications", dict(EMAIL_PARAMS))
        assert exc_info.value.code == "MISSING_FROM_EMAIL"
        assert "notifications.email_from_address" in exc_info.value.message
        assert "kirak.json" in exc_info.value.message
        assert "KIRAK_NOTIFICATION" not in exc_info.value.message


class TestMissingAttachmentPath:
    async def test_error_names_the_kirak_json_setting_not_an_env_var(self, tmp_path):
        template = tmp_path / "welcome.py"
        template.write_text("def get_template(params):\n    return {'subject': 's', 'text_body': 't', 'html_body': 'h'}\n")
        params = {"to": "u@example.com", "template_name": "welcome", "attachments": True, "attachment_names": ["a.pdf"]}
        with patch("kirak.core.asset_resolver.resolve_asset", return_value=str(template)):
            with pytest.raises(KirakException) as exc_info:
                await _send_email(_notifications(email=TWO_EMAIL), "notifications", params)
        assert exc_info.value.code == "ATTACHMENT_BASE_PATH_NOT_CONFIGURED"
        assert "notifications.attachment_base_path" in exc_info.value.message
        assert "KIRAK_NOTIFICATION" not in exc_info.value.message


class TestSelection:
    async def test_default_email_provider_used_when_none_given(self):
        result = await _send_email(_notifications(email=TWO_EMAIL), "notifications", dict(EMAIL_PARAMS))
        assert result["data"]["id"] == "sent-by-primary"

    async def test_provider_param_selects_another_instance(self):
        params = {**EMAIL_PARAMS, "provider": "backup"}
        result = await _send_email(_notifications(email=TWO_EMAIL), "notifications", params)
        assert result["data"]["id"] == "sent-by-backup"

    async def test_unlisted_provider_is_a_400(self):
        params = {**EMAIL_PARAMS, "provider": "sendgrid"}
        with pytest.raises(KirakException) as exc_info:
            await _send_email(_notifications(email=TWO_EMAIL), "notifications", params)
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        assert exc_info.value.status_code == 400

    async def test_channels_have_independent_defaults(self):
        module = _notifications(
            email=TWO_EMAIL,
            sms={"default_provider": "text", "providers": {"text": {"type": "fake_sms"}}},
        )
        email = await _send_email(module, "notifications", dict(EMAIL_PARAMS))
        sms = await _send_sms(module, "notifications", {"to": "+15550100", "message": "hi"})
        assert email["data"]["id"] == "sent-by-primary"
        assert sms["data"]["id"] == "sms-by-text"

    async def test_a_providers_name_from_another_channel_is_not_valid(self):
        module = _notifications(
            email=TWO_EMAIL,
            sms={"default_provider": "text", "providers": {"text": {"type": "fake_sms"}}},
        )
        with pytest.raises(KirakException) as exc_info:
            await _send_sms(module, "notifications", {"to": "+15550100", "message": "hi", "provider": "primary"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    async def test_unconfigured_channel_is_unavailable(self):
        module = _notifications(email=TWO_EMAIL)
        with pytest.raises(KirakException) as exc_info:
            await _send_sms(module, "notifications", {"to": "+15550100", "message": "hi"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"
        with pytest.raises(KirakException) as exc_info:
            await _send_push(module, "notifications", {"to": "tok", "title": "t", "body": "b"})
        assert exc_info.value.code == "PROVIDER_NOT_CONFIGURED"

    async def test_push_selection(self):
        module = _notifications(push={"default_provider": "fcm", "providers": {"fcm": {"type": "fake_push"}}})
        result = await _send_push(module, "notifications", {"to": "tok", "title": "t", "body": "b"})
        assert result["data"]["id"] == "push-by-fcm"

    async def test_send_multi_passes_the_provider_through_per_channel(self):
        module = _notifications(email=TWO_EMAIL)
        module.send_email = AsyncMock(return_value={"status": "success", "data": {}})
        module.send_sms = AsyncMock(return_value={"status": "success", "data": {}})
        await module.send_multi({
            "user_id": "u1",
            "channels": ["email", "sms"],
            "data": {
                "email": {**EMAIL_PARAMS, "provider": "backup"},
                "sms": {"to": "+15550100", "message": "hi"},
            },
        })
        assert module.send_email.call_args.args[0]["provider"] == "backup"
        assert "provider" not in module.send_sms.call_args.args[0]


class TestFailureContract:
    async def test_provider_failure_raises_instead_of_returning_success(self):
        module = _notifications(email={
            "default_provider": "bad", "providers": {"bad": {"type": "failing_email"}},
        })
        with pytest.raises(KirakException) as exc_info:
            await _send_email(module, "notifications", dict(EMAIL_PARAMS))
        assert exc_info.value.code == "EMAIL_ERROR"

    def _client_error(self, code="Throttling"):
        return ClientError({"Error": {"Code": code, "Message": "slow down"}}, "SendRawEmail")

    async def test_ses_client_error_becomes_email_error(self):
        from kirak.notifications.services.aws_ses import AwsSesProvider
        provider = AwsSesProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=self._client_error())
        with pytest.raises(KirakException) as exc_info:
            await provider.send("to@example.com", "from@example.com", "s", "<p>h</p>", "h")
        assert exc_info.value.code == "EMAIL_ERROR"
        assert exc_info.value.details["provider_code"] == "Throttling"

    async def test_ses_unexpected_error_becomes_email_error(self):
        from kirak.notifications.services.aws_ses import AwsSesProvider
        provider = AwsSesProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(KirakException) as exc_info:
            await provider.send("to@example.com", "from@example.com", "s", "<p>h</p>", "h")
        assert exc_info.value.code == "EMAIL_ERROR"

    async def test_ses_success_returns_the_message_id(self):
        from kirak.notifications.services.aws_ses import AwsSesProvider
        provider = AwsSesProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(return_value=ET.fromstring("<r><MessageId>m-1</MessageId></r>"))
        result = await provider.send("to@example.com", "from@example.com", "s", "<p>h</p>", "h")
        assert result["success"] is True and result["id"] == "m-1"

    async def test_smtp_error_becomes_email_error(self):
        from kirak.notifications.services.smtp import SmtpProvider
        provider = SmtpProvider({"smtp_host": "smtp.example.com"})
        with patch("smtplib.SMTP", side_effect=smtplib.SMTPConnectError(421, "no route")):
            with pytest.raises(KirakException) as exc_info:
                await provider.send("to@example.com", "from@example.com", "s", "<p>h</p>", "h")
        assert exc_info.value.code == "EMAIL_ERROR"
        assert exc_info.value.details["provider_code"] == "SMTPConnectError"

    def test_smtp_requires_a_host(self):
        from kirak.notifications.services.smtp import SmtpProvider
        with pytest.raises(ConfigurationError, match="smtp_host"):
            SmtpProvider({"name": "relay"})

    async def test_sns_client_error_becomes_sms_error(self):
        from kirak.notifications.services.aws_sns import AwsSnsProvider
        provider = AwsSnsProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=self._client_error("InvalidParameter"))
        with pytest.raises(KirakException) as exc_info:
            await provider.send("+15550100", "hi")
        assert exc_info.value.code == "SMS_ERROR"
        assert exc_info.value.details["provider_code"] == "InvalidParameter"

    async def test_sns_success_returns_the_message_id(self):
        from kirak.notifications.services.aws_sns import AwsSnsProvider
        provider = AwsSnsProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(return_value=ET.fromstring("<r><MessageId>s-1</MessageId></r>"))
        result = await provider.send("+15550100", "hi")
        assert result["success"] is True and result["id"] == "s-1"

class TestFirebaseSend:
    """FCM's HTTP v1 API: one request per device token, answered by the check_http fixture."""

    @pytest.fixture
    def fcm(self, check_http):
        """replies: device token -> the FCM answer (default 200); returns the recorded requests."""
        replies = {}

        def route(request):
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": f"tok-{len(requests)}", "expires_in": 3600})
            reply = replies.get(json.loads(request.content)["message"]["token"])
            if isinstance(reply, Exception):
                raise reply
            return reply or httpx.Response(200, json={"name": "projects/proj-1/messages/1"})
        requests = check_http(route)
        return SimpleNamespace(replies=replies, requests=requests)

    @staticmethod
    def _error(status, fcm_status, error_code=None):
        error = {"code": status, "message": "refused", "status": fcm_status}
        if error_code:
            error["details"] = [{"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError",
                                 "errorCode": error_code}]
        return httpx.Response(status, json={"error": error})

    @staticmethod
    def _sends(requests):
        return [request for request in requests if request.url.host == "fcm.googleapis.com"]

    @pytest.fixture
    def firebase(self, firebase_credentials):
        from kirak.notifications.services.firebase import FirebaseProvider
        return FirebaseProvider({"name": "fcm", "credentials_json": firebase_credentials})

    async def test_one_request_per_token(self, fcm, firebase):
        result = await firebase.send(["a", "b"], "T", "B", data={"k": "v"})
        assert (result["success_count"], result["failure_count"], result["failures"]) == (2, 0, [])
        assert "projects/proj-1/messages/1" in result["ids"]
        sends = self._sends(fcm.requests)
        assert sorted(json.loads(r.content)["message"]["token"] for r in sends) == ["a", "b"]
        assert json.loads(sends[0].content) == {"validate_only": False, "message": {
            "token": json.loads(sends[0].content)["message"]["token"],
            "notification": {"title": "T", "body": "B"}, "data": {"k": "v"}}}
        assert all(str(r.url) == "https://fcm.googleapis.com/v1/projects/proj-1/messages:send" for r in sends)

    async def test_partial_failure_is_reported_not_raised(self, fcm, firebase):
        fcm.replies["b"] = self._error(404, "NOT_FOUND", "UNREGISTERED")
        result = await firebase.send(["a", "b"], "t", "b")
        assert (result["success_count"], result["failure_count"]) == (1, 1)
        assert result["failures"] == [
            {"token": "b", "error": "INVALID_TOKEN", "gateway_error": "UNREGISTERED", "invalid_token": True}]

    async def test_total_failure_raises_push_error(self, fcm, firebase):
        fcm.replies.update(a=self._error(404, "NOT_FOUND", "UNREGISTERED"),
                           b=self._error(400, "INVALID_ARGUMENT", "INVALID_ARGUMENT"))
        with pytest.raises(KirakException) as exc_info:
            await firebase.send(["a", "b"], "t", "b")
        assert (exc_info.value.code, exc_info.value.status_code) == ("PUSH_ERROR", 400)
        assert exc_info.value.details["failure_count"] == 2
        assert exc_info.value.details["provider_code"] == "UNREGISTERED"

    async def test_fcm_down_is_unavailable(self, fcm, firebase):
        fcm.replies["a"] = self._error(503, "UNAVAILABLE", "UNAVAILABLE")
        with pytest.raises(KirakException) as exc_info:
            await firebase.send(["a"], "t", "b")
        assert (exc_info.value.status_code, exc_info.value.details["provider_code"]) == (502, "UNAVAILABLE")

    async def test_an_unreachable_token_does_not_fail_the_others(self, fcm, firebase):
        fcm.replies["b"] = httpx.ConnectError("connection reset")
        result = await firebase.send(["a", "b"], "t", "b")
        assert (result["success_count"], result["failures"][0]["gateway_error"]) == (1, "UNREACHABLE")
        assert (result["failures"][0]["error"], result["failures"][0]["invalid_token"]) == ("UNAVAILABLE", False)

    async def test_token_is_cached_between_sends(self, fcm, firebase):
        await firebase.send(["a"], "t", "b")
        await firebase.send(["a"], "t", "b")
        assert sum(r.url.host == "oauth2.googleapis.com" for r in fcm.requests) == 1

    async def test_a_refused_access_token_is_not_used_again(self, fcm, firebase):
        fcm.replies["a"] = self._error(401, "UNAUTHENTICATED")
        with pytest.raises(KirakException):
            await firebase.send(["a"], "t", "b")
        del fcm.replies["a"]
        await firebase.send(["a"], "t", "b")
        assert sum(r.url.host == "oauth2.googleapis.com" for r in fcm.requests) == 2

    async def test_oauth_failure_becomes_push_error(self, check_http, firebase):
        check_http(lambda request: httpx.Response(400, json={"error": "invalid_grant",
                                                             "error_description": "Invalid JWT Signature."}))
        with pytest.raises(KirakException) as exc_info:
            await firebase.send(["a"], "t", "b")
        assert (exc_info.value.code, exc_info.value.status_code) == ("PUSH_ERROR", 502)
        assert exc_info.value.details["provider_code"] == "invalid_grant"


class TestSecrets:
    def test_email_secrets_come_from_channel_and_instance_scoped_env(self, monkeypatch):
        monkeypatch.setenv("KIRAK_NOTIFICATION_EMAIL_PRIMARY_TOKEN", "primary-token")
        monkeypatch.setenv("KIRAK_NOTIFICATION_EMAIL_BACKUP_TOKEN", "backup-token")
        module = _notifications(email=TWO_EMAIL)
        assert module._get_email_provider("primary").config["token"] == "primary-token"
        assert module._get_email_provider("backup").config["token"] == "backup-token"

    def test_another_channels_variable_is_not_read(self, monkeypatch):
        monkeypatch.delenv("KIRAK_NOTIFICATION_EMAIL_PRIMARY_TOKEN", raising=False)
        monkeypatch.setenv("KIRAK_NOTIFICATION_SMS_PRIMARY_TOKEN", "sms-token")
        module = _notifications(email=TWO_EMAIL)
        assert module._get_email_provider("primary").config["token"] is None

    def test_ses_and_sns_read_separate_credentials(self, monkeypatch):
        monkeypatch.setenv("KIRAK_NOTIFICATION_EMAIL_SES_ACCESS_KEY", "email-key")
        monkeypatch.setenv("KIRAK_NOTIFICATION_EMAIL_SES_SECRET_KEY", "email-secret")
        monkeypatch.setenv("KIRAK_NOTIFICATION_SMS_SNS_ACCESS_KEY", "sms-key")
        monkeypatch.setenv("KIRAK_NOTIFICATION_SMS_SNS_SECRET_KEY", "sms-secret")
        module = _notifications(
            email={"default_provider": "ses", "providers": {"ses": {"type": "aws_ses", "aws_region": "us-east-1"}}},
            sms={"default_provider": "sns", "providers": {"sns": {"type": "aws_sns", "aws_region": "us-east-1"}}},
        )
        assert module._get_email_provider().config["access_key"] == "email-key"
        assert module._get_sms_provider().config["access_key"] == "sms-key"

    def test_builtin_types_can_be_named_anything(self):
        module = _notifications(email={
            "default_provider": "marketing",
            "providers": {"marketing": {"type": "smtp", "smtp_host": "smtp.example.com"}},
        })
        provider = module._get_email_provider()
        assert provider.instance_name == "marketing"
        assert provider.host == "smtp.example.com"


class TestRegistrationAndValidation:
    def test_unknown_channel_rejected(self):
        with pytest.raises(ValueError, match="Unknown notification channel"):
            _notifications().register_provider("fax", "x", _FakeEmail)

    def test_provider_must_subclass_the_channels_base_class(self):
        with pytest.raises(TypeError, match="must subclass SMSProvider"):
            _notifications().register_provider("sms", "wrong", _FakeEmail)

    def test_cannot_shadow_a_builtin(self):
        with pytest.raises(ValueError, match="already registered"):
            _notifications().register_provider("email", "smtp", _FakeEmail)

    def test_same_type_name_can_exist_in_different_channels(self):
        module = _notifications()

        class SmsSmtp(SMSProvider):
            async def send(self, phone_number, message, **kwargs):
                return {"success": True}

        module.register_provider("sms", "smtp", SmsSmtp)

    def test_decorator_form(self):
        module = _notifications(email={"default_provider": "x", "providers": {"x": {"type": "custom"}}})

        @module.register_provider("email", "custom")
        class Custom(_FakeEmail):
            pass

        assert isinstance(module._get_email_provider(), Custom)

    def test_no_channels_configured_is_valid(self):
        for provider_set in _notifications().provider_sets():
            provider_set.validate()

    def test_five_sets_one_per_channel(self):
        assert len(_notifications().provider_sets()) == 5

    def test_a_configured_channel_needs_a_default(self):
        module = _notifications(email={"providers": {"a": {"type": "fake_email"}}})
        with pytest.raises(ConfigurationError, match="default_provider is required"):
            module.provider_sets()[0].validate()

    def test_unknown_type_fails_validation(self):
        module = _notifications(email={"default_provider": "a", "providers": {"a": {"type": "acme_mail"}}})
        with pytest.raises(ConfigurationError, match="unknown type 'acme_mail'"):
            module.provider_sets()[0].validate()

    def test_all_builtins_subclass_their_channel_base_class(self):
        module = _notifications()
        expected = {
            "email": EmailProvider, "sms": SMSProvider, "push": PushProvider,
            "im": IMProvider, "webhook": WebhookProvider,
        }
        for channel, registry in module._registries.items():
            for type_name in registry._builtins:
                assert issubclass(registry.resolve(type_name), expected[channel])
