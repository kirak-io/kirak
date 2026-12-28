# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import read_attachments

API_URL = "https://api.postmarkapp.com"
DEFAULT_MESSAGE_STREAM = "outbound"
NO_ERROR = 0


class PostmarkProvider(EmailProvider):
    """
    Postmark provider (REST, no SDK).

    Config keys: message_stream (default "outbound"); server_token is a secret read
    from env (required).
    """

    TYPE_NAME = "postmark"
    SECRET_FIELDS = _specs.POSTMARK.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("server_token")

    @property
    def _headers(self) -> Dict[str, str]:
        return {"X-Postmark-Server-Token": self.config["server_token"], "Accept": "application/json"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the server the token belongs to."""
        response = await http_get(f"{API_URL}/server", timeout=timeout, headers=self._headers)
        if not response.is_success:
            return http_failure(response, "Postmark", resource=False)
        return CheckResult.ok("Postmark accepted the server token", server=json_body(response).get("Name"))

    async def send(self, to_email: str, from_email: str, subject: str, html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "From": from_email,
            "To": to_email,
            "Subject": subject,
            "MessageStream": self.config.get("message_stream") or DEFAULT_MESSAGE_STREAM,
        }
        if html_body:
            payload["HtmlBody"] = html_body
        if text_body:
            payload["TextBody"] = text_body
        files = read_attachments(attachments)
        if files:
            payload["Attachments"] = [
                {"Name": a.name, "Content": a.base64, "ContentType": a.content_type} for a in files
            ]
        response = await post(f"{API_URL}/email", json=payload, headers=self._headers,
                              error_code="EMAIL_ERROR", label="Postmark")
        body = json_body(response)
        if not response.is_success or body.get("ErrorCode", NO_ERROR) != NO_ERROR:
            raise send_failure("Postmark", "EMAIL_ERROR", response, body, "Message",
                               provider_code=body.get("ErrorCode"))
        return {"message": "Email sent via Postmark", "id": body.get("MessageID")}
