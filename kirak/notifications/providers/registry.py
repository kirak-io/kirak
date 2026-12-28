# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Built-in notification provider types, one registry per channel. Classes are imported lazily."""

from kirak.catalog.specs import builtin_table, provider_kind
from kirak.core.providers import BuiltinTable, ProviderRegistry

from .base import EmailProvider, IMProvider, PushProvider, SMSProvider, WebhookProvider

CHANNELS = ("email", "sms", "push", "im", "webhook")

# Declared in kirak/catalog/specs/notifications.py.
EMAIL_BUILTINS: BuiltinTable = builtin_table(provider_kind("notifications", "email"))
SMS_BUILTINS: BuiltinTable = builtin_table(provider_kind("notifications", "sms"))
PUSH_BUILTINS: BuiltinTable = builtin_table(provider_kind("notifications", "push"))
IM_BUILTINS: BuiltinTable = builtin_table(provider_kind("notifications", "im"))
WEBHOOK_BUILTINS: BuiltinTable = builtin_table(provider_kind("notifications", "webhook"))


def create_notification_registries() -> dict:
    """One registry per channel, keyed by channel name."""
    return {
        "email": ProviderRegistry("notifications_email", EmailProvider, EMAIL_BUILTINS),
        "sms": ProviderRegistry("notifications_sms", SMSProvider, SMS_BUILTINS),
        "push": ProviderRegistry("notifications_push", PushProvider, PUSH_BUILTINS),
        "im": ProviderRegistry("notifications_im", IMProvider, IM_BUILTINS),
        "webhook": ProviderRegistry("notifications_webhook", WebhookProvider, WEBHOOK_BUILTINS),
    }
