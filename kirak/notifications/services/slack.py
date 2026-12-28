# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE
from kirak.core.provider_check import CREDENTIALS_INVALID, PERMISSION_DENIED, CheckResult, http_failure, http_request

from ..providers.base import IMProvider
from ..utils.http import json_body, post, send_failure

AUTH_TEST_URL = "https://slack.com/api/auth.test"
SCOPES_HEADER = "x-oauth-scopes"
SEND_SCOPE = "chat:write"
# Slack error codes (in a 200 answer) for a bot token that is not valid: Kirak's configuration, not the caller.
TOKEN_ERRORS = frozenset({"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired",
                          "missing_scope", "not_allowed_token_type"})


class SlackProvider(IMProvider):
    """
    Slack provider using chat.postMessage. "to" is a channel or user id (the bot
    must be a member of a private channel).

    Config keys: bot_token is a secret read from env (required, "xoxb-...").
    """

    TYPE_NAME = "slack"
    SECRET_FIELDS = _specs.SLACK.secret_fields
    API_URL = "https://slack.com/api/chat.postMessage"

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("bot_token")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """auth.test proves the token; its scopes header must include chat:write."""
        response = await http_request("POST", AUTH_TEST_URL, timeout=timeout,
                                      headers={"Authorization": f"Bearer {self.config['bot_token']}"})
        body = json_body(response)
        if not response.is_success:
            return http_failure(response, "Slack", resource=False)
        if not body.get("ok"):
            error = str(body.get("error", "unknown_error"))
            return CheckResult.failed(CREDENTIALS_INVALID, f"Slack rejected the bot token ({error})",
                                      provider_code=error)
        scopes = [s.strip() for s in response.headers.get(SCOPES_HEADER, "").split(",")]
        if SEND_SCOPE not in scopes:
            return CheckResult.failed(PERMISSION_DENIED, f"The Slack bot token lacks the {SEND_SCOPE} scope")
        return CheckResult.ok(f"Slack accepted the bot token; it has {SEND_SCOPE}", team=body.get("team"))

    async def send(self, to: str, text: str, blocks: Optional[List[Dict[str, Any]]] = None,
                   **_kwargs: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"channel": to, "text": text}
        if blocks:
            payload["blocks"] = blocks
        response = await post(
            self.API_URL, json=payload,
            headers={"Authorization": f"Bearer {self.config['bot_token']}"},
            error_code="IM_ERROR", label="Slack",
        )
        body = json_body(response)
        if not body.get("ok"):
            error = body.get("error", f"HTTP {response.status_code}")
            raise send_failure("Slack", "IM_ERROR", response, body, "error", provider_code=error,
                               kind=KIND_UNAVAILABLE if error in TOKEN_ERRORS else None)
        return {"message": "Message sent via Slack", "id": body.get("ts"), "channel": body.get("channel")}
