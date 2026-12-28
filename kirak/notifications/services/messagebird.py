# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import sms_sender

API_URL = "https://rest.messagebird.com"


class MessagebirdProvider(SMSProvider):
    """
    MessageBird (Bird) SMS provider (REST, no SDK).

    Config keys: from_number (the originator; else notifications.sms_from_number);
    access_key is a secret read from env (required).
    """

    TYPE_NAME = "messagebird"
    SECRET_FIELDS = _specs.MESSAGEBIRD.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("access_key")

    @property
    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"AccessKey {self.config['access_key']}", "Accept": "application/json"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the balance."""
        response = await http_get(f"{API_URL}/balance", timeout=timeout, headers=self._headers)
        if not response.is_success:
            return http_failure(response, "MessageBird", resource=False)
        return CheckResult.ok("MessageBird accepted the access key")

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = sms_sender(self.config.get("from_number"), self.notifications, self.instance_name, "MessageBird")
        # Recipients are MSISDNs: E.164 digits without the "+".
        payload = {"originator": sender, "recipients": [phone_number.lstrip("+")], "body": message}
        response = await post(f"{API_URL}/messages", json=payload, headers=self._headers,
                              error_code="SMS_ERROR", label="MessageBird")
        body = json_body(response)
        if not response.is_success:
            error = (body.get("errors") or [{}])[0]
            raise send_failure("MessageBird", "SMS_ERROR", response, error, "description",
                               provider_code=error.get("code"))
        return {"message": "SMS sent via MessageBird", "id": body.get("id")}
