# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED
from kirak.core.provider_check import CHECK_NOT_SUPPORTED, CheckResult

from ..providers.base import PushProvider
from ..utils.http import failure, json_body, post, send_failure

PUSH_URL = "https://exp.host/--/api/v2/push/send"
MAX_MESSAGES_PER_REQUEST = 100
STATUS_OK = "ok"
# Expo's per-ticket error for a token no device has any more (docs.expo.dev, push "Individual errors")
DEVICE_NOT_REGISTERED = "DeviceNotRegistered"
RATE_EXCEEDED = "MessageRateExceeded"


class ExpoProvider(PushProvider):
    """
    Expo push service provider (REST, no SDK). Tokens are Expo push tokens
    ("ExponentPushToken[...]").

    Config keys: access_token is an optional secret read from env, needed only when
    the Expo project enables push security.
    """

    TYPE_NAME = "expo"
    SECRET_FIELDS = _specs.EXPO.secret_fields

    @property
    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.config.get("access_token"):
            headers["Authorization"] = f"Bearer {self.config['access_token']}"
        return headers

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        return CheckResult.unverified(
            CHECK_NOT_SUPPORTED, "Expo has no endpoint that checks an access token without sending; "
                                 "a wrong token fails on the first send")

    async def send(self, tokens: List[str], title: str, body: str,
                   data: Optional[Dict[str, Any]] = None, **_kwargs: Any) -> Dict[str, Any]:
        """Some tokens failing is a normal partial result; raises only when nothing was delivered."""
        tickets: List[Dict[str, Any]] = []
        for start in range(0, len(tokens), MAX_MESSAGES_PER_REQUEST):
            batch = tokens[start:start + MAX_MESSAGES_PER_REQUEST]
            tickets += await self._send_batch(batch, title, body, data)

        ids = [t.get("id") for t in tickets if t.get("status") == STATUS_OK]
        failures = []
        for token, ticket in zip(tokens, tickets):
            if ticket.get("status") == STATUS_OK:
                continue
            error = (ticket.get("details") or {}).get("error")
            failures.append(self._push_failure(token, error, error == DEVICE_NOT_REGISTERED, error == RATE_EXCEEDED))
        if not ids:
            first = failures[0] if failures else {}
            raise failure("Expo", "PUSH_ERROR", KIND_REJECTED,
                          f"delivered to none of {len(tokens)} token(s): {first.get('gateway_error')}",
                          provider_code=first.get("gateway_error"), failure_count=len(failures), failures=failures)
        return self._push_result("Expo", ids, failures)

    async def _send_batch(self, tokens: List[str], title: str, body: str,
                          data: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        messages = []
        for token in tokens:
            message: Dict[str, Any] = {"to": token, "title": title, "body": body}
            if data:
                message["data"] = data
            messages.append(message)
        response = await post(PUSH_URL, json=messages, headers=self._headers,
                              error_code="PUSH_ERROR", label="Expo")
        result = json_body(response)
        # A request-level error (bad token for push security, too many projects) comes as "errors".
        if not response.is_success or result.get("errors"):
            error = (result.get("errors") or [{}])[0]
            raise send_failure("Expo", "PUSH_ERROR", response, error, "message", provider_code=error.get("code"))
        return result.get("data") or []
