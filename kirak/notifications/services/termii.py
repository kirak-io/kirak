# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import sms_sender

DEFAULT_BASE_URL = "https://api.ng.termii.com"
DEFAULT_CHANNEL = "generic"
SMS_CHANNELS = ("generic", "dnd")
MESSAGE_TYPE = "plain"
CODE_OK = "ok"


class TermiiProvider(SMSProvider):
    """
    Termii SMS provider (REST, no SDK).

    Config keys: base_url (the account's API URL from the dashboard), channel
    ("generic" or "dnd"), from_number (the sender ID; else
    notifications.sms_from_number); api_key is a secret read from env (required).
    """

    TYPE_NAME = "termii"
    SECRET_FIELDS = _specs.TERMII.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("api_key")
        self.base_url = (self.config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        self.channel = self.config.get("channel") or DEFAULT_CHANNEL
        if self.channel not in SMS_CHANNELS:
            raise ConfigurationError(
                f"Notification provider '{self.instance_name}' has channel '{self.channel}'; "
                f"use one of: {', '.join(SMS_CHANNELS)}",
                config_key=f"notifications.providers.{self.instance_name}.channel",
            )

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the balance."""
        response = await http_get(f"{self.base_url}/api/get-balance", timeout=timeout,
                                  params={"api_key": self.config["api_key"]})
        if not response.is_success:
            return http_failure(response, "Termii", resource=False)
        body = json_body(response)
        return CheckResult.ok("Termii accepted the API key", balance=body.get("balance"),
                              currency=body.get("currency"))

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = sms_sender(self.config.get("from_number"), self.notifications, self.instance_name, "Termii")
        payload = {
            "api_key": self.config["api_key"],
            "to": phone_number.lstrip("+"),  # international format without the "+"
            "from": sender,
            "sms": message,
            "type": MESSAGE_TYPE,
            "channel": self.channel,
        }
        response = await post(f"{self.base_url}/api/sms/send", json=payload, error_code="SMS_ERROR", label="Termii")
        body = json_body(response)
        if not response.is_success or body.get("code") != CODE_OK:
            raise send_failure("Termii", "SMS_ERROR", response, body, "message")
        return {"message": "SMS sent via Termii", "id": body.get("message_id")}
