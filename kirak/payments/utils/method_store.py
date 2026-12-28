# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Local records of gateway customers and saved payment methods.

The gateway keeps the card; payment_customers and payment_methods keep only the
gateway's ids and display fields (brand, last4, expiry), so Kirak apps stay out of
card-data scope. Every call runs as the system user: these rows decide what a
caller may charge, so reading them must not depend on the caller's own access.
"""

from typing import Any, Dict, List, Optional, Tuple

from kirak.core.exceptions import KirakException

from kirak.core.context import as_system

METHOD_ACTIVE = "active"
METHOD_PENDING = "pending"
METHOD_REVOKED = "revoked"
LIST_LIMIT = 100


class MethodOwnedByAnotherUser(KirakException):
    """save_method found the gateway method already saved for another user of the
    instance (a gateway can hand the same card id to two Kirak users, e.g. one card
    and email on two accounts). Nothing was written; the other user's row is unchanged."""

    def __init__(self, existing: Dict[str, Any]):
        super().__init__(
            "Payment method is saved for another user",
            code="PAYMENT_METHOD_OWNED_BY_ANOTHER_USER",
            status_code=409,
            details={"payment_method_id": existing.get("id")},
        )


def _customer_key(service: str, user_id: Any, gateway_customer_id: str = "") -> str:
    if gateway_customer_id:
        return f"{service}:{user_id}:{gateway_customer_id}"
    return f"{service}:{user_id}"


def _method_key(service: str, gateway_method_id: str) -> str:
    return f"{service}:{gateway_method_id}"


async def _fetch(crud, model: str, where: Dict[str, Any], **options: Any) -> List[Dict[str, Any]]:
    with as_system():
        result = await crud.fetch(model, where, **options)
    return result.get("data") or []


async def _first(crud, model: str, where: Dict[str, Any], **options: Any) -> Optional[Dict[str, Any]]:
    rows = await _fetch(crud, model, where, limit=1, **options)
    return rows[0] if rows else None


async def _create(crud, model: str, data: Dict[str, Any]) -> Dict[str, Any]:
    with as_system():
        return await crud.create(model, data)


async def _update(crud, model: str, where: Dict[str, Any], data: Dict[str, Any]) -> None:
    with as_system():
        await crud.update(model, where, data)


async def find_customer(crud, service: str, user_id: Any, gateway_customer_id: str = "") -> Optional[Dict[str, Any]]:
    """gateway_customer_id finds a row saved with per_gateway_customer=True."""
    key = _customer_key(service, user_id, gateway_customer_id)
    return await _first(crud, "payment_customers", {"customer_key": key})


async def find_customer_by_gateway_id(crud, service: str, gateway_customer_id: str) -> Optional[Dict[str, Any]]:
    return await _first(
        crud, "payment_customers", {"payment_service": service, "gateway_customer_id": gateway_customer_id}
    )


async def save_customer(
    crud, service: str, user_id: Any, gateway_customer_id: str, email: str = "",
    meta: Optional[Dict[str, Any]] = None, per_gateway_customer: bool = False,
) -> Dict[str, Any]:
    """Create the customer row, or merge email/meta into the existing one.

    A changed non-empty gateway_customer_id replaces the stored one -- the latest id
    is what new webhooks will report. Existing payment_methods rows keep their own
    gateway_customer_id, so charging a token saved under the old id is unaffected.

    per_gateway_customer=True keeps one row per (user, gateway customer id) instead,
    for a gateway that can resolve a later setup to a different customer id while an
    earlier setup is still open (Razorpay's registration link takes no customer_id
    on input): the earlier id keeps its row, so its webhook still finds the user.
    """
    scope = gateway_customer_id if per_gateway_customer else ""
    existing = await find_customer(crud, service, user_id, gateway_customer_id=scope)
    if existing:
        merged = {**(existing.get("meta") or {}), **(meta or {})}
        data: Dict[str, Any] = {"meta": merged}
        if email:
            data["email"] = email
        if gateway_customer_id and gateway_customer_id != existing.get("gateway_customer_id"):
            data["gateway_customer_id"] = gateway_customer_id
        await _update(crud, "payment_customers", {"id": existing["id"]}, data)
        return {**existing, **data}
    data = {
        "customer_key": _customer_key(service, user_id, scope),
        "user_id": user_id,
        "payment_service": service,
        "gateway_customer_id": gateway_customer_id,
        "email": email,
        "meta": meta or {},
    }
    result = await _create(crud, "payment_customers", data)
    return {**data, "id": (result.get("data") or {}).get("id")}


