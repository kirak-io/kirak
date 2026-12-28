# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .payments import Payments

__all__ = ["Payments"]

# Self-register with Kirak module registry
import json as _json
import logging as _logging
from pathlib import Path as _Path

from kirak.kirak_instance import Kirak

_logger = _logging.getLogger("kirak.payments")
_PAYMENTS_MODELS_PATH = _Path(__file__).parent / "payments_models.json"


def _factory(k):
    # Merge built-in payment models (transactions, subscriptions, merchant_accounts,
    # webhook_events, payment_customers, payment_methods)
    # into the CRUD engine so hooks registered on those models fire correctly.
    # Core payment models always win on any name collision with developer models.
    if _PAYMENTS_MODELS_PATH.exists():
        try:
            _pmodels = _json.loads(_PAYMENTS_MODELS_PATH.read_text(encoding="utf-8-sig"))
            _merged = dict(k._crud_engine.models)
            _merged.update(_pmodels)
            k._crud_engine.models = _merged
            _logger.debug("Payment models merged into CRUD engine (%d total)", len(_merged))
        except Exception as exc:
            _logger.warning("Failed to merge payment models: %s", exc)

    return Payments(db_pool=k.db, auth=k.auth, kirak=k._crud_engine, kirak_instance=k)


Kirak.register_module("payments", _factory)