# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import TEST_MODE_KEY, CheckResult, http_failure, http_get

from ..providers.base import EmailProvider
from ..utils.http import json_body, post, send_failure
from ..utils.sending import read_attachments

API_BASES = {"us": "https://api.mailgun.net", "eu": "https://api.eu.mailgun.net"}
API_USER = "api"
ACTIVE_STATE = "active"


class MailgunProvider(EmailProvider):
    """
    Mailgun provider (REST, no SDK).

    Config keys: domain (required), region ("us" or "eu"); api_key is a secret read
    from env (required).
    """

    TYPE_NAME = "mailgun"
    SECRET_FIELDS = _specs.MAILGUN.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("domain", "api_key")
        region = self.config.get("region") or "us"
        if region not in API_BASES:
            raise ConfigurationError(
                f"Notification provider '{self.instance_name}' has region '{region}'; use us or eu",
                config_key=f"notifications.providers.{self.instance_name}.region",
            )
        self.base_url = API_BASES[region]

    @property
    def _auth(self):
        return (API_USER, self.config["api_key"])

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the sending domain: proves the key and the domain, and whether it is verified."""
        domain = self.config["domain"]
        response = await http_get(f"{self.base_url}/v3/domains/{domain}", timeout=timeout, auth=self._auth)
        if not response.is_success:
            return http_failure(response, "Mailgun")
        state = json_body(response).get("domain", {}).get("state")
        if state != ACTIVE_STATE:
            # An unverified domain sends only to authorized recipients, like a trial account.
            return CheckResult.warning(TEST_MODE_KEY, f"Mailgun accepted the key, but domain {domain} is {state}: "
                                                      f"only authorized recipients receive mail", state=state)
        return CheckResult.ok(f"Mailgun accepted the key; domain {domain} is active")

    async def send(self, to_email: str, from_email: str, subject: str, html_body: str, text_body: str,
                   attachments: Optional[List[str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        data = {"from": from_email, "to": to_email, "subject": subject}
        if text_body:
            data["text"] = text_body
        if html_body:
            data["html"] = html_body
        files = [("attachment", (a.name, a.content, a.content_type)) for a in read_attachments(attachments)]
        response = await post(
            f"{self.base_url}/v3/{self.config['domain']}/messages", data=data, files=files or None,
            auth=self._auth, error_code="EMAIL_ERROR", label="Mailgun",
        )
        body = json_body(response)
        if not response.is_success:
            raise send_failure("Mailgun", "EMAIL_ERROR", response, body, "message")
        return {"message": "Email sent via Mailgun", "id": body.get("id")}