async def save_method(
    crud, service: str, user_id: Any, gateway_method_id: str, *,
    gateway_customer_id: str = "", method_type: str = "card", brand: str = "", last4: str = "",
    exp_month: Optional[int] = None, exp_year: Optional[int] = None,
    consent: Optional[Dict[str, Any]] = None, meta: Optional[Dict[str, Any]] = None,
    status: str = METHOD_ACTIVE,
) -> Tuple[Dict[str, Any], bool]:
    """Record a saved method and return (row, created).

    A repeat for the same gateway method (a redelivered webhook, or a save that both
    the request and the webhook report) only refreshes the display fields and
    returns created=False -- for a PENDING row saved PENDING again too, so a
    redelivery before the gateway confirms it does not re-run the create/reactivate
    path. A PENDING row saved ACTIVE is promoted as activate_method does, and a
    REVOKED row saved again is reactivated (both return created=True). status=PENDING is for a method awaiting a separate
    gateway confirmation (e.g. Razorpay's e-mandate/NACH/UPI tokens, confirmed only
    once activate_method is called) -- it is never made the default, and the user's
    first *active* method becomes the default, as before.

    Raises MethodOwnedByAnotherUser (409), writing nothing, when the gateway method is
    saved ACTIVE or PENDING for another user: refreshing that row would hand one
    user's card to the other with the wrong consent. A REVOKED row of another user
    gives nobody charge authority, so it is taken over: it becomes this user's, with
    this user's consent and meta, as a reactivation does.
    """
    key = _method_key(service, gateway_method_id)
    display = {"brand": brand, "last4": last4, "exp_month": exp_month, "exp_year": exp_year}
    existing = await _first(crud, "payment_methods", {"method_key": key})
    if existing and str(existing.get("user_id")) != str(user_id):
        if existing.get("status") != METHOD_REVOKED:
            raise MethodOwnedByAnotherUser(existing)
        # Taken over below as a reactivation; the new owner goes in the same write.
        existing = {**existing, "user_id": user_id}
    if existing and existing.get("status") == METHOD_PENDING and status == METHOD_ACTIVE:
        # The gateway now reports it usable: promote it the way activate_method does.
        await _update(crud, "payment_methods", {"id": existing["id"]}, display)
        activated = await activate_method(crud, service, gateway_method_id)
        return {**existing, **display, **(activated or {})}, True
    if existing and existing.get("status") in (METHOD_ACTIVE, METHOD_PENDING):
        await _update(crud, "payment_methods", {"id": existing["id"]}, display)
        return {**existing, **display}, False
    is_default = False
    if status == METHOD_ACTIVE:
        has_default = await _first(
            crud, "payment_methods", {"user_id": user_id, "status": METHOD_ACTIVE, "is_default": True}
        )
        is_default = not has_default
    fields = {**display, "status": status, "is_default": is_default}
    if existing:
        # Reactivating a REVOKED row: store the caller's fresh values, same as a new row.
        reactivated = {
            **fields,
            "user_id": existing["user_id"],
            "gateway_customer_id": gateway_customer_id,
            "method_type": method_type,
            "consent": consent or {},
            "meta": meta or {},
        }
        await _update(crud, "payment_methods", {"id": existing["id"]}, reactivated)
        return {**existing, **reactivated}, True
    data = {
        "method_key": key,
        "user_id": user_id,
        "payment_service": service,
        "gateway_customer_id": gateway_customer_id,
        "gateway_method_id": gateway_method_id,
        "method_type": method_type,
        "consent": consent or {},
        "meta": meta or {},
        **fields,
    }
    result = await _create(crud, "payment_methods", data)
    return {**data, "id": (result.get("data") or {}).get("id")}, True


