"""
17. Custom Chat Provider -- Adding a Messaging App to the Notifications Module

Adds a new chat type without modifying Kirak. This one posts to Mattermost through its
REST API, the same way the built-in Slack, Discord and Telegram providers work.

A chat provider subclasses IMProvider and implements one method:

    send(to, text, blocks=None, **kw)

"to" is a channel id in the platform's own addressing. On success it returns a dict with
an "id". On failure it RAISES KirakException (code IM_ERROR) -- it never returns
{"success": False}. Kirak's own HTTP helper turns a connection failure into that
exception for you.

The class is registered with the channel first:

    kirak.notifications.register_provider("im", "mattermost", MattermostProvider)

kirak.json (the bot token is a secret, so it is NOT written here):

    {
      "modules": ["notifications"],
      "notifications": {
        "im": {
          "default_provider": "team_chat",
          "providers": {
            "team_chat": {"type": "mattermost", "base_url": "https://chat.example.com"},
            "ops_slack": {"type": "slack"}
          }
        }
      }
    }

.env (channel and instance scoped):

    KIRAK_NOTIFICATION_IM_TEAM_CHAT_BOT_TOKEN=...

    await kirak.notifications.send_im({"to": "channel-id", "text": "hi", "provider": "ops_slack"})

See docs/contributing/adding-a-provider.md for the contract, entry points
(publishing this as a pip package) and testing.
"""

import logging
from typing import Any, Dict, List, Optional

from kirak import create_kirak_app
from kirak.notifications.providers.base import IMProvider
from kirak.notifications.utils.http import json_body, post, send_failure

logging.basicConfig(level=logging.INFO)


class MattermostProvider(IMProvider):
    """Posts a message to a Mattermost channel with a bot access token."""

    TYPE_NAME = "mattermost"
    SECRET_FIELDS = ("bot_token",)   # read from KIRAK_NOTIFICATION_IM_<INSTANCE>_BOT_TOKEN

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("base_url", "bot_token")   # fail early on missing config

    async def send(self, to: str, text: str, blocks: Optional[List[Dict[str, Any]]] = None,
                   **kwargs: Any) -> Dict[str, Any]:
        response = await post(
            f"{self.config['base_url'].rstrip('/')}/api/v4/posts",
            json={"channel_id": to, "message": text},
            headers={"Authorization": f"Bearer {self.config['bot_token']}"},
            error_code="IM_ERROR", label="Mattermost",
        )
        body = json_body(response)
        if response.status_code >= 300:
            # A provider reports failure by raising, with a stable code: 400 when Mattermost refused
            # the message, 502 when it is down or refuses the token; its own text goes to the log.
            raise send_failure("Mattermost", "IM_ERROR", response, body, "message", provider_code=body.get("id"))
        return {"message": "Message sent via Mattermost", "id": body.get("id")}


async def on_kirak_ready(kirak):
    kirak.notifications.register_provider("im", "mattermost", MattermostProvider)


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


@app.post("/api/chat-test")
async def chat_test(channel: str, provider: Optional[str] = None):
    """Post a test message. Omit provider to use the default instance."""
    kirak = app.get_kirak()
    return await kirak.notifications.send_im({
        "to": channel,
        "text": "This went through a custom chat provider.",
        "provider": provider,
    })


if __name__ == "__main__":
    import uvicorn

    print("Custom Chat Provider Example")
    print("Docs: http://localhost:8000/docs")
    print("Add to kirak.json: notifications.im.default_provider = 'team_chat' and")
    print("  notifications.im.providers.team_chat = {'type': 'mattermost', 'base_url': 'https://chat.example.com'}")
    print("Set KIRAK_NOTIFICATION_IM_TEAM_CHAT_BOT_TOKEN, then: POST /api/chat-test?channel=<channel id>")
    uvicorn.run("custom_im_provider:app", host="0.0.0.0", port=8000, reload=True)
