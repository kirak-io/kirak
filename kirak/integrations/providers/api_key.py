# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The api_key provider type: the app's own key, or one key per user."""
from typing import Any, Dict, Optional

from .base import IntegrationProvider


class ApiKeyIntegration(IntegrationProvider):
    TYPE_NAME = "api_key"
    SECRET_FIELDS = ("api_key", "webhook_secret")

    def __init__(self, config: Dict[str, Any], module: Any = None) -> None:
        super().__init__(config, module)
        self.key_owner: Optional[str] = config.get("key_owner")
        self._placement: Dict[str, Any] = dict(config.get("auth") or self.effective.get("key") or {})
        self.verify: Optional[Dict[str, Any]] = config.get("verify") or self.effective.get("verify")
        self.api_key: Optional[str] = config.get("api_key")
        self.webhook_secret: Optional[str] = config.get("webhook_secret")

    @property
    def placement(self) -> Dict[str, Any]:
        """Where the key goes, with a Basic user name's placeholders filled from the settings (Twilio's
        {settings.account_sid}); filled per call, so a missing setting is a configuration error then, not at load."""
        username = self._placement.get("username")
        if not username or "{" not in username:
            return self._placement
        return {**self._placement, "username": self.fill(username, self.value_sets())}
