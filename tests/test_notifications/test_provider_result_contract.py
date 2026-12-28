# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""What the send operations do with a provider's result.

A provider that returns at all has sent the message, so the response carries no
"success" flag (the envelope already says status "success"): a "success" key in the
dict is dropped. A provider that returns {"success": False} anyway is turned into an
error instead of a success envelope.
"""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import NotificationsManifest
from kirak.notifications.notifications import Notifications
from kirak.notifications.operations.send_email import _send_email
from kirak.notifications.operations.send_push import _send_push
from kirak.notifications.operations.send_sms import _send_sms
from kirak.notifications.providers.base import EmailProvider, PushProvider, SMSProvider

# Its providers are mocks or stand-ins with placeholder answers: these tests are about the operation's checks
pytestmark = pytest.mark.stub_answers


BASES = {"email": EmailProvider, "sms": SMSProvider, "push": PushProvider}
OPERATIONS = {"email": _send_email, "sms": _send_sms, "push": _send_push}
PARAMS = {
    "email": {"to": "u@example.com", "subject": "Hi", "text_body": "t", "html_body": "<p>t</p>"},
    "sms": {"to": "+15550100", "message": "hi"},
    "push": {"to": "token-1", "title": "t", "body": "b"},
}


def _module(channel, result):
    """A Notifications module whose only provider for `channel` returns `result`."""

    class Canned(BASES[channel]):
        TYPE_NAME = "canned"

        async def send(self, *args, **kwargs):
            return dict(result)

    manifest = NotificationsManifest(
        email_from_address="from@example.com",
        **{channel: {"default_provider": "p", "providers": {"p": {"type": "canned"}}}},
    )
    module = Notifications(kirak_instance=SimpleNamespace(manifest=SimpleNamespace(notifications=manifest)))
    module.register_provider(channel, "canned", Canned)
    return module


async def _send(channel, result):
    return await OPERATIONS[channel](_module(channel, result), "notifications", dict(PARAMS[channel]))


@pytest.mark.parametrize("channel", ["email", "sms", "push"])
class TestProviderResult:
    async def test_a_success_flag_is_dropped_from_the_response(self, channel):
        response = await _send(channel, {"success": True, "id": "m-1"})
        assert response["status"] == "success"
        assert response["data"] == {"id": "m-1"}

    async def test_a_result_without_a_flag_is_returned_as_it_is(self, channel):
        response = await _send(channel, {"id": "m-1", "message": "sent"})
        assert response["data"] == {"id": "m-1", "message": "sent"}

    async def test_a_failure_result_is_an_error_with_the_providers_message(self, channel):
        with pytest.raises(KirakException) as exc_info:
            await _send(channel, {"success": False, "error": "number is blocked"})
        assert exc_info.value.code == "PROVIDER_SEND_FAILED"
        assert exc_info.value.status_code == 500
        assert exc_info.value.message == "number is blocked"

    async def test_a_failure_result_without_a_message_still_fails(self, channel):
        with pytest.raises(KirakException) as exc_info:
            await _send(channel, {"success": False})
        assert exc_info.value.code == "PROVIDER_SEND_FAILED"
        assert "send failed" in exc_info.value.message
