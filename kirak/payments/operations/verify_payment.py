# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""verify_payment operation."""

from typing import Any, Dict, Optional

from kirak.core.context import user_context
from kirak.core.exceptions import KirakException

from ._authorize import authorize, is_privileged
from ._errors import unexpected_error


def _with_row(result: Dict[str, Any], row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Every provider's result carries the same keys from the transaction row:
    the row's own status, amount and currency next to whatever the gateway reported.
    data["status"] is the row's payment_status on every provider (null without a row); a
    gateway status that differs is kept as gateway_status."""
    data = result.setdefault("data", {})
    gateway = data.get("status")
    status = row.get("payment_status") if row is not None else None
    data["status"] = status
    if gateway is not None and gateway != status:
        data.setdefault("gateway_status", gateway)
    if row is None:
        return result
    data.setdefault("transaction_id", row["id"])
    data["payment_status"] = row.get("payment_status")
    data["amount"] = row.get("amount")
    data["currency"] = row.get("currency")
    return result


async def _read_as_caller(payments, current_user, where: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    with user_context(current_user):
        result = await payments._kirak.fetch("transactions", where, limit=1)
    rows = result.get("data") or []
    return rows[0] if rows else None


async def _callers_row(payments, current_user, provider: Any, payment_id: str) -> Optional[Dict[str, Any]]:
    """This instance's row for payment_id, read as the caller: a user may read their own
    transactions (row rule), so another user's row is not found and the caller is refused
    (fails closed), as for a missing row. An id the row does not hold (a Checkout Session,
    an order) is placed by the provider first, then that row is read as the caller."""
    row = await _read_as_caller(payments, current_user, {"transaction_id": payment_id, "payment_service": provider.instance_name})
    if row is not None:
        return row
    placed = await provider._payment_row(payment_id)
    if placed is None:
        return None
    return await _read_as_caller(payments, current_user, {"id": placed["id"]})


async def _verify_payment(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Verification parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("payment_id"):
        raise KirakException("payment_id is required", code="MISSING_PAYMENT_ID", status_code=400)
    provider = payments._get_provider(params.get("provider"))
    # Ownership is resolved from the transaction row, never trusted from the request -- a
    # checkout success page has a payment id but not reliably a user_id.
    # The provider resolves the row from the id the caller has (a session or order id
    # too). Scoped to the instance that will verify it; no row fails closed for a
    # non-privileged caller.
    if payments.require_auth and not is_privileged(current_user):
        row = await _callers_row(payments, current_user, provider, params["payment_id"])
        authorize(payments, current_user, (row or {}).get("user_id"))
    else:
        row = await provider._payment_row(params["payment_id"])
    try:
        result = await provider.verify_payment(params)
    except KirakException:
        raise
    except Exception as e:
        raise unexpected_error(payments, "VERIFICATION_ERROR", "verify_payment", e)
    if row is not None:
        # Re-read: verifying may have completed the row.
        row = await provider._transaction(row["id"])
    return _with_row(result, row)
