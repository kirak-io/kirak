# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""SDK-based notification providers fail with the public provider error: 400 (rejected) when the
provider refused the message, 502 (unavailable) when it is down or refuses Kirak's credentials,
500 (unexpected) for a bug -- the provider's own text only in details.reason, never in message."""
import smtplib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.exceptions import KirakException

EMAIL = {"to_email": "a@example.com", "from_email": "b@example.com", "subject": "S",
         "html_body": "<p>h</p>", "text_body": "h"}


def _shape(exc_info):
    error = exc_info.value
    return error.code, error.status_code, error.details["kind"]


class TestAws:
    def _client_error(self, code):
        from kirak.core.aws import ClientError

        return ClientError({"Error": {"Code": code, "Message": f"{code} happened"}}, "Send")

    @pytest.mark.parametrize("code, status, kind", [("MessageRejected", 400, "rejected"),
                                                    ("InvalidClientTokenId", 502, "unavailable"),
                                                    ("Throttling", 502, "unavailable")])
    async def test_ses_client_error(self, code, status, kind):
        from kirak.notifications.services.aws_ses import AwsSesProvider

        provider = AwsSesProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=self._client_error(code))
        with pytest.raises(KirakException) as ei:
            await provider.send(**EMAIL)
        assert _shape(ei) == ("EMAIL_ERROR", status, kind)
        assert ei.value.details["provider_code"] == code
        assert code not in ei.value.message

    async def test_sns_connection_failure_is_unavailable(self):
        from kirak.core.aws import EndpointConnectionError

        from kirak.notifications.services.aws_sns import AwsSnsProvider

        provider = AwsSnsProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=EndpointConnectionError(endpoint_url="https://sns.example"))
        with pytest.raises(KirakException) as ei:
            await provider.send("+15550002", "hi")
        assert _shape(ei) == ("SMS_ERROR", 502, "unavailable")

    async def test_a_bug_is_unexpected_without_its_text(self):
        from kirak.notifications.services.aws_sns import AwsSnsProvider

        provider = AwsSnsProvider({"aws_region": "us-east-1"})
        provider.client = MagicMock()
        provider.client.query = AsyncMock(side_effect=KeyError("internal_field"))
        with pytest.raises(KirakException) as ei:
            await provider.send("+15550002", "hi")
        assert _shape(ei) == ("SMS_ERROR", 500, "unexpected")
        assert "reason" not in ei.value.details and "internal_field" not in ei.value.message


class TestSmtp:
    def _provider(self):
        from kirak.notifications.services.smtp import SmtpProvider

        return SmtpProvider({"smtp_host": "smtp.example.com", "smtp_use_tls": False})

    @pytest.mark.parametrize("error, status, kind", [
        (smtplib.SMTPRecipientsRefused({"a@example.com": (550, b"no such user")}), 400, "rejected"),
        (smtplib.SMTPAuthenticationError(535, b"bad login"), 502, "unavailable"),
        (ConnectionRefusedError("refused"), 502, "unavailable"),
    ])
    async def test_failure_kinds(self, error, status, kind):
        with patch("kirak.notifications.services.smtp.smtplib.SMTP", side_effect=error):
            with pytest.raises(KirakException) as ei:
                await self._provider().send(**EMAIL)
        assert _shape(ei) == ("EMAIL_ERROR", status, kind)
        assert ei.value.details["provider_code"] == type(error).__name__


class TestTwilio:
    @pytest.fixture(autouse=True)
    def _twilio(self):
        pytest.importorskip("twilio")

    @pytest.mark.parametrize("http_status, status, kind", [(400, 400, "rejected"), (401, 502, "unavailable"),
                                                           (503, 502, "unavailable")])
    async def test_rest_error_follows_the_status(self, http_status, status, kind):
        from twilio.base.exceptions import TwilioRestException

        from kirak.notifications.services.twilio import TwilioProvider

        provider = TwilioProvider({"account_sid": "AC1", "auth_token": "tok", "from_number": "+15550001"})
        provider.client = MagicMock()
        provider.client.messages.create.side_effect = TwilioRestException(http_status, "uri", msg="nope", code=21211)
        with pytest.raises(KirakException) as ei:
            await provider.send("+15550002", "hi")
        assert _shape(ei) == ("SMS_ERROR", status, kind)
        assert ei.value.details["provider_status"] == http_status
        assert ei.value.details["provider_code"] == 21211

