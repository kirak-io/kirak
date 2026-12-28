# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
from typing import Any, Dict

from twilio.base.exceptions import TwilioException, TwilioRestException
from twilio.rest import Client

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE, kind_for_status
from kirak.core.provider_check import PERMISSION_DENIED, TEST_MODE_KEY, CheckResult, http_failure, http_get

from ..providers.base import SMSProvider
from ..utils.http import failure

ACCOUNT_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}.json"
ACTIVE_STATUS = "active"
TRIAL_TYPE = "Trial"


class TwilioProvider(SMSProvider):
    """
    Twilio SMS provider.

    Config keys: account_sid and auth_token are secrets read from env (required).
    The sender is messaging_service_sid, else from_number, else the module-wide
    notifications.sms_from_number.
    """

    TYPE_NAME = "twilio"
    SECRET_FIELDS = _specs.TWILIO.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("account_sid", "auth_token")
        self.client = Client(config["account_sid"], config["auth_token"])

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the account: its status, and whether it is a trial (which can only text
        verified numbers)."""
        sid = self.config["account_sid"]
        response = await http_get(ACCOUNT_URL.format(sid=sid), timeout=timeout,
                                  auth=(sid, self.config["auth_token"]))
        if not response.is_success:
            return http_failure(response, "Twilio", resource=False)
        account = response.json()
        if account.get("status") != ACTIVE_STATUS:
            return CheckResult.failed(PERMISSION_DENIED, f"The Twilio account is {account.get('status')}")
        if account.get("type") == TRIAL_TYPE:
            return CheckResult.warning(TEST_MODE_KEY, "Twilio accepted the credentials, but the account is a trial: "
                                                      "only verified numbers receive messages", mode="test")
        return CheckResult.ok("Twilio accepted the credentials; the account is active", mode="live")

    async def send(self, phone_number: str, message: str, **_kwargs: Any) -> Dict[str, Any]:
        sender = self._sender()
        try:
            sent = await asyncio.to_thread(
                lambda: self.client.messages.create(to=phone_number, body=message, **sender)
            )
        except TwilioRestException as e:
            raise failure("Twilio", "SMS_ERROR", kind_for_status(e.status), str(e.msg),
                          provider_status=e.status, provider_code=e.code) from e
        except TwilioException as e:
            raise failure("Twilio", "SMS_ERROR", KIND_UNAVAILABLE, str(e)) from e
        return {"message": "SMS sent via Twilio", "id": sent.sid}

    def _sender(self) -> Dict[str, str]:
        if self.config.get("messaging_service_sid"):
            return {"messaging_service_sid": self.config["messaging_service_sid"]}
        from_number = self.config.get("from_number") or getattr(
            getattr(self.notifications, "config", None), "sms_from_number", None
        )
        if not from_number:
            raise KirakException(
                f"Twilio provider '{self.instance_name}' has no sender: set from_number or "
                f"messaging_service_sid on it, or notifications.sms_from_number",
                code="SMS_ERROR", status_code=500,
            )
        return {"from_": from_number}
