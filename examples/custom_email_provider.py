"""
15. Custom Email Provider -- Extending the Notifications Module

Adds a new email type without modifying Kirak. This one appends every email to a
JSON-lines file instead of sending it, which is handy in development: point the
default at it locally and at a real provider in production, with no code change.

An email provider subclasses EmailProvider and implements one method:

    send(to_email, from_email, subject, html_body, text_body, attachments, **kw)

On success it returns a dict with an "id". On failure it RAISES KirakException
(code EMAIL_ERROR) -- it never returns {"success": False}.

Each channel (email, sms, push, im, webhook) has its own providers and its own default, so the
class is registered with the channel first:

    kirak.notifications.register_provider("email", "outbox", OutboxEmailProvider)

kirak.json (two email instances; "ses" is used only when a call asks for it):

    {
      "modules": ["notifications"],
      "notifications": {
        "email_from_address": "no-reply@example.com",
        "email": {
          "default_provider": "outbox",
          "providers": {
            "outbox": {"type": "outbox", "outbox_path": "var/outbox.jsonl"},
            "ses":    {"type": "aws_ses", "aws_region": "us-east-1"}
          }
        }
      }
    }

    await kirak.notifications.send_email({..., "provider": "ses"})   # a real send

See docs/contributing/adding-a-provider.md for the contract, entry points
(publishing this as a pip package) and testing.
"""

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from kirak import create_kirak_app
from kirak.core.exceptions import KirakException
from kirak.notifications.providers.base import EmailProvider

logging.basicConfig(level=logging.INFO)

DEFAULT_OUTBOX_PATH = "var/outbox.jsonl"


class OutboxEmailProvider(EmailProvider):
    """Appends each email as one JSON line. Nothing leaves the machine."""

    TYPE_NAME = "outbox"
    SECRET_FIELDS = ()

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self.path = Path(config.get("outbox_path") or DEFAULT_OUTBOX_PATH)

    async def send(self, to_email: str, from_email: str, subject: str,
                   html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **kwargs: Any) -> Dict[str, Any]:
        message_id = uuid.uuid4().hex
        record = {
            "id": message_id, "provider": self.instance_name, "at": int(time.time()),
            "to": to_email, "from": from_email, "subject": subject,
            "text": text_body, "html": html_body, "attachments": attachments or [],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as outbox:
                outbox.write(json.dumps(record) + "\n")
        except OSError as e:
            # A provider reports failure by raising, with a stable code.
            raise KirakException(
                f"Could not write to outbox {self.path}: {e}", code="EMAIL_ERROR", status_code=500,
            ) from e
        return {"message": "Email written to outbox", "id": message_id}


async def on_kirak_ready(kirak):
    kirak.notifications.register_provider("email", "outbox", OutboxEmailProvider)


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


@app.post("/api/send-test")
async def send_test(to: str, provider: Optional[str] = None):
    """Send a test email. Omit provider to use the default instance."""
    kirak = app.get_kirak()
    return await kirak.notifications.send_email({
        "to": to,
        "subject": "Hello from Kirak",
        "text_body": "This went through a custom email provider.",
        "html_body": "<p>This went through a custom email provider.</p>",
        "provider": provider,
    })


if __name__ == "__main__":
    import uvicorn

    print("Custom Email Provider Example")
    print("Docs: http://localhost:8000/docs")
    print("Add to kirak.json: notifications.email.default_provider = 'outbox' and")
    print("  notifications.email.providers.outbox = {'type': 'outbox'}")
    print("Then: POST /api/send-test?to=you@example.com   and read var/outbox.jsonl")
    uvicorn.run("custom_email_provider:app", host="0.0.0.0", port=8000, reload=True)