async def update_method_display(crud, service: str, gateway_method_id: str, display: Dict[str, Any]) -> None:
    await _update(crud, "payment_methods", {"method_key": _method_key(service, gateway_method_id)}, display)


async def activate_method(crud, service: str, gateway_method_id: str) -> Optional[Dict[str, Any]]:
    """Turn a PENDING method ACTIVE once the gateway confirms it (e.g. Razorpay's
    token.confirmed for an e-mandate/NACH/UPI token). Becomes the default when the
    user has no active default yet. Returns the updated row, or None when the
    method is unknown or not PENDING (already active, revoked, or a repeat
    delivery of the confirmation)."""
    row = await _first(crud, "payment_methods", {"method_key": _method_key(service, gateway_method_id)})
    if not row or row.get("status") != METHOD_PENDING:
        return None
    has_default = await _first(
        crud, "payment_methods", {"user_id": row["user_id"], "status": METHOD_ACTIVE, "is_default": True}
    )
    fields = {"status": METHOD_ACTIVE, "is_default": not has_default}
    await _update(crud, "payment_methods", {"id": row["id"]}, fields)
    return {**row, **fields}


async def revoke_method(crud, service: str, gateway_method_id: str) -> Optional[Dict[str, Any]]:
    """Mark a method REVOKED. Returns the row when it was active or pending, None
    when it was unknown or already revoked (so a repeat reports nothing).

    Revoking the default promotes the user's newest other ACTIVE method (on any
    provider), so a charge without payment_method_id still has something to use."""
    row = await _first(crud, "payment_methods", {"method_key": _method_key(service, gateway_method_id)})
    if not row or row.get("status") not in (METHOD_ACTIVE, METHOD_PENDING):
        return None
    await _update(crud, "payment_methods", {"id": row["id"]}, {"status": METHOD_REVOKED, "is_default": False})
    if row.get("is_default"):
        await _promote_newest_active(crud, row["user_id"])
    return row


async def _promote_newest_active(crud, user_id: Any) -> None:
    newest = await _first(
        crud, "payment_methods", {"user_id": user_id, "status": METHOD_ACTIVE}, order_by="-created_at"
    )
    if newest:
        await _update(crud, "payment_methods", {"id": newest["id"]}, {"is_default": True})


async def get_method(crud, method_id: Any) -> Optional[Dict[str, Any]]:
    return await _first(crud, "payment_methods", {"id": method_id})


async def find_method(crud, service: str, gateway_method_id: str) -> Optional[Dict[str, Any]]:
    return await _first(crud, "payment_methods", {"method_key": _method_key(service, gateway_method_id)})


async def default_method(crud, user_id: Any) -> Optional[Dict[str, Any]]:
    return await _first(crud, "payment_methods", {"user_id": user_id, "status": METHOD_ACTIVE, "is_default": True})


async def list_methods(crud, user_id: Any) -> List[Dict[str, Any]]:
    return await _fetch(crud, "payment_methods", {
        "user_id": user_id, "status": METHOD_ACTIVE,
    }, order_by="-created_at", limit=LIST_LIMIT)


async def set_default(crud, row: Dict[str, Any]) -> None:
    await _update(crud, "payment_methods", {"user_id": row["user_id"], "is_default": True}, {"is_default": False})
    await _update(crud, "payment_methods", {"id": row["id"]}, {"is_default": True})


async def set_default_by_gateway_id(crud, service: str, gateway_method_id: str) -> None:
    row = await _first(crud, "payment_methods", {"method_key": _method_key(service, gateway_method_id)})
    if row and row.get("status") == METHOD_ACTIVE:
        await set_default(crud, row)
