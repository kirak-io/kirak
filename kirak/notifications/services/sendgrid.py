# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import PERMISSION_DENIED, CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import split_sender

API_URL = "https://api.sendgrid.com/v3"
SCOPES_URL = f"{API_URL}/scopes"
SEND_SCOPE = "mail.send"


class SendgridProvider(EmailProvider):
    """
    SendGrid email provider (REST, no SDK).

    Config keys: api_key is a secret read from env (required).
    """

    TYPE_NAME = "sendgrid"
    SECRET_FIELDS = _specs.SENDGRID.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require('api_key')

    @property
    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.config['api_key']}"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Lists the key's scopes; sending needs mail.send."""
        response = await http_get(SCOPES_URL, timeout=timeout, headers=self._headers)
        if not response.is_success:
            return http_failure(response, "SendGrid", resource=False)
        if SEND_SCOPE not in (response.json().get("scopes") or []):
            return CheckResult.failed(PERMISSION_DENIED, f"The SendGrid API key lacks the {SEND_SCOPE} permission")
        return CheckResult.ok(f"SendGrid accepted the API key; it has {SEND_SCOPE}")

    async def send(self, to_email: str, from_email: str, subject: str,
                   html_body: str, text_body: str, **_kwargs: Any) -> Dict[str, Any]:
        """Send email using SendGrid"""
        name, address = split_sender(from_email)
        sender = {"email": address, "name": name} if name else {"email": address}
        # SendGrid requires text/plain before text/html
        content = [{"type": "text/plain", "value": text_body}] if text_body else []
        if html_body:
            content.append({"type": "text/html", "value": html_body})
        payload = {"personalizations": [{"to": [{"email": to_email}]}], "from": sender,
                   "subject": subject, "content": content}
        response = await post(f"{API_URL}/mail/send", json=payload, headers=self._headers,
                              error_code="EMAIL_ERROR", label="SendGrid")
        if not response.is_success:
            errors = json_body(response).get("errors") or [{}]
            raise send_failure("SendGrid", "EMAIL_ERROR", response, errors[0], "message")
        return {"message": "Email sent via SendGrid", "id": response.headers.get("X-Message-Id")}
