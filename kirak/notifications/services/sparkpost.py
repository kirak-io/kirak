# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import CHECK_INCONCLUSIVE, CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import read_attachments, split_sender

API_BASES = {"us": "https://api.sparkpost.com", "eu": "https://api.eu.sparkpost.com"}


class SparkpostProvider(EmailProvider):
    """
    SparkPost provider (REST, no SDK).

    Config keys: region ("us" or "eu"); api_key is a secret read from env (required).
    """

    TYPE_NAME = "sparkpost"
    SECRET_FIELDS = _specs.SPARKPOST.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("api_key")
        region = self.config.get("region") or "us"
        if region not in API_BASES:
            raise ConfigurationError(
                f"Notification provider '{self.instance_name}' has region '{region}'; use us or eu",
                config_key=f"notifications.providers.{self.instance_name}.region",
            )
        self.base_url = API_BASES[region]

    @property
    def _headers(self) -> Dict[str, str]:
        # SparkPost takes the bare key, with no scheme.
        return {"Authorization": self.config["api_key"], "Accept": "application/json"}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the account. A 403 means the key is valid but may not read it (a send-only
        key), which proves nothing about the Transmissions permission."""
        response = await http_get(f"{self.base_url}/api/v1/account", timeout=timeout, headers=self._headers)
        if response.status_code == 403:
            return CheckResult.unverified(
                CHECK_INCONCLUSIVE, "SparkPost accepted the key, but it cannot read the account, so its "
                                    "Transmissions permission cannot be confirmed", provider_status=403)
        if not response.is_success:
            return http_failure(response, "SparkPost", resource=False)
        return CheckResult.ok("SparkPost accepted the API key")

    async def send(self, to_email: str, from_email: str, subject: str, html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        name, address = split_sender(from_email)
        sender: Any = {"email": address, "name": name} if name else address
        content: Dict[str, Any] = {"from": sender, "subject": subject}
        if html_body:
            content["html"] = html_body
        if text_body:
            content["text"] = text_body
        files = read_attachments(attachments)
        if files:
            content["attachments"] = [{"name": a.name, "type": a.content_type, "data": a.base64} for a in files]
        payload = {"recipients": [{"address": {"email": to_email}}], "content": content}
        response = await post(f"{self.base_url}/api/v1/transmissions", json=payload, headers=self._headers,
                              error_code="EMAIL_ERROR", label="SparkPost")
        body = json_body(response)
        if not response.is_success:
            errors = body.get("errors") or [{}]
            raise send_failure("SparkPost", "EMAIL_ERROR", response, errors[0], "message",
                               provider_code=errors[0].get("code"))
        return {"message": "Email sent via SparkPost", "id": body.get("results", {}).get("id")}
