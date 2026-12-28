# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import AsyncMock, MagicMock

from kirak.core.exceptions import KirakException
from kirak.notifications.operations.send_email import _send_email

# Its providers are mocks or stand-ins with placeholder answers: these tests are about the operation's checks
pytestmark = pytest.mark.stub_answers


_PREF_ENABLED = {"statusCode": 200, "status": "success", "data": {"enabled": True}}
_PREF_DISABLED = {"statusCode": 200, "status": "success", "data": {"enabled": False}}


def _make_notifications(email_provider=None):
    n = MagicMock()
    n.config.email_from_address = "from@example.com"
    n.config.email_from_name = None
    n.logger = MagicMock()
    n._get_email_provider = MagicMock(return_value=email_provider or AsyncMock())
    n.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_ENABLED)
    n.preferences.is_event_enabled = AsyncMock(return_value=_PREF_ENABLED)
    return n


class TestSendEmailValidation:
    async def test_missing_params_raises(self):
        notifications = _make_notifications()
        with pytest.raises(KirakException) as ei:
            await _send_email(notifications, "notifications", None, None)
        assert ei.value.code == "MISSING_PARAMS"
        assert ei.value.status_code == 400

    async def test_missing_to_raises(self):
        notifications = _make_notifications()
        with pytest.raises(KirakException) as ei:
            await _send_email(notifications, "notifications", {"subject": "hi", "html_body": "<p>hi</p>"}, None)
        assert ei.value.code == "MISSING_TO"
        assert ei.value.status_code == 400

    async def test_missing_subject_raises(self):
        notifications = _make_notifications()
        with pytest.raises(KirakException) as ei:
            await _send_email(notifications, "notifications", {"to": "user@example.com"}, None)
        assert ei.value.code == "MISSING_SUBJECT"
        assert ei.value.status_code == 400

    async def test_preference_denied_raises_permission_error(self):
        notifications = _make_notifications()
        notifications.preferences.is_channel_enabled = AsyncMock(return_value=_PREF_DISABLED)
        with pytest.raises(KirakException) as ei:
            await _send_email(
                notifications, "notifications",
                {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>", "user_id": 42},
                None,
            )
        assert ei.value.code == "PREFERENCE_DENIED"
        assert ei.value.status_code == 403
        assert ei.value.details["reason"] == "user_opted_out_of_email"


class TestSendEmailSuccess:
    async def test_success_returns_envelope(self):
        provider = AsyncMock()
        provider.send = AsyncMock(return_value={"success": True, "message_id": "msg-1"})
        notifications = _make_notifications(email_provider=provider)
        result = await _send_email(
            notifications, "notifications",
            {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>"},
            None,
        )
        assert result["status"] == "success"
        assert result["data"] == {"message_id": "msg-1"}
        provider.send.assert_awaited_once()


class TestSenderName:
    """notifications.email_from_name was never read, so mail came from the bare address."""

    async def _sent_from(self, from_name, params=None):
        provider = AsyncMock()
        provider.send = AsyncMock(return_value={"success": True, "id": "m1"})
        notifications = _make_notifications(email_provider=provider)
        notifications.config.email_from_name = from_name
        await _send_email(
            notifications, "notifications",
            {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>", **(params or {})}, None,
        )
        return provider.send.call_args.kwargs["from_email"]

    async def test_the_configured_name_goes_with_the_address(self):
        assert await self._sent_from("Kirak") == "Kirak <from@example.com>"

    async def test_no_name_keeps_the_bare_address(self):
        assert await self._sent_from(None) == "from@example.com"

    async def test_a_name_with_a_comma_is_quoted(self):
        assert await self._sent_from("Acme, Inc.") == '"Acme, Inc." <from@example.com>'

    async def test_a_non_ascii_name_is_encoded_for_the_header(self):
        from kirak.notifications.utils.sending import split_sender

        sent = await self._sent_from("Caf\u00e9")
        assert sent.isascii() and sent.endswith(" <from@example.com>")
        assert split_sender(sent) == ("Caf\u00e9", "from@example.com")

    async def test_a_per_call_address_gets_the_configured_name(self):
        assert await self._sent_from("Kirak", {"from_email": "billing@example.com"}) == "Kirak <billing@example.com>"

    async def test_a_per_call_sender_with_its_own_name_is_kept(self):
        sent = await self._sent_from("Kirak", {"from_email": "Billing <billing@example.com>"})
        assert sent == "Billing <billing@example.com>"


class TestRefusedInput:
    """Attachments were dropped without a template, and input Kirak refuses answered 500."""

    def _notifications(self, tmp_path):
        provider = AsyncMock()
        provider.send = AsyncMock(return_value={"success": True, "id": "m1"})
        notifications = _make_notifications(email_provider=provider)
        (tmp_path / "files").mkdir()
        (tmp_path / "files" / "report.txt").write_text("report")
        (tmp_path / ".env").write_text("SECRET=1")
        notifications.config.attachment_base_path = str(tmp_path / "files")
        notifications.kirak.manifest.assets_path = str(tmp_path / "assets")
        return notifications, provider

    async def _send(self, notifications, **params):
        return await _send_email(notifications, "notifications",
                                 {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>", **params}, None)

    async def test_attachments_are_sent_without_a_template(self, tmp_path):
        notifications, provider = self._notifications(tmp_path)
        await self._send(notifications, attachments=True, attachment_names=["report.txt"])
        assert provider.send.call_args.kwargs["attachments"] == [str((tmp_path / "files" / "report.txt").resolve())]

    async def test_an_attachment_outside_the_base_path_is_400(self, tmp_path):
        notifications, provider = self._notifications(tmp_path)
        with pytest.raises(KirakException) as ei:
            await self._send(notifications, attachments=True, attachment_names=["../.env"])
        assert (ei.value.code, ei.value.status_code) == ("INVALID_ATTACHMENT_PATHS", 400)
        provider.send.assert_not_called()

    @pytest.mark.parametrize("field,value", [
        ("subject", "Hi\r\nBcc: victim@example.com"),
        ("to", "user@example.com\nBcc: victim@example.com"),
        ("from_email", "from@example.com\r\nBcc: victim@example.com"),
    ])
    async def test_a_line_break_in_a_header_is_400(self, tmp_path, field, value):
        notifications, provider = self._notifications(tmp_path)
        with pytest.raises(KirakException) as ei:
            await self._send(notifications, **{field: value})
        assert (ei.value.code, ei.value.status_code) == ("INVALID_EMAIL_HEADER", 400)
        provider.send.assert_not_called()

    async def test_a_template_name_outside_the_templates_is_400(self, tmp_path):
        notifications, provider = self._notifications(tmp_path)
        with pytest.raises(KirakException) as ei:
            await self._send(notifications, template_name="../../../../etc/passwd")
        assert (ei.value.code, ei.value.status_code) == ("INVALID_TEMPLATE_NAME", 400)
        provider.send.assert_not_called()


class TestSendEmailProviderErrors:
    async def test_provider_import_error_raises(self):
        notifications = _make_notifications()
        notifications._get_email_provider = MagicMock(side_effect=ImportError("boto3 missing"))
        with pytest.raises(KirakException) as ei:
            await _send_email(
                notifications, "notifications",
                {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>"},
                None,
            )
        assert ei.value.code == "PROVIDER_NOT_AVAILABLE"
        assert ei.value.status_code == 500

    async def test_provider_generic_error_raises(self):
        provider = AsyncMock()
        provider.send = AsyncMock(side_effect=RuntimeError("smtp down"))
        notifications = _make_notifications(email_provider=provider)
        with pytest.raises(KirakException) as ei:
            await _send_email(
                notifications, "notifications",
                {"to": "user@example.com", "subject": "hi", "html_body": "<p>hi</p>"},
                None,
            )
        assert ei.value.code == "EMAIL_ERROR"
        assert ei.value.status_code == 500
