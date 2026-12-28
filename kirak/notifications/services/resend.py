# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import read_attachments

API_URL = "https://api.resend.com"
# Resend's answer to a key that may only send, on any other endpoint.
RESTRICTED_KEY = "restricted_api_key"


class ResendProvider(EmailProvider):
    """
    Resend provider (REST, no SDK).

    Config keys: api_key is a secret read from env (required).
    """

    TYPE_NAME = "resend"
    SECRET_FIELDS = _specs.RESEND.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("api_key")

    @property
    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.config['api_key']}"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists the domains. A sending-only key is refused with restricted_api_key, which
        proves it is valid."""
        response = await http_get(f"{API_URL}/domains", timeout=timeout, headers=self._headers)
        if json_body(response).get("name") == RESTRICTED_KEY:
            return CheckResult.ok("Resend accepted the API key; it may only send")
        if not response.is_success:
            return http_failure(response, "Resend", resource=False)
        return CheckResult.ok("Resend accepted the API key")

    async def send(self, to_email: str, from_email: str, subject: str, html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"from": from_email, "to": [to_email], "subject": subject}
        if html_body:
            payload["html"] = html_body
        if text_body:
            payload["text"] = text_body
        files = read_attachments(attachments)
        if files:
            payload["attachments"] = [{"filename": a.name, "content": a.base64} for a in files]
        response = await post(f"{API_URL}/emails", json=payload, headers=self._headers,
                              error_code="EMAIL_ERROR", label="Resend")
        body = json_body(response)
        if not response.is_success:
            raise send_failure("Resend", "EMAIL_ERROR", response, body, "message", provider_code=body.get("name"))
        return {"message": "Email sent via Resend", "id": body.get("id")}
