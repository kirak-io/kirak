# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import json
import time
from typing import Any, Dict, List, Optional

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE
from kirak.core.provider_check import CREDENTIALS_INVALID, CheckResult, http_failure, http_request

from ..providers.base import PushProvider
from ..utils.http import failure, json_body, post, send_failure

TOKEN_URL = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"
PUSH_URL = "https://push-api.cloud.huawei.com/v1/{app_id}/messages:send"
CODE_SUCCESS = "80000000"
CODE_PARTIAL = "80100000"
CODES_TOKEN_REJECTED = ("80200001", "80200003")
HUAWEI = "Huawei Push Kit"
# failures[].gateway_error for a token Huawei listed in illegal_tokens
ILLEGAL_TOKEN = "illegal_token"
TOKEN_EXPIRY_MARGIN_SECONDS = 60


class HuaweiProvider(PushProvider):
    """
    Huawei Push Kit provider (REST, no SDK).

    Config keys: app_id (required); client_secret is a secret read from env
    (required). The OAuth access token is cached and refreshed on expiry or when
    Huawei rejects it.
    """

    TYPE_NAME = "huawei"
    SECRET_FIELDS = _specs.HUAWEI.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("app_id", "client_secret")
        self._access_token: Optional[str] = None
        self._token_expires_at = 0.0

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Gets an OAuth token, which proves app_id and client_secret."""
        response = await http_request("POST", TOKEN_URL, timeout=timeout, data={
            "grant_type": "client_credentials",
            "client_id": self.config["app_id"],
            "client_secret": self.config["client_secret"],
        })
        body = json_body(response)
        if "access_token" in body:
            return CheckResult.ok("Huawei accepted app_id and client_secret")
        if response.status_code in (400, 401) and "error" in body:
            # Huawei's OAuth answers a wrong app id or secret with 400/401 and its own error number.
            return CheckResult.failed(CREDENTIALS_INVALID, "Huawei rejected app_id or client_secret",
                                      provider_status=response.status_code, provider_code=str(body["error"]))
        return http_failure(response, "Huawei OAuth", resource=False)

    async def send(self, tokens: List[str], title: str, body: str,
                   data: Optional[Dict[str, str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        """Some tokens failing is a normal partial result; raises only when nothing was delivered."""
        message: Dict[str, Any] = {
            "notification": {"title": title, "body": body},
            "android": {"notification": {"click_action": {"type": 3}}},
            "token": tokens,
        }
        if data:
            message["data"] = json.dumps(data)
        payload = {"validate_only": False, "message": message}

        result = await self._push(payload)
        if result.get("code") in CODES_TOKEN_REJECTED:
            self._access_token = None
            result = await self._push(payload)

        code = result.get("code")
        # Huawei answers one request id for the whole send, and names only the illegal tokens of a partial one
        ids = [result["requestId"]] if result.get("requestId") else []
        if code == CODE_SUCCESS:
            return self._push_result(HUAWEI, ids, [], success_count=len(tokens), failure_count=0)
        if code == CODE_PARTIAL:
            counts = self._partial_counts(result.get("msg"), len(tokens))
            failures = [self._push_failure(token, ILLEGAL_TOKEN, True) for token in counts["illegal_tokens"]]
            if counts["success_count"] > 0:
                return self._push_result(HUAWEI, ids, failures, counts["success_count"], counts["failure_count"])
        raise failure("Huawei Push Kit", "PUSH_ERROR", KIND_UNAVAILABLE if code in CODES_TOKEN_REJECTED else KIND_REJECTED,
                      str(result.get("msg", "unknown error")), provider_code=code)

    async def _push(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        token = await self._token()
        response = await post(
            PUSH_URL.format(app_id=self.config["app_id"]), json=payload,
            headers={"Authorization": f"Bearer {token}"},
            error_code="PUSH_ERROR", label="Huawei Push Kit",
        )
        return json_body(response)

    async def _token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token
        response = await post(
            TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": self.config["app_id"],
                "client_secret": self.config["client_secret"],
            },
            error_code="PUSH_ERROR", label="Huawei OAuth",
        )
        body = json_body(response)
        if "access_token" not in body:
            raise send_failure("Huawei OAuth", "PUSH_ERROR", response, body, "error_description",
                               provider_code=body.get("error"), kind=KIND_UNAVAILABLE)
        self._access_token = body["access_token"]
        self._token_expires_at = time.time() + int(body.get("expires_in", 3600)) - TOKEN_EXPIRY_MARGIN_SECONDS
        return self._access_token

    @staticmethod
    def _partial_counts(msg: Any, total: int) -> Dict[str, Any]:
        """Huawei's partial-success msg: {"success": n, "failure": n, "illegal_tokens": [...]}."""
        try:
            info = json.loads(msg)
            success, failure = int(info["success"]), int(info["failure"])
        except (TypeError, ValueError, KeyError):
            return {"success_count": 0, "failure_count": total, "illegal_tokens": []}
        illegal = info.get("illegal_tokens") if isinstance(info, dict) else None
        return {"success_count": success, "failure_count": failure,
                "illegal_tokens": [str(t) for t in illegal] if isinstance(illegal, list) else []}
