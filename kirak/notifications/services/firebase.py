# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
import json
import time
from typing import Any, Dict, List, Optional

import httpx
import jwt
from cryptography.hazmat.primitives import serialization

from kirak.catalog.specs import notifications as _specs
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE, kind_for_status
from kirak.core.provider_check import (
    CHECK_INCONCLUSIVE,
    CREDENTIALS_INVALID,
    PERMISSION_DENIED,
    RESOURCE_NOT_FOUND,
    CheckResult,
    http_failure,
    http_request,
)

from ..providers.base import PushProvider
from ..utils.http import failure, json_body, post, send_failure

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ASSERTION_LIFETIME_SECONDS = 3600
TOKEN_EXPIRY_MARGIN_SECONDS = 60
# FCM v1 has no multicast: one request per device token, this many at a time.
MAX_CONCURRENT_SENDS = 10
# A device token no device can have; the credential check's dry run is sent to it.
CHECK_DEVICE_TOKEN = "kirak-credential-check"
FCM_ERROR_TYPE = "type.googleapis.com/google.firebase.fcm.v1.FcmError"
# FCM's answers to a token that is malformed or no longer registered: the request itself was accepted.
TOKEN_ERROR_CODES = frozenset({"INVALID_ARGUMENT", "UNREGISTERED"})
SERVICE_ACCOUNT_FIELDS = ("client_email", "private_key")


