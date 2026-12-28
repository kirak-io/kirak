# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, List, Optional

from aioapns import APNs, NotificationRequest, PushType

from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE
from kirak.core.provider_check import CHECK_INCONCLUSIVE, CREDENTIALS_INVALID, PERMISSION_DENIED, CheckResult

from ..providers.base import PushProvider
from ..utils.http import failure

# A device token no device has (APNs tokens are 64 hex digits); the credential check pushes to it.
CHECK_DEVICE_TOKEN = "0" * 64
# APNs "reason" values (developer.apple.com, "Handling notification responses from APNs").
TOKEN_REASONS = frozenset({"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"})
KEY_REASONS = frozenset({"InvalidProviderToken", "ExpiredProviderToken", "MissingProviderToken"})
TOPIC_REASONS = frozenset({"BadTopic", "TopicDisallowed", "MissingTopic"})
# APNs could not take the push now: worth retrying later
BUSY_REASONS = frozenset({"TooManyRequests", "InternalServerError", "ServiceUnavailable", "Shutdown"})


class ApnProvider(PushProvider):
    """
    Apple Push Notification service provider (token-based auth with a .p8 key).

    Config keys: apn_key_path, apn_key_id, apn_team_id, apn_bundle_id (all required,
    the bundle id is the APNs topic) and apn_use_sandbox (default false).
    The .p8 key is a file on disk, so nothing in this provider is read from env.
    """

    TYPE_NAME = "apn"

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        super().__init__(config, notifications)
        self._require("apn_key_path", "apn_key_id", "apn_team_id", "apn_bundle_id")
        self._require_file("apn_key_path")
        self.client = APNs(
            key=config["apn_key_path"],
            key_id=config["apn_key_id"],
            team_id=config["apn_team_id"],
            topic=config["apn_bundle_id"],
            use_sandbox=bool(config.get("apn_use_sandbox", False)),
        )

    def _check_offline(self) -> Optional[CheckResult]:
        sandbox = bool(self.config.get("apn_use_sandbox", False))
        return self._mode_result(sandbox, "apn_use_sandbox" if sandbox else "the production APNs")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """A background push to a device token that cannot exist. APNs checks the signing key
        and the topic (apn_bundle_id) before the token, so a token error means both are fine.
        Nothing is delivered."""
        request = NotificationRequest(device_token=CHECK_DEVICE_TOKEN, message={"aps": {"content-available": 1}},
                                      push_type=PushType.BACKGROUND)
        result = await self.client.send_notification(request)
        reason = result.description or ""
        if result.is_successful or reason in TOKEN_REASONS:
            return CheckResult.ok("APNs accepted the signing key and topic (push to an invalid device token)")
        if reason in KEY_REASONS:
            return CheckResult.failed(CREDENTIALS_INVALID, f"APNs rejected the signing key ({reason})",
                                      provider_code=reason)
        if reason in TOPIC_REASONS:
            return CheckResult.failed(PERMISSION_DENIED, f"The key may not push to apn_bundle_id ({reason})",
                                      provider_code=reason)
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"APNs answered {result.status} {reason}",
                                      provider_code=reason)

    async def send(self, tokens: List[str], title: str, body: str,
                   data: Optional[Dict[str, str]] = None, **_kwargs: Any) -> Dict[str, Any]:
        """Some tokens failing is a normal partial result; raises only when nothing was delivered."""
        message = {"aps": {"alert": {"title": title, "body": body}}, **(data or {})}
        failures: List[Dict[str, Any]] = []
        ids: List[str] = []
        for token in tokens:
            request = NotificationRequest(device_token=token, message=message, push_type=PushType.ALERT)
            try:
                result = await self.client.send_notification(request)
            except Exception as e:
                raise failure("APNs", "PUSH_ERROR", KIND_UNAVAILABLE, str(e)) from e
            if result.is_successful:
                ids.append(result.notification_id)
                continue
            reason = result.description
            failures.append(self._push_failure(token, reason, reason in TOKEN_REASONS, reason in BUSY_REASONS))

        if not ids:
            reason = failures[0]["gateway_error"] if failures else None
            # A refused provider key is Kirak's configuration; anything else is about the device tokens.
            kind = KIND_UNAVAILABLE if reason in KEY_REASONS or reason in TOPIC_REASONS else KIND_REJECTED
            raise failure("APNs", "PUSH_ERROR", kind, f"delivered to none of {len(tokens)} token(s): {reason}",
                          failure_count=len(failures), provider_code=reason, failures=failures)
        return self._push_result("APNs", ids, failures)
