# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""One configured integration instance: a named entry under integrations.providers in kirak.json.

The instance reads its own settings from kirak.json and takes the rest from its profile (the effective
configuration, see kirak/integrations/profile_rules.py). Its URLs may hold placeholders; `fill()` puts the
values in, and refuses a value that its profile pattern does not allow."""
import time
from typing import Any, Dict, Optional

import httpx

from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import LIVE, CheckResult, ProviderCheckMixin
from kirak.integrations.profile_rules import CLIENT_SECRET, REQUEST_TIME, fill, merge, placeholders, request_time

PENDING = "INTEGRATION_CHECK_PENDING"


class IntegrationProvider(ProviderCheckMixin):
    TYPE_NAME: str = ""
    SECRET_FIELDS: tuple = ()

    def __init__(self, config: Dict[str, Any], module: Any = None) -> None:
        self.name: str = config["name"]
        self.config: Dict[str, Any] = config
        self.module = module
        self.effective: Dict[str, Any] = (
            module.effective_config(config) if hasattr(module, "effective_config") else merge({}, config)
        )
        self.base_url: Optional[str] = config.get("base_url") or self.effective["base_url"]
        self.allowed_hosts = tuple(_unique(self.effective["allowed_hosts"] + list(config.get("allowed_hosts") or [])))
        self.timeout: float = float(config.get("timeout") or self.effective["timeout"])
        self.multiple_accounts: bool = bool(config.get("multiple_accounts", False))
        self.profile: Optional[str] = config.get("profile")
        self.settings: Dict[str, Any] = dict(config.get("settings") or {})
        self.audit_requests: bool = bool(config.get("audit_requests", False))
        self.audit_sample_rate: float = float(config.get("audit_sample_rate", 1.0))
        self.quotas: Dict[Any, Any] = {}  # the provider's last known rate limits, by counter (see quota.py)
        self.route_buckets: Dict[Any, str] = {}  # (counter, route) -> the route bucket its calls count against

    def log_request(self, response: httpx.Response, started: float) -> None:
        """One DEBUG line per request outside the client (token endpoint, connect lookups), in the client's
        format: method, host, path and status. Never the query, a header or the body: they carry codes and
        tokens."""
        logger = getattr(self.module, "logger", None)  # the CLI's stand-in module has none
        if logger is None:
            return
        request = response.request
        logger.debug("integration %s %s %s%s %s %dms", self.name, request.method, request.url.host,
                     request.url.path, response.status_code, int((time.monotonic() - started) * 1000))

    def setting_values(self) -> Dict[str, str]:
        """The values of the profile's settings: kirak.json's, else the profile's default."""
        values = {}
        for key, spec in self.effective["declared"]["settings"].items():
            value = self.settings.get(key, spec.get("default"))
            if value is not None:
                values[key] = str(value)
        return values

    def value_sets(self, connect: Optional[Dict[str, str]] = None,
                   connection: Optional[Dict[str, str]] = None) -> Dict[str, Dict[str, str]]:
        client_id = getattr(self, "client_id", None)  # oauth2 only; an api_key instance has none
        return {"settings": self.setting_values(), "connect": dict(connect or {}),
                "connection": dict(connection or {}), "client": {"id": str(client_id)} if client_id else {}}

    def fill(self, text: Optional[str], values: Dict[str, Dict[str, str]]) -> str:
        """text with its placeholders filled in. ConfigurationError when a value is missing or wrong."""
        return fill(text or "", values, self.effective["declared"])

    def default_headers(self, values: Dict[str, Dict[str, str]], partial: bool = False) -> Dict[str, str]:
        """The profile's api.default_headers with their placeholders filled (Xero's xero-tenant-id from the
        connection's tenant_id). partial, for the lookups at connect, leaves out a header whose value is not
        known yet (the lookup is what finds it); a value that fails its pattern raises either way."""
        headers = {}
        for name, template in self.effective["default_headers"].items():
            missing = [key for kind, key in placeholders(template) if (values.get(kind) or {}).get(key) is None]
            if missing and partial:
                continue
            headers[name] = self._with_secret_and_time(self.fill(template, values))
        return headers

    def timed_headers(self, values: Dict[str, Dict[str, str]]) -> Dict[str, str]:
        """The default headers that carry {request_time}, filled again for one request: the client lives longer
        than a request, so the time it was built with goes stale."""
        return {name: self._with_secret_and_time(self.fill(template, values))
                for name, template in self.effective["default_headers"].items() if REQUEST_TIME in template}

    def _with_secret_and_time(self, text: str) -> str:
        if CLIENT_SECRET in text:
            secret = getattr(self, "client_secret", None)  # oauth2 only; validation keeps it out of api_key
            if not secret:
                raise ConfigurationError(f"KIRAK_INTEGRATION_{self.name.upper()}_CLIENT_SECRET is not set; the "
                                         "profile sends it in a header on every call", config_key="client_secret")
            text = text.replace(CLIENT_SECRET, secret)
        return text.replace(REQUEST_TIME, request_time())

    def default_params(self, values: Dict[str, Dict[str, str]], partial: bool = False) -> Dict[str, str]:
        """The profile's api.default_params with their placeholders filled (Zoho Books' organization_id from the
        connection's active site). partial leaves out a param whose value is not known yet, as default_headers
        does; a request's own query param of the same name wins (client-level params are overridden by the
        request's own, the same precedence default_headers gets from a request's own headers)."""
        params = {}
        for name, template in self.effective["default_params"].items():
            missing = [key for kind, key in placeholders(template) if (values.get(kind) or {}).get(key) is None]
            if missing and partial:
                continue
            params[name] = self.fill(template, values)
        return params

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        # Until the token endpoint is known (a profile, or token_url for oauth2) there is nothing to ask.
        return CheckResult.unverified(PENDING, "The live check runs once the instance's endpoints are known "
                                      "(a profile, or token_url for oauth2)", layer=LIVE)


def _unique(items: list) -> list:
    seen: Dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)
