# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import IMProvider
from ..utils.http import json_body, post, send_failure

ME_URL = "https://discord.com/api/v10/users/@me"


class DiscordProvider(IMProvider):
    """
    Discord provider using the channel messages endpoint. "to" is a channel id
    (a snowflake); the bot needs permission to post there. "blocks" are ignored.

    Config keys: bot_token is a secret read from env (required).
    """

    TYPE_NAME = "discord"
    SECRET_FIELDS = _specs.DISCORD.secret_fields
    API_URL = "https://discord.com/api/v10/channels/{channel}/messages"

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("bot_token")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(ME_URL, timeout=timeout, headers={"Authorization": f"Bot {self.config['bot_token']}"})
        if not response.is_success:
            return http_failure(response, "Discord", resource=False)
        return CheckResult.ok("Discord accepted the bot token", bot=json_body(response).get("username"))

    async def send(self, to: str, text: str, blocks: Optional[List[Dict[str, Any]]] = None,
                   **_kwargs: Any) -> Dict[str, Any]:
        response = await post(
            self.API_URL.format(channel=to), json={"content": text},
            headers={"Authorization": f"Bot {self.config['bot_token']}"},
            error_code="IM_ERROR", label="Discord",
        )
        body = json_body(response)
        if response.status_code >= 300:
            raise send_failure("Discord", "IM_ERROR", response, body, "message",
                               provider_code=body.get("code", response.status_code))
        return {"message": "Message sent via Discord", "id": body.get("id")}
