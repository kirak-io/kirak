# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .notifications import Notifications

__all__ = ["Notifications"]

# Self-register with Kirak module registry
import json as _json
import logging as _logging
from pathlib import Path as _Path

from kirak.kirak_instance import Kirak

_logger = _logging.getLogger("kirak.notifications")
_NOTIFICATION_MODELS_PATH = _Path(__file__).parent / "notification_models.json"


def _factory(k):
    if _NOTIFICATION_MODELS_PATH.exists():
        try:
            _nmodels = _json.loads(_NOTIFICATION_MODELS_PATH.read_text(encoding="utf-8-sig"))
            _merged = dict(k._crud_engine.models)
            _merged.update(_nmodels)
            k._crud_engine.models = _merged
            _logger.debug("Notification models merged into CRUD engine (%d total)", len(_merged))
        except Exception as exc:
            _logger.warning("Failed to merge notification models: %s", exc)

    instance = Notifications(kirak_instance=k, auth=getattr(k, "auth", None))
    # Give the auth module a back-reference so it can send auth emails
    # (password reset, verification). Guard in case auth is not loaded.
    if hasattr(k, 'auth') and k.auth is not None:
        k.auth.notifications = instance
    return instance


Kirak.register_module("notifications", _factory)