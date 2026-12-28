# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe Connect operations."""

from typing import Any, Awaitable, Callable, Dict, Optional

from kirak.core.exceptions import KirakException

from ..utils.validators import validate_payment_params
from ._authorize import authorize, authorize_checkout, is_limited_caller
from ._errors import unexpected_error
from .initiate_payment import initiate_once
from .capabilities import _check_subscriptions_supported


async def _run(payments, label: str, call: Callable[[], Awaitable[Dict[str, Any]]]) -> Dict[str, Any]:
    try:
        return await call()
    except KirakException:
        raise
    except Exception as e:
        raise unexpected_error(payments, "CONNECT_ERROR", label, e)


async def _onboard_merchant(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Onboarding parameters are required", code="MISSING_PARAMS", status_code=400)
    authorize(payments, current_user, params.get("user_id"))
    # A merchant must never set their own platform fee by self-onboarding.
    if is_limited_caller(payments, current_user) and "platform_fee_percent" in params:
        params = {k: v for k, v in params.items() if k != "platform_fee_percent"}
    return await _run(
        payments, "onboard_merchant",
        lambda: payments._get_connect_provider(params).create_merchant_account(params),
    )


async def _create_onboarding_link(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("user_id or stripe_account_id is required", code="MISSING_PARAMS", status_code=400)
    # stripe_account_id can name ANY connected account, so it makes the call admin/system only.
    authorize(payments, current_user, None if params.get("stripe_account_id") else params.get("user_id"))
    return await _run(
        payments, "create_onboarding_link",
        lambda: payments._get_connect_provider(params).create_onboarding_link(params),
    )


async def _get_merchant_status(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("user_id or stripe_account_id is required", code="MISSING_PARAMS", status_code=400)
    authorize(payments, current_user, None if params.get("stripe_account_id") else params.get("user_id"))
    return await _run(
        payments, "get_merchant_status",
        lambda: payments._get_connect_provider(params).get_account_status(params),
    )


async def _connect_checkout(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("Checkout parameters are required", code="MISSING_PARAMS", status_code=400)
    authorize_checkout(payments, current_user, params.get("user_id"))
    validation = await validate_payment_params(params, logger=payments._logger)
    if not validation["success"]:
        raise KirakException(
            validation["error"], code="INVALID_PARAMS",
            status_code=validation.get("status_code", 400),
        )
    provider = payments._get_connect_provider(params)
    _check_subscriptions_supported(provider, params)
    return await _run(
        payments, "connect_checkout",
        lambda: initiate_once(payments, params, provider, lambda: provider.initiate_payment(params)),
    )


async def _update_merchant_fee(
    payments, model_name: str, params: Optional[Dict[str, Any]], current_user: Any = None
) -> Dict[str, Any]:
    if not params:
        raise KirakException("user_id and platform_fee_percent are required", code="MISSING_PARAMS", status_code=400)
    authorize(payments, current_user, None)
    return await _run(
        payments, "update_merchant_fee",
        lambda: payments._get_connect_provider(params).update_merchant_fee(params),
    )
