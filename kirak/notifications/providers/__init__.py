# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Provider interfaces and registries for notification services.

This module provides abstract base classes for notification providers and the
per-channel registries that map a kirak.json provider "type" to a class.
"""

from .base import EmailProvider, SMSProvider, PushProvider
from .registry import CHANNELS, create_notification_registries

__all__ = [
    "EmailProvider",
    "SMSProvider",
    "PushProvider",
    "CHANNELS",
    "create_notification_registries",
]
