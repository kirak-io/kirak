# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED
from kirak.core.provider_check import CREDENTIALS_INVALID, CheckResult, http_failure, http_get

from ..providers.base import IMProvider
from ..utils.http import json_body, post, send_failure

GET_ME_URL = "https://api.telegram.org/bot{token}/getMe"
# Telegram answers 403 when the user blocked the bot or it left the chat: the recipient, not Kirak's token.
BLOCKED_STATUS = 403


class TelegramProvider(IMProvider):
    """
    Telegram Bot API provider. "to" is a chat id (or @channelusername).

    Config keys: bot_token is a secret read from env (required). Slack-style
    "blocks" are ignored.
    """

    TYPE_NAME = "telegram"
    SECRET_FIELDS = _specs.TELEGRAM.secret_fields
    API_URL = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("bot_token")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(GET_ME_URL.format(token=self.config["bot_token"]), timeout=timeout)
        if response.status_code in (401, 404):
            # The token is part of the URL: an unknown one is 401, a malformed one 404.
            return CheckResult.failed(CREDENTIALS_INVALID, "Telegram rejected the bot token",
                                      provider_status=response.status_code)
        if not response.is_success:
            return http_failure(response, "Telegram", resource=False)
        bot = (json_body(response).get("result") or {}).get("username")
        return CheckResult.ok("Telegram accepted the bot token", bot=bot)

    async def send(self, to: str, text: str, blocks: Optional[List[Dict[str, Any]]] = None,
                   **_kwargs: Any) -> Dict[str, Any]:
        response = await post(
            self.API_URL.format(token=self.config["bot_token"]),
            json={"chat_id": to, "text": text},
            error_code="IM_ERROR", label="Telegram",
        )
        body = json_body(response)
        if not body.get("ok"):
            raise send_failure("Telegram", "IM_ERROR", response, body, "description",
                               provider_code=body.get("error_code", response.status_code),
                               kind=KIND_REJECTED if response.status_code == BLOCKED_STATUS else None)
        return {"message": "Message sent via Telegram", "id": str(body["result"]["message_id"])}
