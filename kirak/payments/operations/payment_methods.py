# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Saved payment methods and charge_off_session operations.

    setup/attach  -> provider saves the method with the gateway (webhook or reply
                     writes payment_methods through utils/method_store)
    list          -> reads payment_methods (no gateway call)
    detach/default -> gateway first, then the local row
    charge        -> admin/system only; replayed by idempotency_key; REQUIRES_ACTION
                     gets a fresh hosted checkout as action_url, unless the provider
                     returned the gateway's own action_url for the charge
"""

from typing import Any, Dict, Optional, Tuple

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException

from ..payments import CONNECT_PROVIDER_TYPE
from kirak.core.context import as_system
from ..providers.capabilities import SupportsOffSessionCharge, SupportsPaymentMethods
from ..utils import method_store
from ..utils.constants import IDEMPOTENT_REPLAY, REQUIRES_ACTION
from ..utils.validators import validate_payment_params
from ._authorize import authorize
from ._consent import consent_from_params
from .capabilities import _not_supported, _run
from .initiate_payment import _find_by_idempotency_key

PUBLIC_METHOD_FIELDS = (
    "id", "payment_service", "method_type", "brand", "last4", "exp_month", "exp_year", "is_default", "status",
)
RECOVERY_CARRIED_FIELDS = ("merchant_user_id", "stripe_account_id", "description")
# idempotency_scope ("<user_id>:<key>") is a 255-char column; this leaves room for the id.
MAX_IDEMPOTENCY_KEY_LENGTH = 200


def _require(params: Optional[Dict[str, Any]], *fields: str) -> Dict[str, Any]:
    if not params:
        raise KirakException("Parameters are required", code="MISSING_PARAMS", status_code=400)
    for field in fields:
        if params.get(field) in (None, ""):
            raise KirakException(f"{field} is required", code=f"MISSING_{field.upper()}", status_code=400)
    return params


def _methods_provider(payments, name: Optional[str]) -> Any:
    provider = payments._get_provider(name)
    if not isinstance(provider, SupportsPaymentMethods):
        raise _not_supported(provider, "saved payment methods")
    return provider


async def _owned_method(payments, current_user, method_id: Any) -> Dict[str, Any]:
    row = await method_store.get_method(payments._kirak, method_id)
    if not row or row.get("status") != method_store.METHOD_ACTIVE:
        raise KirakException("Payment method not found", code="PAYMENT_METHOD_NOT_FOUND", status_code=404)
    authorize(payments, current_user, row["user_id"])
    return row


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {field: row.get(field) for field in PUBLIC_METHOD_FIELDS}


async def _setup_payment_method(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "user_id")
    authorize(payments, current_user, params["user_id"])
    consent = consent_from_params(params)
    provider = _methods_provider(payments, params.get("provider"))
    return await _run(
        payments, "setup_payment_method", "PAYMENT_METHOD_ERROR",
        lambda: provider.start_payment_method_setup(dict(params, consent=consent)),
    )


async def _attach_payment_method(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "user_id", "payment_method_token")
    authorize(payments, current_user, params["user_id"])
    consent = consent_from_params(params)
    provider = _methods_provider(payments, params.get("provider"))
    return await _run(
        payments, "attach_payment_method", "PAYMENT_METHOD_ERROR",
        lambda: provider.attach_payment_method(dict(params, consent=consent)),
    )


async def _list_payment_methods(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "user_id")
    authorize(payments, current_user, params["user_id"])
    rows = await method_store.list_methods(payments._kirak, params["user_id"])
    return create_success_response(data={"payment_methods": [_public(r) for r in rows]})


async def _detach_payment_method(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "payment_method_id")
    row = await _owned_method(payments, current_user, params["payment_method_id"])
    provider = _methods_provider(payments, row["payment_service"])
    await _run(
        payments, "detach_payment_method", "PAYMENT_METHOD_ERROR",
        lambda: provider.detach_payment_method({"method": row}),
    )
    await method_store.revoke_method(payments._kirak, row["payment_service"], row["gateway_method_id"])
    return create_success_response(data={"payment_method_id": row["id"], "status": method_store.METHOD_REVOKED})


async def _set_default_payment_method(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "payment_method_id")
    row = await _owned_method(payments, current_user, params["payment_method_id"])
    provider = _methods_provider(payments, row["payment_service"])
    await _run(
        payments, "set_default_payment_method", "PAYMENT_METHOD_ERROR",
        lambda: provider.set_default_payment_method({"method": row}),
    )
    await method_store.set_default(payments._kirak, row)
    return create_success_response(data={"payment_method_id": row["id"], "is_default": True})


async def _charge_method(payments, params: Dict[str, Any]) -> Dict[str, Any]:
    """The method to charge: payment_method_id when given, else the user's default."""
    user_id = params["user_id"]
    method_id = params.get("payment_method_id")
    if method_id is None:
        row = await method_store.default_method(payments._kirak, user_id)
        if not row:
            raise KirakException(
                "User has no default payment method", code="NO_DEFAULT_PAYMENT_METHOD", status_code=400
            )
        return row
    row = await method_store.get_method(payments._kirak, method_id)
    if not row or row.get("status") != method_store.METHOD_ACTIVE or str(row.get("user_id")) != str(user_id):
        raise KirakException(
            "Payment method not found for this user", code="PAYMENT_METHOD_NOT_FOUND", status_code=404
        )
    return row


