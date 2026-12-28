# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from ..core.context import set_request_context
from ..core.route_operation import route_operation
from .utils.webhook_params import get_webhook_params


_PAYMENT_COST_RATE = 20  # req/min per IP for initiate and checkout; cost control


async def _check_payment_cost_rate_limit(request: Request, operation: str) -> tuple:
    from ..core.utils import crud_rate_limit
    ip = crud_rate_limit.request_client_ip(request)
    db = None
    try:
        db = request.app.state.db
    except Exception:
        pass
    return await crud_rate_limit.enforce_rate_limit(f"payments:{operation}:ip:{ip}", _PAYMENT_COST_RATE, 60, db=db)


def get_router(payments):
    """Thin HTTP layer: each route hands its payload to the Payments operation, which
    runs through dispatch and authorizes the caller (see operations/_authorize.py)."""
    router = APIRouter()  # prefix added by kirak_instance.py mount_routers()

    @router.post("/initiate", openapi_extra=route_operation("payments.initiate_payment"))
    async def initiate_payment(request: Request, payload: dict = Body(...)):
        rl_response, _ = await _check_payment_cost_rate_limit(request, "initiate")
        if rl_response is not None:
            return rl_response
        set_request_context(request)
        return JSONResponse(await payments.initiate_payment(payload))

    @router.get("/providers", openapi_extra=route_operation("payments.list_providers"))
    async def list_providers(request: Request):
        """List each configured instance's name, type, and capabilities (signed-in callers)."""
        set_request_context(request)
        return JSONResponse(await payments.list_providers({}))

    @router.post("/webhook/{service}", openapi_extra=route_operation("payments.webhook"))
    async def handle_webhook(service: str, request: Request):
        set_request_context(request)
        provider = payments._get_provider(service)
        params = await get_webhook_params(service, request, provider.WEBHOOK_SIGNATURE_HEADER)
        return JSONResponse(await payments.handle_webhook(params))

    # ------------------------------------------------------------------
    # Saved payment methods (charge_off_session has no route: it is merchant-initiated)
    # ------------------------------------------------------------------

    @router.post("/methods/setup", openapi_extra=route_operation("payments.setup_payment_method"))
    async def setup_payment_method(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        return JSONResponse(await payments.setup_payment_method(payload))

    @router.post("/methods", openapi_extra=route_operation("payments.attach_payment_method"))
    async def attach_payment_method(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        return JSONResponse(await payments.attach_payment_method(payload))

    @router.get("/methods", openapi_extra=route_operation("payments.list_payment_methods"))
    async def list_payment_methods(request: Request, user_id: str):
        set_request_context(request)
        return JSONResponse(await payments.list_payment_methods({"user_id": user_id}))

    @router.delete("/methods/{payment_method_id}", openapi_extra=route_operation("payments.detach_payment_method"))
    async def detach_payment_method(payment_method_id: str, request: Request):
        set_request_context(request)
        return JSONResponse(await payments.detach_payment_method({"payment_method_id": payment_method_id}))

    @router.post("/methods/{payment_method_id}/default", openapi_extra=route_operation("payments.set_default_payment_method"))
    async def set_default_payment_method(payment_method_id: str, request: Request):
        set_request_context(request)
        return JSONResponse(await payments.set_default_payment_method({"payment_method_id": payment_method_id}))

    # ------------------------------------------------------------------
    # Stripe Connect routes
    # ------------------------------------------------------------------

    @router.post("/connect/onboard", openapi_extra=route_operation("payments.onboard_merchant"))
    async def connect_onboard(request: Request, payload: dict = Body(...)):
        """
        Create an Express connected account for a merchant and return the
        Stripe-hosted onboarding URL.

        Note: platform_fee_percent is ignored unless the caller is admin/system --
        a merchant can never set their own platform fee via self-onboarding;
        use PUT /connect/merchant-fee (also admin/system-only) instead.
        """
        set_request_context(request)
        return JSONResponse(await payments.onboard_merchant(payload))

    @router.post("/connect/onboard/refresh", openapi_extra=route_operation("payments.create_onboarding_link"))
    async def connect_onboard_refresh(request: Request, payload: dict = Body(...)):
        """
        Regenerate an expired onboarding link.

        Give user_id or stripe_account_id.
        Note: passing stripe_account_id is admin/system-only, even if
        user_id is also given -- it can target any connected account,
        bypassing user_id ownership. Self-service callers must omit it.
        """
        set_request_context(request)
        return JSONResponse(await payments.create_onboarding_link(payload))

    @router.get("/connect/account-status", openapi_extra=route_operation("payments.get_merchant_status"))
    async def connect_account_status(request: Request, user_id: str = None, stripe_account_id: str = None):
        """
        Fetch live account status from Stripe and sync to DB.
        Prefer the account.updated webhook for real-time updates; use this for
        the post-onboarding return page.

        Query params: user_id or stripe_account_id
        Note: passing stripe_account_id is admin/system-only, even if
        user_id is also given -- see connect/onboard/refresh for why.
        """
        set_request_context(request)
        return JSONResponse(
            await payments.get_merchant_status({"user_id": user_id, "stripe_account_id": stripe_account_id})
        )

    @router.post("/connect/checkout", openapi_extra=route_operation("payments.connect_checkout"))
    async def connect_checkout(request: Request, payload: dict = Body(...)):
        """
        Create a Stripe Checkout session on behalf of a connected account.
        The merchant's platform_fee_percent is applied automatically from DB.
        """
        rl_response, _ = await _check_payment_cost_rate_limit(request, "checkout")
        if rl_response is not None:
            return rl_response
        set_request_context(request)
        return JSONResponse(await payments.connect_checkout(payload))

    @router.put("/connect/merchant-fee", openapi_extra=route_operation("payments.update_merchant_fee"))
    async def update_merchant_fee(request: Request, payload: dict = Body(...)):
        """
        Set a merchant's platform fee rate: {"user_id", "platform_fee_percent"}.
        For example from an after_webhook hook when the event is subscription_renewed
        or subscription_cancelled.

        Admin/system only -- a merchant must never be able to set their own fee.
        """
        set_request_context(request)
        return JSONResponse(await payments.update_merchant_fee(payload))

    return router
