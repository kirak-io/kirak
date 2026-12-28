# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Generic capability dispatch: subscription lifecycle, pause, and disputes.

Each operation isinstance()-checks the resolved provider against the relevant mixin
from providers/capabilities.py and raises a uniform NOT_SUPPORTED (501) when the
provider hasn't opted in -- the same pattern PaymentProvider.get_billing_portal's
default already uses.
"""

from typing import Any, Awaitable, Callable, Dict, Optional

from kirak.core.context import user_context
from kirak.core.exceptions import KirakException

from ._authorize import authorize, is_privileged, require_identity
from ._errors import unexpected_error
from ..providers.capabilities import (
    SupportsCancelSubscription, SupportsDisputeEvidence, SupportsDisputeRead, SupportsPause,
    SupportsUpdateSubscription,
)


async def _subscription_owner(payments, current_user, subscription_id: Optional[str], instance_name: str) -> Optional[Any]:
    """The user_id on the provider instance's subscriptions row with this subscription_id, or
    None. Scoped to the instance that will act on it: another instance's row with the same id
    says nothing about who owns this subscription.

    Read as the caller: a user may read their own subscriptions (row rule), so another user's
    row is not found and the caller is refused (fails closed), as for a missing row.
    """
    if not subscription_id:
        return None
    with user_context(current_user):
        result = await payments._kirak.fetch("subscriptions", {
            "subscription_id": subscription_id,
            "payment_service": instance_name,
        }, limit=1)
    rows = result.get("data") or []
    return rows[0]["user_id"] if rows else None


async def _authorize_subscription(payments, current_user, subscription_id: Optional[str], provider: Any) -> None:
    if not is_privileged(current_user):
        owner_id = await _subscription_owner(payments, current_user, subscription_id, provider.instance_name)
        authorize(payments, current_user, owner_id)


def _not_supported(provider: Any, capability: str) -> KirakException:
    return KirakException(
        f"{provider.__class__.__name__} does not support {capability}",
        code="NOT_SUPPORTED",
        status_code=501,
    )


def _check_subscriptions_supported(provider: Any, params: Dict[str, Any]) -> None:
    """Raise NOT_SUPPORTED (501) for type="subscription" against a provider whose
    checkout cannot start one (PaymentProvider.SUPPORTS_SUBSCRIPTIONS is False).
    Shared by initiate_payment and connect_checkout, the two callers of a provider's
    initiate_payment."""
    if params.get("type") == "subscription" and not getattr(provider, "SUPPORTS_SUBSCRIPTIONS", True):
        raise _not_supported(provider, "subscriptions")


async def _run(payments, label: str, code: str, call: Callable[[], Awaitable[Dict[str, Any]]]) -> Dict[str, Any]:
    try:
        return await call()
    except KirakException:
        raise
    except Exception as e:
        raise unexpected_error(payments, code, label, e)


async def _list_providers(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    """Each configured instance's name, type and capabilities, for any identified caller:
    instance names and what they can do are not for anonymous visitors."""
    require_identity(payments, current_user)
    return payments.list_provider_capabilities()


async def _cancel_subscription(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Cancellation parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("subscription_id"):
        raise KirakException("subscription_id is required", code="MISSING_SUBSCRIPTION_ID", status_code=400)
    provider = payments._get_provider(params.get("provider"))
    await _authorize_subscription(payments, current_user, params.get("subscription_id"), provider)
    if not isinstance(provider, SupportsCancelSubscription):
        raise _not_supported(provider, "subscription cancellation")
    return await _run(payments, "cancel_subscription", "SUBSCRIPTION_ERROR", lambda: provider.cancel_subscription(params))


async def _update_subscription(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Update parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("subscription_id"):
        raise KirakException("subscription_id is required", code="MISSING_SUBSCRIPTION_ID", status_code=400)
    provider = payments._get_provider(params.get("provider"))
    await _authorize_subscription(payments, current_user, params.get("subscription_id"), provider)
    if not isinstance(provider, SupportsUpdateSubscription):
        raise _not_supported(provider, "subscription changes")
    return await _run(payments, "update_subscription", "SUBSCRIPTION_ERROR", lambda: provider.update_subscription(params))


async def _pause_subscription(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Pause parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("subscription_id"):
        raise KirakException("subscription_id is required", code="MISSING_SUBSCRIPTION_ID", status_code=400)
    provider = payments._get_provider(params.get("provider"))
    await _authorize_subscription(payments, current_user, params.get("subscription_id"), provider)
    if not isinstance(provider, SupportsPause):
        raise _not_supported(provider, "pausing a subscription")
    return await _run(payments, "pause_subscription", "SUBSCRIPTION_ERROR", lambda: provider.pause_subscription(params))


async def _resume_subscription(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Resume parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("subscription_id"):
        raise KirakException("subscription_id is required", code="MISSING_SUBSCRIPTION_ID", status_code=400)
    provider = payments._get_provider(params.get("provider"))
    await _authorize_subscription(payments, current_user, params.get("subscription_id"), provider)
    if not isinstance(provider, SupportsPause):
        raise _not_supported(provider, "resuming a subscription")
    return await _run(payments, "resume_subscription", "SUBSCRIPTION_ERROR", lambda: provider.resume_subscription(params))


async def _get_dispute(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Dispute parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("dispute_id"):
        raise KirakException("dispute_id is required", code="MISSING_DISPUTE_ID", status_code=400)
    authorize(payments, current_user, None)
    provider = payments._get_provider(params.get("provider"))
    if not isinstance(provider, SupportsDisputeRead):
        raise _not_supported(provider, "disputes")
    return _with_dispute_status(
        provider, await _run(payments, "get_dispute", "DISPUTE_ERROR", lambda: provider.get_dispute(params)),
    )


async def _submit_dispute_evidence(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Dispute evidence parameters are required", code="MISSING_PARAMS", status_code=400)
    if not params.get("dispute_id"):
        raise KirakException("dispute_id is required", code="MISSING_DISPUTE_ID", status_code=400)
    authorize(payments, current_user, None)
    provider = payments._get_provider(params.get("provider"))
    if not isinstance(provider, SupportsDisputeEvidence):
        raise _not_supported(provider, "disputes")
    return _with_dispute_status(provider, await _run(
        payments, "submit_dispute_evidence", "DISPUTE_ERROR", lambda: provider.submit_dispute_evidence(params)
    ))


def _with_dispute_status(provider: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    """data["status"] in Kirak's dispute statuses on every provider; the gateway's kept as gateway_status."""
    data = result.get("data")
    if isinstance(data, dict) and data.get("status") is not None:
        data["gateway_status"] = data["status"]
        data["status"] = provider._dispute_status(data["status"])
    return result
