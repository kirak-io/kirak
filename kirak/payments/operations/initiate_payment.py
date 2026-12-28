# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""initiate_payment operation."""

from typing import Any, Awaitable, Callable, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException

from ..providers.capabilities import SupportsPaymentMethods
from ..utils.constants import OFF_SESSION_TYPE
from ..utils.validators import validate_payment_params
from ._authorize import authorize_checkout
from ._consent import consent_from_params
from ._errors import unexpected_error
from .capabilities import _check_subscriptions_supported, _not_supported

# The transaction types initiate_payment creates (validate_payment_params allows only these).
CHECKOUT_TYPES = ("one_time", "subscription")
# payment_meta key holding an idempotent checkout's request and first result.
REPLAY_META_KEY = "kirak_idempotent"
# The params a retry with the same idempotency_key must repeat (plus the instance).
FINGERPRINT_FIELDS = (
    "amount", "currency", "quantity", "type", "subscription_plan_id", "price_id",
    "subscription_plan_variation_id", "merchant_user_id", "stripe_account_id",
)


async def _find_by_idempotency_key(
    payments, user_id: Any, idempotency_key: str, off_session: bool = False,
) -> Optional[Dict[str, Any]]:
    """The transactions row already created for this (user_id, idempotency_key) pair by
    the same operation (a charge_off_session row when off_session, else a checkout
    row), or None: a key reused across the two must not turn a charge into a replay of
    a checkout, or the other way round. Fetched as system: whether a call is a replay must
    not depend on what the caller may read (an off-session charge made by server code, or a
    guest caller when payments.require_auth is off), or a missed row means a second charge.

    Read then write, not one atomic operation: two calls with the same key at the exact
    same instant could both reach the provider (same class of race as _record_refund).
    """
    operation = {"transaction_type": OFF_SESSION_TYPE} if off_session else {"transaction_type__in": list(CHECKOUT_TYPES)}
    with as_system():
        result = await payments._kirak.fetch(
            "transactions", {"user_id": user_id, "idempotency_key": idempotency_key, **operation}, limit=1
        )
    rows = result.get("data") or []
    return rows[0] if rows else None


def _fingerprint(params: Dict[str, Any], provider: Any) -> Dict[str, Any]:
    """What a retry with the same idempotency_key must ask for again."""
    return {**{f: params.get(f) for f in FINGERPRINT_FIELDS}, "provider": provider.instance_name}


async def _record_idempotency_key(
    payments, transaction_id: Any, idempotency_key: str, request: Dict[str, Any], result: Dict[str, Any],
) -> None:
    """Store the key with the request it was used for and the result it got (the
    checkout url and ids), so a retry gets the same answer. Best-effort: a
    failure here must not turn an already-successful checkout into an error, so it is
    logged and swallowed rather than raised."""
    with as_system():
        try:
            rows = (await payments._kirak.fetch("transactions", {"id": transaction_id}, limit=1)).get("data") or []
            meta = (rows[0].get("payment_meta") if rows else None) or {}
            await payments._kirak.update("transactions", {"id": transaction_id}, {
                "idempotency_key": idempotency_key,
                "payment_meta": {**meta, REPLAY_META_KEY: {"request": request, "result": result}},
            })
        except Exception as e:
            payments._logger.error(f"Failed to record idempotency_key for transaction {transaction_id}: {e}")


def _replay(existing: Dict[str, Any], request: Dict[str, Any]) -> Dict[str, Any]:
    """The first call's answer for a retry with the same idempotency_key; a key reused
    for another amount, currency, plan or provider is refused, as the gateways do."""
    stored = (existing.get("payment_meta") or {}).get(REPLAY_META_KEY) or {}
    if stored.get("request") and stored["request"] != request:
        raise KirakException(
            "idempotency_key was already used for a different payment", code="IDEMPOTENCY_KEY_REUSED",
            status_code=409, details={"transaction_id": existing["id"]},
        )
    return create_success_response(data={
        **(stored.get("result") or {}),
        "message": "Idempotent replay -- returning the original transaction",
        "transaction_id": existing["id"],
        "payment_status": existing.get("payment_status"),
    })


async def initiate_once(payments, params: Dict[str, Any], provider: Any, call: Callable[[], Awaitable[Dict[str, Any]]]):
    """Run a checkout-creating call once per (user_id, idempotency_key): a retry replays
    the first result. Shared by initiate_payment and connect_checkout."""
    idempotency_key = params.get("idempotency_key")
    if not idempotency_key:
        return await call()
    request = _fingerprint(params, provider)
    existing = await _find_by_idempotency_key(payments, params.get("user_id"), idempotency_key)
    if existing:
        return _replay(existing, request)
    result = await call()
    data = result.get("data") or {}
    if data.get("transaction_id") is not None:
        await _record_idempotency_key(payments, data["transaction_id"], idempotency_key, request, data)
    return result


async def _initiate_payment(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Payment parameters are required", code="MISSING_PARAMS", status_code=400)
    authorize_checkout(payments, current_user, params.get("user_id"))
    validation = await validate_payment_params(params, logger=payments._logger)
    if not validation["success"]:
        raise KirakException(
            validation["error"], code="INVALID_PARAMS",
            status_code=validation.get("status_code", 400),
        )
    if params.get("save_payment_method"):
        params["consent"] = consent_from_params(params)

    try:
        provider = payments._get_provider(params.get("provider"))
        _check_subscriptions_supported(provider, params)
        saves = isinstance(provider, SupportsPaymentMethods) and provider.SAVES_DURING_PAYMENT
        if params.get("save_payment_method") and not saves:
            raise _not_supported(provider, "saving a payment method during payment")
        return await initiate_once(payments, params, provider, lambda: provider.initiate_payment(params))
    except KirakException:
        raise
    except (ImportError, ValueError) as e:
        payments._logger.error(f"Provider error: {e}")
        raise KirakException(str(e), code="PROVIDER_ERROR", status_code=400)
    except Exception as e:
        raise unexpected_error(payments, "PAYMENT_ERROR", "initiate_payment", e)