async def _charge_target(payments, charge: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Any]:
    """(method, provider) to charge. A named provider that charges off-session without
    keeping saved methods (Paddle charges a subscription) gets no method; otherwise the
    method decides the provider."""
    if charge.get("provider"):
        named = payments._get_provider(charge["provider"])
        if isinstance(named, SupportsOffSessionCharge) and not isinstance(named, SupportsPaymentMethods):
            return None, named
    method = await _charge_method(payments, charge)
    if charge.get("provider") and charge["provider"] != method["payment_service"]:
        raise KirakException(
            f"Payment method belongs to provider '{method['payment_service']}'",
            code="PROVIDER_MISMATCH", status_code=400,
        )
    return method, payments._get_provider(method["payment_service"])


def _initiator(current_user: Any) -> Dict[str, Any]:
    user = current_user or {}
    return {"role": user.get("role"), "user_id": user.get("user_id")}


async def _recovery_url(payments, provider, charge: Dict[str, Any], transaction_id: Any) -> Optional[str]:
    """A fresh hosted checkout for the same amount, for a charge the bank wants the
    customer to authenticate. A failure here is logged and leaves action_url empty:
    the charge result itself must still reach the caller."""
    params = {
        "user_id": charge["user_id"], "amount": charge["amount"], "currency": charge["currency"],
        "name": charge["name"], "type": "one_time", "quantity": 1,
        "payment_meta": {"recovers_transaction_id": transaction_id},
    }
    # Stripe Connect's checkout needs the merchant the charge was for.
    params.update({f: charge[f] for f in RECOVERY_CARRIED_FIELDS if charge.get(f)})
    try:
        result = await provider.initiate_payment(params)
    except Exception as e:
        payments._logger.error(f"Recovery checkout for transaction {transaction_id} failed: {e}", exc_info=True)
        return None
    url = (result.get("data") or {}).get("url")
    if url:
        await _store_action_url(payments, transaction_id, url)
    return url


async def _store_action_url(payments, transaction_id: Any, url: str) -> None:
    """Keep the recovery url on the charge's row, so a replay of the same
    idempotency_key returns it too. Logged, not raised: the url already exists and
    the caller still gets it from this call."""
    try:
        row = await _transaction(payments, transaction_id)
        if not row:
            return
        with as_system():
            await payments._kirak.update("transactions", {"id": transaction_id}, {
                "payment_meta": {**(row.get("payment_meta") or {}), "action_url": url},
            })
    except Exception as e:
        payments._logger.error(f"Storing action_url for transaction {transaction_id} failed: {e}", exc_info=True)


async def _transaction(payments, transaction_id: Any) -> Optional[Dict[str, Any]]:
    with as_system():
        result = await payments._kirak.fetch("transactions", {"id": transaction_id}, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


def _replay(row: Dict[str, Any]) -> Dict[str, Any]:
    """The original charge's outcome, as the first call reported it."""
    status = row.get("payment_status")
    ipn_dump = row.get("ipn_dump") or {}
    data: Dict[str, Any] = {
        "message": "Idempotent replay -- returning the original transaction",
        "transaction_id": row["id"],
        "status": status,
        # The gateway payment, where the row's transaction_id holds another object (a
        # Square row holds the order id): the replay must name what the first call did.
        "gateway_payment_id": ipn_dump.get("payment_id") or row.get("transaction_id"),
    }
    decline_code = ipn_dump.get("decline_code") or ipn_dump.get("error_code")
    if status == "failed" and decline_code:
        data["decline_code"] = decline_code
    action_url = (row.get("payment_meta") or {}).get("action_url")
    if status == REQUIRES_ACTION and action_url:
        data["action_url"] = action_url
    return create_success_response(data=data)


async def _charge_off_session(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    params = _require(params, "user_id")
    authorize(payments, current_user, None)
    if not params.get("idempotency_key"):
        # A retried charge with no key would take the money twice from a customer who
        # is not there to notice.
        raise KirakException(
            "idempotency_key is required for off-session charges",
            code="MISSING_IDEMPOTENCY_KEY", status_code=400,
        )
    if len(str(params["idempotency_key"])) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise KirakException(
            f"idempotency_key must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters",
            code="INVALID_IDEMPOTENCY_KEY", status_code=400,
        )
    charge = dict(params, type="one_time")
    validation = await validate_payment_params(charge, logger=payments._logger)
    if not validation["success"]:
        raise KirakException(validation["error"], code="INVALID_PARAMS", status_code=validation.get("status_code", 400))

    existing = await _find_by_idempotency_key(payments, charge["user_id"], charge["idempotency_key"], off_session=True)
    if existing:
        return _replay(existing)

    method, provider = await _charge_target(payments, charge)
    if not isinstance(provider, SupportsOffSessionCharge):
        raise _not_supported(provider, "off-session charges")
    if (charge.get("merchant_user_id") or charge.get("stripe_account_id")) and provider.TYPE_NAME != CONNECT_PROVIDER_TYPE:
        raise KirakException(
            "merchant_user_id/stripe_account_id need a Stripe Connect payment method",
            code="MERCHANT_NOT_SUPPORTED", status_code=400,
        )

    try:
        result = await _run(
            payments, "charge_off_session", "OFF_SESSION_CHARGE_ERROR",
            lambda: provider.charge_off_session(dict(charge, method=method, initiated_by=_initiator(current_user))),
        )
    except KirakException as e:
        # A concurrent call with the same key saved its row first; this one never
        # reached the gateway.
        if e.code != IDEMPOTENT_REPLAY:
            raise
        row = await _transaction(payments, e.details["transaction_id"])
        if not row:
            raise
        return _replay(row)
    data = result["data"]
    if data.get("status") != REQUIRES_ACTION:
        return result
    if data.get("action_url"):
        # The gateway's own page to authorize this very charge (e.g. Paystack, Flutterwave): kept for a
        # replay, and no second checkout is made.
        await _store_action_url(payments, data["transaction_id"], data["action_url"])
    else:
        data["action_url"] = await _recovery_url(payments, provider, charge, data["transaction_id"])
    return result
