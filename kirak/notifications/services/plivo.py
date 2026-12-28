# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import sms_sender

ACCOUNT_URL = "https://api.plivo.com/v1/Account/{auth_id}/"
MESSAGE_URL = "https://api.plivo.com/v1/Account/{auth_id}/Message/"


class PlivoProvider(SMSProvider):
    """
    Plivo SMS provider (REST, no SDK).

    Config keys: from_number (else notifications.sms_from_number); auth_id and
    auth_token are secrets read from env (required).
    """

    TYPE_NAME = "plivo"
    SECRET_FIELDS = _specs.PLIVO.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("auth_id", "auth_token")

    @property
    def _auth(self):
        return (self.config["auth_id"], self.config["auth_token"])

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the account."""
        response = await http_get(ACCOUNT_URL.format(auth_id=self.config["auth_id"]), timeout=timeout,
                                  auth=self._auth)
        if not response.is_success:
            return http_failure(response, "Plivo", resource=False)
        return CheckResult.ok("Plivo accepted the credentials")

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = sms_sender(self.config.get("from_number"), self.notifications, self.instance_name, "Plivo")
        response = await post(
            MESSAGE_URL.format(auth_id=self.config["auth_id"]),
            json={"src": sender, "dst": phone_number, "text": message},
            auth=self._auth, error_code="SMS_ERROR", label="Plivo",
        )
        body = json_body(response)
        if not response.is_success:
            raise send_failure("Plivo", "SMS_ERROR", response, body, "error")
        ids = body.get("message_uuid") or [None]
        return {"message": "SMS sent via Plivo", "id": ids[0]}
