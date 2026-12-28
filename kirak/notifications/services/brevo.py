# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import read_attachments, split_sender

API_URL = "https://api.brevo.com/v3"


class BrevoProvider(EmailProvider):
    """
    Brevo (formerly Sendinblue) transactional email provider (REST, no SDK).

    Config keys: api_key is a secret read from env (required).
    """

    TYPE_NAME = "brevo"
    SECRET_FIELDS = _specs.BREVO.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("api_key")

    @property
    def _headers(self) -> Dict[str, str]:
        return {"api-key": self.config["api_key"], "Accept": "application/json"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the account the key belongs to."""
        response = await http_get(f"{API_URL}/account", timeout=timeout, headers=self._headers)
        if not response.is_success:
            return http_failure(response, "Brevo", resource=False)
        return CheckResult.ok("Brevo accepted the API key")

    async def send(self, to_email: str, from_email: str, subject: str, html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        name, address = split_sender(from_email)
        sender = {"email": address, "name": name} if name else {"email": address}
        payload: Dict[str, Any] = {"sender": sender, "to": [{"email": to_email}], "subject": subject}
        if html_body:
            payload["htmlContent"] = html_body
        if text_body:
            payload["textContent"] = text_body
        files = read_attachments(attachments)
        if files:
            payload["attachment"] = [{"name": a.name, "content": a.base64} for a in files]
        response = await post(f"{API_URL}/smtp/email", json=payload, headers=self._headers,
                              error_code="EMAIL_ERROR", label="Brevo")
        body = json_body(response)
        if not response.is_success:
            raise send_failure("Brevo", "EMAIL_ERROR", response, body, "message")
        return {"message": "Email sent via Brevo", "id": body.get("messageId")}
