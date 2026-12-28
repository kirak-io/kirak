# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""refund_payment operation."""

from typing import Any, Dict, Optional

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, GatewayError

from ..providers.base import (
    REFUND_FAILED, REFUND_MERGED, REFUND_REQUESTED, REFUND_SUCCEEDED, REFUND_UNKNOWN,
)
from ._authorize import authorize
from ._errors import unexpected_error


async def _refund_currency(payments: Any, payment_id: str, instance_name: str) -> Optional[str]:
    """The original transaction's currency, for a partial-refund amount given with no
    currency of its own -- without it, the amount would convert at the gateway edge
    using the provider's default currency instead of the charge's real one (F1c).

    Fetched as system: the currency of a refund must not depend on what the caller may read.
    Prefers a row belonging to the resolved provider instance, since transaction_id is not
    guaranteed unique across instances.
    """
    with as_system():
        result = await payments._kirak.fetch(
            "transactions", {"transaction_id": payment_id, "payment_service": instance_name}, limit=1
        )
        rows = result.get("data") or []
        if not rows:
            result = await payments._kirak.fetch("transactions", {"transaction_id": payment_id}, limit=1)
            rows = result.get("data") or []
    return rows[0].get("currency") if rows else None


def _check_refund_amount(params: Dict[str, Any]) -> None:
    """amount absent (or null) refunds everything; otherwise it must be a whole number of
    minor units, at least 1. Providers test `if params.get("amount")`, so a 0 that got
    through would be a full refund."""
    amount = params.get("amount")
    if amount is None:
        return
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 1:
        raise KirakException(
            "amount must be a whole number of minor units, at least 1 (omit it for a full refund)",
            code="INVALID_PARAMS", status_code=400,
        )


async def _check_remaining(provider: Any, row: Dict[str, Any], params: Dict[str, Any]) -> int:
    """The amount this refund takes off the payment: params amount, or everything left.
    Refused before any gateway call when more than what is left (the refunds recorded
    and in flight subtracted), so a gateway that accepts an over-refund and fails it
    later never promises one. A row without a known amount is not checked."""
    if not provider._charged_total(row):
        return int(params.get("amount") or 0)
    remaining = await provider._refundable(row)
    amount = params.get("amount") or remaining
    if remaining <= 0 or amount > remaining:
        raise KirakException(
            "The refund is more than what is left to refund on this payment", code="REFUND_EXCEEDS_REMAINING",
            status_code=400, details={"remaining": max(remaining, 0)},
        )
    return amount


def _replay(provider: Any, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The answer for a retry whose idempotency_key an earlier call already used: that
    call's result, or None when the refund may be tried again (its gateway call failed,
    or its outcome is unknown at a gateway that deduplicates the key itself)."""
    status = request.get("status")
    if status in (REFUND_REQUESTED, REFUND_MERGED, REFUND_SUCCEEDED):
        result = (request.get("meta") or {}).get("result") or {}
        return create_success_response(data={**result, "idempotent_replay": True})
    if status == REFUND_FAILED:
        return None
    if status == REFUND_UNKNOWN and provider.REFUND_IDEMPOTENT_AT_GATEWAY:
        return None
    raise KirakException(
        "A refund with this idempotency_key is in progress or its outcome is unknown; check the gateway",
        code="REFUND_IN_PROGRESS", status_code=409, details={"status": status},
    )


def _request_status(error: Exception) -> str:
    """A refused refund (the gateway said no, or Kirak refused it) may be retried; any
    other failure leaves the outcome unknown."""
    if isinstance(error, GatewayError):
        return REFUND_FAILED if error.kind == KIND_REJECTED else REFUND_UNKNOWN
    return REFUND_FAILED if isinstance(error, KirakException) else REFUND_UNKNOWN


async def _refund_payment(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Refund parameters are required", code="MISSING_PARAMS", status_code=400)
    authorize(payments, current_user, None)
    _check_refund_amount(params)
    provider = payments._get_provider(params.get("provider"))
    row = await provider._payment_row(params["payment_id"]) if params.get("payment_id") else None
    key = params.get("idempotency_key")
    if row is not None:
        amount = await _check_remaining(provider, row, params)
        if params.get("amount") and not params.get("currency") and row.get("currency"):
            params["currency"] = row["currency"]
        if key:
            earlier = await provider._begin_refund_request(row, key, amount)
            if earlier is not None:
                replayed = _replay(provider, earlier)
                if replayed is not None:
                    return replayed
                await provider._retry_refund_request(earlier, amount)
    elif params.get("amount") and not params.get("currency") and params.get("payment_id"):
        currency = await _refund_currency(payments, params["payment_id"], provider.instance_name)
        if currency:
            params["currency"] = currency
    tracked = row is not None and bool(key)
    try:
        result = await provider.refund_payment(params)
    except Exception as e:
        if tracked:
            await provider._finish_refund_request(row, key, {"error": getattr(e, "code", None)}, _request_status(e))
        if isinstance(e, KirakException):
            raise
        raise unexpected_error(payments, "REFUND_ERROR", "refund_payment", e)
    await _with_refund_status(provider, result)
    if tracked:
        await provider._finish_refund_request(row, key, result.get("data") or {}, REFUND_REQUESTED)
    return result


async def _with_refund_status(provider: Any, result: Dict[str, Any]) -> None:
    """data["status"] is SUCCEEDED, REQUESTED or FAILED on every provider: SUCCEEDED once the refund
    is recorded, else the gateway's status mapped. The gateway's own is kept as gateway_status."""
    data = result.setdefault("data", {})
    gateway = data.get("status")
    if gateway is not None:
        data["gateway_status"] = gateway
    recorded = bool(data.get("refund_id")) and await provider._refund_recorded({}, str(data["refund_id"]))
    data["status"] = REFUND_SUCCEEDED if recorded else provider._refund_status(gateway)
