# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict

from kirak.catalog.specs import notifications as _specs
from kirak.core.http import KIND_UNAVAILABLE
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import sms_sender

SMS_URL = "https://rest.nexmo.com/sms/json"
BALANCE_URL = "https://rest.nexmo.com/account/get-balance"
STATUS_OK = "0"
# Per-message statuses about the account, not the message: throttled, invalid credentials, internal error,
# account barred, out of credit, destination not on a trial account's list.
ACCOUNT_STATUSES = frozenset({"1", "4", "5", "8", "9", "29"})


class VonageProvider(SMSProvider):
    """
    Vonage (formerly Nexmo) SMS provider (REST, no SDK).

    Config keys: from_number (else notifications.sms_from_number); api_key and
    api_secret are secrets read from env (required).
    """

    TYPE_NAME = "vonage"
    SECRET_FIELDS = _specs.VONAGE.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("api_key", "api_secret")

    @property
    def _credentials(self) -> Dict[str, str]:
        return {"api_key": self.config["api_key"], "api_secret": self.config["api_secret"]}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the account balance."""
        response = await http_get(BALANCE_URL, timeout=timeout, params=self._credentials)
        if not response.is_success:
            return http_failure(response, "Vonage", resource=False)
        return CheckResult.ok("Vonage accepted the credentials", balance=json_body(response).get("value"))

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = sms_sender(self.config.get("from_number"), self.notifications, self.instance_name, "Vonage")
        # Vonage takes E.164 without the leading "+".
        data = {**self._credentials, "from": sender, "to": phone_number.lstrip("+"), "text": message}
        response = await post(SMS_URL, data=data, error_code="SMS_ERROR", label="Vonage")
        body = json_body(response)
        first = (body.get("messages") or [{}])[0]
        # Vonage answers 200 with a per-message status; "0" is the only success.
        if not response.is_success or first.get("status") != STATUS_OK:
            raise send_failure("Vonage", "SMS_ERROR", response, first, "error-text", provider_code=first.get("status"),
                               kind=KIND_UNAVAILABLE if first.get("status") in ACCOUNT_STATUSES else None)
        return {"message": "SMS sent via Vonage", "id": first.get("message-id")}
