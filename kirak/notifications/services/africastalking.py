# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import json_body, post, send_failure

LIVE_URL = "https://api.africastalking.com/version1"
SANDBOX_URL = "https://api.sandbox.africastalking.com/version1"
SANDBOX_USERNAME = "sandbox"
# 100 Processed, 101 Sent, 102 Queued; every other recipient statusCode is a failure.
SENT_STATUS_CODES = (100, 101, 102)


class AfricastalkingProvider(SMSProvider):
    """
    Africa's Talking SMS provider (REST, no SDK).

    Config keys: username (required; "sandbox" uses the sandbox API), from_number
    (optional sender ID; else notifications.sms_from_number, else the shared sender);
    api_key is a secret read from env (required).
    """

    TYPE_NAME = "africastalking"
    SECRET_FIELDS = _specs.AFRICASTALKING.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("username", "api_key")
        self.sandbox = self.config["username"] == SANDBOX_USERNAME
        self.base_url = SANDBOX_URL if self.sandbox else LIVE_URL

    @property
    def _headers(self) -> Dict[str, str]:
        return {"apiKey": self.config["api_key"], "Accept": "application/json"}

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.sandbox, f"username '{self.config['username']}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the app's balance."""
        response = await http_get(f"{self.base_url}/user", timeout=timeout, headers=self._headers,
                                  params={"username": self.config["username"]})
        if not response.is_success:
            return http_failure(response, "Africa's Talking", resource=False)
        balance = json_body(response).get("UserData", {}).get("balance")
        return CheckResult.ok("Africa's Talking accepted the username and API key", balance=balance)

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        data = {"username": self.config["username"], "to": phone_number, "message": message}
        sender = self.config.get("from_number") or getattr(
            getattr(self.notifications, "config", None), "sms_from_number", None)
        if sender:
            data["from"] = sender
        response = await post(f"{self.base_url}/messaging", data=data, headers=self._headers,
                              error_code="SMS_ERROR", label="Africa's Talking")
        body = json_body(response)
        recipients = body.get("SMSMessageData", {}).get("Recipients") or [{}]
        first = recipients[0]
        if not response.is_success or first.get("statusCode") not in SENT_STATUS_CODES:
            detail = first if first else body.get("SMSMessageData", {})
            raise send_failure("Africa's Talking", "SMS_ERROR", response, detail, "status", "Message",
                               provider_code=first.get("statusCode"))
        return {"message": "SMS sent via Africa's Talking", "id": first.get("messageId")}
