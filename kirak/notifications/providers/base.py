# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Base classes for notification providers.

A provider raises KirakException on failure (code EMAIL_ERROR, SMS_ERROR,
PUSH_ERROR, IM_ERROR or WEBHOOK_ERROR) and returns a dict describing the send (for example {"id": ...}) on
success. Returning at all means it worked, so the response needs no success flag: a
"success" key in the dict is dropped, and {"success": False} is turned into an error.
"""

import os
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Tuple

from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import ProviderCheckMixin
from kirak.core.providers import TimedProviderMixin


class _NotificationProvider(TimedProviderMixin, ProviderCheckMixin, ABC):
    """
    Shared behaviour of the email, SMS and push provider base classes.

    Class attributes a provider declares:
        TYPE_NAME:     the "type" string used in kirak.json.
        SECRET_FIELDS: config fields read from env vars, never from kirak.json.
                       Field F on instance "ses" of the email channel is read
                       from KIRAK_NOTIFICATION_EMAIL_SES_F.
    """

    TYPE_NAME: str = ""
    SECRET_FIELDS: Tuple[str, ...] = ()

    def __init__(self, config: Dict[str, Any], notifications: Any = None):
        self.config = config
        self.notifications = notifications

    @property
    def instance_name(self) -> str:
        """The kirak.json instance name; falls back to the type when built directly."""
        return self.config.get("name") or self.TYPE_NAME

    def _require(self, *fields: str) -> None:
        """Fail early when a required config field is missing."""
        missing = [f for f in fields if not self.config.get(f)]
        if missing:
            raise ConfigurationError(
                f"Notification provider '{self.instance_name}' is missing: {', '.join(missing)}",
                config_key=f"notifications.providers.{self.instance_name}",
            )

    def _require_file(self, field: str) -> None:
        """Fail early, naming the setting, when a key file the SDK will open is not there."""
        path = self.config[field]
        if not os.path.isfile(path):
            raise ConfigurationError(
                f"Notification provider '{self.instance_name}': {field} '{path}' is not a file",
                config_key=f"notifications.providers.{self.instance_name}.{field}",
            )


class EmailProvider(_NotificationProvider):
    """Abstract base class for email providers."""

    @abstractmethod
    async def send(
        self,
        to_email: str,
        from_email: str,
        subject: str,
        html_body: str,
        text_body: str,
        attachments: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Send an email. Returns a dict with the message "id"; raises KirakException (EMAIL_ERROR) on failure."""


class SMSProvider(_NotificationProvider):
    """Abstract base class for SMS providers."""

    @abstractmethod
    async def send(self, phone_number: str, message: str, **kwargs: Any) -> Dict[str, Any]:
        """Send an SMS. Returns a dict with the message "id"; raises KirakException (SMS_ERROR) on failure."""


# failures[].error of a push result, the same on every push provider (the gateway's own is gateway_error)
PUSH_INVALID_TOKEN = "INVALID_TOKEN"  # malformed or no longer registered: the app should drop the token
PUSH_UNAVAILABLE = "UNAVAILABLE"      # the provider was not reached, or throttled: retry later
PUSH_REJECTED = "REJECTED"            # refused for another reason (the payload, the configuration)


class PushProvider(_NotificationProvider):
    """Abstract base class for push notification providers.

    send() returns the same keys on every provider (_push_result): message, success_count,
    failure_count, ids (the provider's message ids of the delivered sends) and failures, one
    {token, error, gateway_error, invalid_token} per token the provider reported as failed.
    """

    @abstractmethod
    async def send(
        self,
        tokens: List[str],
        title: str,
        body: str,
        data: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Send a push notification. Returns _push_result's dict; raises KirakException (PUSH_ERROR) when nothing
        was delivered, with the failures in its details."""

    @staticmethod
    def _push_failure(token: str, gateway_error: Any, invalid_token: bool, unavailable: bool = False) -> Dict[str, Any]:
        """One failed token. invalid_token: the provider says the token is malformed or no longer registered."""
        error = PUSH_INVALID_TOKEN if invalid_token else PUSH_UNAVAILABLE if unavailable else PUSH_REJECTED
        return {"token": token, "error": error, "gateway_error": gateway_error, "invalid_token": invalid_token}

    @staticmethod
    def _push_result(label: str, ids: List[str], failures: List[Dict[str, Any]],
                     success_count: Optional[int] = None, failure_count: Optional[int] = None) -> Dict[str, Any]:
        """The counts default to the lists; a provider that reports counts without every token passes them."""
        return {
            "message": f"Push notification sent via {label}",
            "success_count": len(ids) if success_count is None else success_count,
            "failure_count": len(failures) if failure_count is None else failure_count,
            "ids": ids,
            "failures": failures,
        }


class IMProvider(_NotificationProvider):
    """Abstract base class for chat / workspace providers (Slack, Discord, Telegram)."""

    @abstractmethod
    async def send(
        self,
        to: str,
        text: str,
        blocks: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Send a chat message. "to" is a channel, user or chat id in the platform's own
        addressing. Returns a dict with the message "id"; raises KirakException (IM_ERROR) on failure.
        """


class WebhookProvider(_NotificationProvider):
    """Abstract base class for outbound webhook providers."""

    @abstractmethod
    async def send(
        self,
        to: Optional[str],
        event: str,
        data: Dict[str, Any],
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        POST an event to a URL ("to", or the instance's configured url when empty).
        Returns a dict describing the delivery; raises KirakException (WEBHOOK_ERROR) on failure.
        """
