# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, Optional

import httpx

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE
from kirak.core.provider_check import CREDENTIALS_INVALID, CheckResult, http_failure, http_request

from ..providers.base import SMSProvider
from ..utils.http import post, send_failure
from ..utils.sending import sms_sender

API_URL = "https://my.fastsms.co.uk/api"
# FastSMS answers in plain text: a number, negative for an error. -5xx are authentication errors.
AUTH_ERROR_MIN, AUTH_ERROR_MAX = -599, -500
KNOWN_ERRORS = {-100: "Not enough credits", -501: "Unknown username or password / token"}


def _number(response: httpx.Response) -> Optional[float]:
    try:
        return float(response.text.strip().split(",")[0])
    except ValueError:
        return None


class FastsmsProvider(SMSProvider):
    """
    FastSMS (UK) provider over its HTTP API (no SDK).

    Config keys: from_number (the SourceAddress; else notifications.sms_from_number);
    token is a secret read from env (required).
    """

    TYPE_NAME = "fastsms"
    SECRET_FIELDS = _specs.FASTSMS.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("token")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the credit balance."""
        response = await http_request("POST", API_URL, timeout=timeout,
                                      data={"Token": self.config["token"], "Action": "CheckCredits"})
        if not response.is_success:
            return http_failure(response, "FastSMS", resource=False)
        credits = _number(response)
        if credits is None:
            return http_failure(response, "FastSMS", resource=False)
        if AUTH_ERROR_MIN <= credits <= AUTH_ERROR_MAX:
            return CheckResult.failed(CREDENTIALS_INVALID, "FastSMS rejected the token",
                                      provider_code=str(int(credits)))
        if credits < 0:
            return http_failure(response, "FastSMS", resource=False)
        return CheckResult.ok("FastSMS accepted the token", credits=credits)

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = sms_sender(self.config.get("from_number"), self.notifications, self.instance_name, "FastSMS")
        response = await post(API_URL, data={
            "Token": self.config["token"],
            "Action": "Send",
            "DestinationAddress": phone_number.lstrip("+"),
            "SourceAddress": sender,
            "Body": message,
        }, error_code="SMS_ERROR", label="FastSMS")
        result = _number(response)
        if not response.is_success or result is None or result < 0:
            code = int(result) if result is not None else None
            reason = KNOWN_ERRORS.get(code, f"code {code}" if code is not None else f"HTTP {response.status_code}")
            # Both known codes are the account's (credit, credentials), not the caller's message.
            raise send_failure("FastSMS", "SMS_ERROR", response, {"reason": reason}, "reason", provider_code=code,
                               kind=KIND_UNAVAILABLE if code in KNOWN_ERRORS else None)
        return {"message": "SMS sent via FastSMS", "id": response.text.strip()}