class FirebaseProvider(PushProvider):
    """
    Firebase Cloud Messaging through its HTTP v1 API (REST, no SDK).

    credentials_json is a secret read from env (required): the contents of the Firebase
    service account key file. firebase_project_id overrides the project in it. The OAuth access
    token is cached until it expires.
    """

    TYPE_NAME = "firebase"
    SECRET_FIELDS = _specs.FIREBASE.secret_fields

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("credentials_json")
        account = self._service_account()
        self._client_email = account["client_email"]
        self._key_id = account.get("private_key_id")
        self._project_id = config.get("firebase_project_id") or account.get("project_id")
        if not self._project_id:
            raise self._config_error("has no project_id: set firebase_project_id")
        try:
            self._private_key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
        except (ValueError, TypeError) as e:
            raise self._config_error("has a private_key that is not a PEM RSA key") from e
        self._access_token: Optional[str] = None
        self._token_expires_at = 0.0

    def _service_account(self) -> Dict[str, Any]:
        # The secret's text is never put in an error: it holds the private key.
        try:
            account = json.loads(self.config["credentials_json"])
        except ValueError:
            account = None
        if not isinstance(account, dict):
            raise self._config_error("is not JSON (paste the contents of the service account key file)")
        missing = [field for field in SERVICE_ACCOUNT_FIELDS if not account.get(field)]
        if missing:
            raise self._config_error(f"is missing {', '.join(missing)}")
        return account

    def _config_error(self, problem: str) -> ConfigurationError:
        return ConfigurationError(
            f"Notification provider '{self.instance_name}': credentials_json {problem}",
            config_key=f"notifications.providers.{self.instance_name}.credentials_json",
        )

    def _assertion(self) -> str:
        """The signed JWT Google exchanges for an access token."""
        now = int(time.time())
        claims = {"iss": self._client_email, "scope": SCOPE, "aud": TOKEN_URL,
                  "iat": now, "exp": now + ASSERTION_LIFETIME_SECONDS}
        headers = {"kid": self._key_id} if self._key_id else None
        return jwt.encode(claims, self._private_key, algorithm="RS256", headers=headers)

    def _token_form(self) -> Dict[str, str]:
        return {"grant_type": JWT_BEARER_GRANT, "assertion": self._assertion()}

    def _message(self, token: str, title: Optional[str] = None, body: Optional[str] = None,
                 data: Optional[Dict[str, str]] = None, validate_only: bool = False) -> Dict[str, Any]:
        message: Dict[str, Any] = {"token": token}
        if title is not None or body is not None:
            message["notification"] = {"title": title, "body": body}
        if data:
            message["data"] = data
        return {"validate_only": validate_only, "message": message}

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Gets an access token (proves the service account), then a dry run to a token that
        cannot exist: FCM checks the permission on the project before the token, so a token
        error means both are fine. Nothing is delivered."""
        response = await http_request("POST", TOKEN_URL, timeout=timeout, data=self._token_form())
        body = json_body(response)
        if "access_token" not in body:
            if response.status_code in (400, 401) and "error" in body:
                # Google's OAuth answers a revoked or wrong key with 400 invalid_grant.
                return CheckResult.failed(CREDENTIALS_INVALID, "Google rejected the service account key",
                                          provider_status=response.status_code, provider_code=str(body["error"]))
            return http_failure(response, "Google OAuth", resource=False)

        response = await http_request(
            "POST", SEND_URL.format(project_id=self._project_id), timeout=timeout,
            headers={"Authorization": f"Bearer {body['access_token']}"},
            json=self._message(CHECK_DEVICE_TOKEN, validate_only=True),
        )
        if _fcm_error_code(response) in TOKEN_ERROR_CODES:
            return CheckResult.ok("FCM accepted the service account (dry run to an invalid token)")
        if response.status_code == 403:
            return CheckResult.failed(PERMISSION_DENIED, "The service account may not send messages for this project",
                                      provider_status=403)
        if response.status_code == 404:
            return CheckResult.failed(RESOURCE_NOT_FOUND, "FCM does not know the project", provider_status=404)
        if response.is_success:
            return CheckResult.unverified(CHECK_INCONCLUSIVE, "FCM accepted a dry run to an invalid token")
        return http_failure(response, "Firebase FCM")

    async def send(self, tokens: List[str], title: str, body: str,
                   data: Optional[Dict[str, str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        """
        Send push notification using Firebase Cloud Messaging.

        Some tokens failing is a normal partial result and is reported through
        failure_count. Raises only when nothing was delivered.
        """
        access_token = await self._token()
        limit = asyncio.Semaphore(MAX_CONCURRENT_SENDS)

        async def send_one(token: str) -> Dict[str, Any]:
            async with limit:
                try:
                    response = await post(
                        SEND_URL.format(project_id=self._project_id), json=self._message(token, title, body, data),
                        headers={"Authorization": f"Bearer {access_token}"},
                        error_code="PUSH_ERROR", label="Firebase FCM",
                    )
                except KirakException:
                    # FCM was not reached for this token (post logged why); the others may still be delivered.
                    return {"token": token, "success": False, "error": "UNREACHABLE", "kind": KIND_UNAVAILABLE}
            return _result(token, response)

        results = await asyncio.gather(*(send_one(token) for token in tokens))
        if any(result.get("error") == "UNAUTHENTICATED" for result in results):
            self._access_token = None

        ids = [result["id"] for result in results if result["success"]]
        failures = [
            self._push_failure(result["token"], result["error"], result["error"] in TOKEN_ERROR_CODES,
                               result["kind"] == KIND_UNAVAILABLE)
            for result in results if not result["success"]
        ]
        if not ids:
            unavailable = any(result["kind"] == KIND_UNAVAILABLE for result in results)
            raise failure("Firebase FCM", "PUSH_ERROR", KIND_UNAVAILABLE if unavailable else KIND_REJECTED,
                          f"delivered to none of {len(tokens)} token(s)", failure_count=len(failures),
                          provider_code=results[0]["error"], failures=failures)
        return self._push_result("Firebase FCM", ids, failures)

    async def _token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token
        response = await post(TOKEN_URL, data=self._token_form(), error_code="PUSH_ERROR", label="Google OAuth")
        body = json_body(response)
        if "access_token" not in body:
            raise send_failure("Google OAuth", "PUSH_ERROR", response, body, "error_description",
                               provider_code=body.get("error"), kind=KIND_UNAVAILABLE)
        self._access_token = body["access_token"]
        self._token_expires_at = time.time() + int(body.get("expires_in", 3600)) - TOKEN_EXPIRY_MARGIN_SECONDS
        return self._access_token


def _fcm_error_code(response: httpx.Response) -> Optional[str]:
    """FCM's error code (UNREGISTERED, QUOTA_EXCEEDED, ...) from an error body, else its
    status (UNAUTHENTICATED, NOT_FOUND, ...); None for a success."""
    if response.is_success:
        return None
    error = json_body(response).get("error")
    if not isinstance(error, dict):
        return None
    for detail in error.get("details") or []:
        if isinstance(detail, dict) and detail.get("@type") == FCM_ERROR_TYPE and detail.get("errorCode"):
            return str(detail["errorCode"])
    status = error.get("status")
    return str(status) if status else None


def _result(token: str, response: httpx.Response) -> Dict[str, Any]:
    """One token's outcome. The message id is FCM's resource name, e.g. projects/p/messages/123."""
    if response.is_success:
        return {"token": token, "success": True, "id": json_body(response).get("name")}
    return {"token": token, "success": False, "error": _fcm_error_code(response) or f"HTTP {response.status_code}",
            "kind": kind_for_status(response.status_code)}
