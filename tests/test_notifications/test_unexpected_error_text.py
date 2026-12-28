"""An unexpected failure in a send (a provider bug, an SDK error Kirak does not map) answers
the fixed "Unexpected provider error", with details.kind "unexpected". Before, the exception's own
text was the public message, which could carry provider or internal details."""
from unittest.mock import MagicMock

import pytest

from kirak.core.exceptions import KirakException

SECRET = "internal detail: token=abc123 at /srv/app/provider.py"

CASES = [
    ("send_email", "_send_email", "_get_email_provider", "EMAIL_ERROR",
     {"to": "a@example.com", "subject": "Hi", "html_body": "<p>Hi</p>"}),
    ("send_sms", "_send_sms", "_get_sms_provider", "SMS_ERROR", {"to": "+15550000000", "message": "Hi"}),
    ("send_push", "_send_push", "_get_push_provider", "PUSH_ERROR",
     {"to": ["t1"], "title": "Hi", "body": "Hi"}),
    ("send_im", "_send_im", "_get_im_provider", "IM_ERROR", {"to": "c1", "text": "Hi"}),
    ("send_webhook", "_send_webhook", "_get_webhook_provider", "WEBHOOK_ERROR",
     {"event": "order.created", "data": {"a": 1}}),
]


@pytest.mark.parametrize("module, function, getter, code, params", CASES)
async def test_the_exception_text_is_not_the_public_message(module, function, getter, code, params):
    import importlib

    send = getattr(importlib.import_module(f"kirak.notifications.operations.{module}"), function)
    notifications = MagicMock()
    notifications.config.email_from_address = "app@example.com"
    notifications.config.email_from_name = "App"
    getattr(notifications, getter).side_effect = RuntimeError(SECRET)
    with pytest.raises(KirakException) as exc:
        await send(notifications, None, params)
    assert exc.value.code == code
    assert exc.value.status_code == 500
    assert exc.value.message == "Unexpected provider error"
    assert exc.value.details == {"kind": "unexpected"}
    assert "abc123" not in str(exc.value.message) + str(exc.value.details)
