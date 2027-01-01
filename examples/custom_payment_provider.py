"""
12. Custom Payment Provider -- Extending the Payments Module

This example shows how to add support for a new payment gateway without
modifying Kirak's source code. It is the recommended starting point for
open-source contributors who want to build and test a provider locally
before submitting a PR to the Kirak team.

Architecture overview
---------------------
Every built-in gateway (Stripe, Razorpay, Square, PayPal, Paddle, Paystack,
Flutterwave, Mercado Pago, Xendit, Airwallex, Omise, Telr) is a class that subclasses
PaymentProvider and implements four abstract methods:

    initiate_payment   -- start a checkout session
    verify_payment     -- look up a payment's status
    refund_payment     -- issue a refund
    handle_webhook     -- verify signature and return normalised event

Three CRUD helpers are inherited and must be used for all database writes so
that kirak hooks fire correctly:

    _kirak_create(model, data)
    _kirak_update(model, where, data)
    _kirak_fetch(model, params)   -> returns the data list directly

A provider declares four class attributes:

    TYPE_NAME                 the "type" used in kirak.json
    SECRET_FIELDS             config fields read from env vars (never kirak.json)
    EVENT_MAP                 gateway event name -> neutral kirak event name
    WEBHOOK_SIGNATURE_HEADER  request header carrying the webhook signature

The provider class is registered at startup with kirak.payments.register_provider()
inside on_kirak_ready, which runs after Kirak is initialised but before routers
are mounted. kirak.json then names an instance of it:

    {
      "modules": ["payments"],
      "payments": {
        "default_provider": "acmepay",
        "providers": {
          "acmepay": {"type": "acmepay"}
        }
      }
    }

Secrets come from KIRAK_PAYMENT_<INSTANCE>_<FIELD>, so for the instance above:

    KIRAK_PAYMENT_ACMEPAY_API_KEY
    KIRAK_PAYMENT_ACMEPAY_WEBHOOK_SECRET

The generic webhook route POST /payments/webhook/{instance} handles any provider
with no extra routing code. Callers can pick a different configured instance per
call with "provider" in the payload; omitting it uses default_provider.

When your provider works locally you can publish it as a pip package with an
entry point in the "kirak.payments_providers" group, or contribute it to
Kirak itself. See docs/modules/payments.md, "Adding a Custom Payment Provider".

Prerequisites:
    pip install "kirak[all-payments]"  # or pick the specific gateway you need
"""

import hmac
import hashlib
import json
import logging
from typing import Any

from kirak.core.exceptions import KirakException
from kirak.core.error_response import create_success_response
from kirak.payments.providers.base import PaymentProvider

logging.basicConfig(level=logging.INFO)


# ==============================================================================
# Part 1 -- The provider
#
# Replace "AcmePay" and every sdk/API call below with your actual gateway.
# Keep the method signatures and return shapes exactly as shown -- the payments
# module and its hooks depend on them.
# ==============================================================================

class AcmePayProvider(PaymentProvider):
    """
    Minimal custom provider that satisfies the PaymentProvider contract.

    Config keys: api_key and webhook_secret (secrets, from env),
    success_url, cancel_url.
    """

    TYPE_NAME = "acmepay"
    SECRET_FIELDS = ("api_key", "webhook_secret")
    WEBHOOK_SIGNATURE_HEADER = "x-acmepay-signature"
    EVENT_MAP = {
        "acmepay.payment.captured": "payment_completed",
        "acmepay.payment.failed":   "payment_failed",
        "acmepay.refund.created":   "refund_completed",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("api_key")
        self.api_key        = config["api_key"]
        self.webhook_secret = config.get("webhook_secret", "")
        self.success_url    = config.get("success_url", "/payment/success")
        self.cancel_url     = config.get("cancel_url",  "/payment/cancel")
        self.logger.info("[ACMEPAY] Provider initialised")

    # ------------------------------------------------------------------
    # initiate_payment
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Save a pending transaction, then create a checkout session.

        Always persist via _kirak_create before hitting the gateway so that:
        - the record exists if the user closes the tab mid-checkout
        - after_create hooks fire (e.g. analytics, audit logs)
        """
        # 1. Persist the pending transaction through the CRUD engine
        saved = await self._kirak_create("transactions", {
            "user_id":          params["user_id"],
            "payment_status":   "pending",
            "transaction_type": params.get("type", "one_time"),
            "amount":           params["amount"],   # store minor units as-is
            "net_amount":       params["amount"],
            "payment_service":  self.instance_name,
            "quantity":         params.get("quantity", 1),
            "payment_email":    params.get("payment_email", ""),
            "currency":         params.get("currency", "USD").upper(),
            # A random reference, also sent in the gateway object's metadata: it tells this
            # database's objects from another one's on the same gateway account.
            "payment_meta":     {**(params.get("payment_meta") or {}), "kirak_ref": self._new_kirak_ref()},
            "ipn_dump":         {},
        })
        db_tid = saved.get("data", {}).get("id")

        # 2. Create session with your gateway -- replace this stub
        # session = acmepay_sdk.Session.create(
        #     api_key=self.api_key,
        #     amount=params["amount"],
        #     currency=params.get("currency", "USD"),
        #     success_url=f"{self.success_url}?tid={db_tid}",
        #     cancel_url=self.cancel_url,
        #     metadata={"db_transaction_id": str(db_tid)},
        # )
        # checkout_url = session.url

        checkout_url = f"{self.success_url}?tid={db_tid}"  # stub -- remove in real impl

        self.logger.info("[ACMEPAY] Checkout session created for transaction %s", db_tid)

        return create_success_response(data={
            "url":            checkout_url,
            "transaction_id": db_tid,
        })

    # ------------------------------------------------------------------
    # verify_payment
    # ------------------------------------------------------------------

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Look up a payment by its gateway ID and return its status."""
        payment_id = params.get("payment_id")
        if not payment_id:
            raise KirakException("payment_id is required", code="PAYMENT_ID_REQUIRED", status_code=400)

        try:
            # payment = acmepay_sdk.Payment.retrieve(payment_id, api_key=self.api_key)
            # return create_success_response(data={"status": payment.status})
            return create_success_response(data={"status": "completed"})   # stub
        except KirakException:
            raise
        except Exception as e:
            raise KirakException(str(e), code="VERIFY_PAYMENT_FAILED", status_code=400)

    # ------------------------------------------------------------------
    # refund_payment
    # ------------------------------------------------------------------

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Issue a full or partial refund."""
        payment_id = params.get("payment_id")
        if not payment_id:
            raise KirakException("payment_id is required", code="PAYMENT_ID_REQUIRED", status_code=400)

        try:
            # kwargs = {"api_key": self.api_key, "payment_id": payment_id}
            # if params.get("amount"):
            #     kwargs["amount"] = int(params["amount"])
            # refund = acmepay_sdk.Refund.create(**kwargs)
            # return create_success_response(data={"refund_id": refund.id})
            return create_success_response(data={"refund_id": "acme_ref_stub"})   # stub
        except KirakException:
            raise
        except Exception as e:
            raise KirakException(str(e), code="REFUND_PAYMENT_FAILED", status_code=400)

    # ------------------------------------------------------------------
    # handle_webhook
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Verify the webhook signature, parse the event, update DB records.

        The `event_type` key in the return value is mapped to a kirak hook name
        by this class's EVENT_MAP.

        params keys:
            payload   -- raw request body as bytes
            signature -- value from the gateway's signature header
            headers   -- full request headers dict (some gateways need these)
        """
        payload:   bytes = params.get("payload", b"")
        signature: str   = params.get("signature") or ""

        # Fail closed, like the built-in providers: an empty secret would make the HMAC
        # computable by anyone, and an unsigned delivery is the sender's error (400).
        if not self.webhook_secret:
            raise KirakException("Webhook secret not configured", code="WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500)
        if not signature:
            raise KirakException("Missing webhook signature", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)

        # Verify HMAC-SHA256 signature -- replace with your gateway's scheme
        expected = hmac.new(
            self.webhook_secret.encode(), payload, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected.encode(), signature.encode()):
            raise KirakException("Invalid signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)

        event      = json.loads(payload)
        event_type = event.get("event", "")   # e.g. "acmepay.payment.captured"
        data       = event.get("data", {})

        self.logger.debug("[ACMEPAY] Webhook received: %s", event_type)

        # Update the transaction record so DB stays in sync before hooks fire
        if event_type == "acmepay.payment.captured":
            rows = await self._kirak_fetch("transactions", {
                "transaction_id": data.get("payment_id"), "limit": 1,
            })
            if rows:
                await self._kirak_update("transactions",
                    where={"id": rows[0]["id"]},
                    data={"payment_status": "completed", "ipn_dump": data},
                )

        # event_type must be returned so Payments.handle_webhook() can look it
        # up in EVENT_MAP and report the neutral "event" in the after_webhook hook
        return create_success_response(data={"event_type": event_type})


# ==============================================================================
# Part 2 -- App setup
# ==============================================================================

from kirak import create_kirak_app


async def on_kirak_ready(kirak):
    """
    Register the custom provider type and any application hooks.

    on_kirak_ready runs after Kirak is connected to the database but before
    routers are mounted and before provider config is validated, so the type is
    known by the time kirak.json is checked.

    "acmepay" here is the provider TYPE. The instance name callers use as
    "provider" and in /payments/webhook/{instance} comes from kirak.json.
    """
    kirak.payments.register_provider("acmepay", AcmePayProvider)

    # Register application hooks exactly as you would for any built-in provider
    @kirak.payments.hook("after_webhook")
    async def on_payment_event(result):
        event = result["data"].get("event")
        if event == "payment_completed":
            logging.getLogger("acmepay").info(
                "Payment completed -- transaction_id=%s", result["data"].get("transaction_id")
            )
        elif event == "payment_failed":
            logging.getLogger("acmepay").warning("Payment failed: %s", result)
        return result


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


# ==============================================================================
# Part 3 -- Routes that exercise the provider
# ==============================================================================

from fastapi import Request
from fastapi.responses import JSONResponse

from kirak.core.context import set_request_context


@app.get("/")
async def index():
    return {
        "example": "custom_payment_provider",
        "provider": "acmepay (fictional -- replace with your gateway)",
        "endpoints": {
            "POST /api/pay":                   "Initiate a payment via the custom provider",
            "GET  /api/pay/{id}/verify":        "Verify a payment",
            "POST /api/pay/{id}/refund":        "Refund a payment",
            "POST /payments/webhook/acmepay":   "Receive acmepay webhooks (generic route)",
        },
        "hooks_registered": [
            "after_webhook",
        ],
    }


@app.post("/api/pay")
async def initiate(request: Request):
    """Initiate a payment through the custom provider."""
    kirak = app.get_kirak()
    set_request_context(request)   # required so initiate_payment can identify the caller
    body  = await request.json()
    result = await kirak.payments.initiate_payment({
        "user_id":         body.get("user_id", "1"),
        "amount":          body.get("amount", 999),    # minor units
        "currency":        body.get("currency", "USD"),
        "name":            body.get("name", "Test Payment"),
        "type":            body.get("type", "one_time"),
        "payment_email":   body.get("email", ""),
    })
    return JSONResponse(result)


@app.get("/api/pay/{payment_id}/verify")
async def verify(payment_id: str, request: Request):
    """Verify a payment by its gateway ID."""
    kirak = app.get_kirak()
    set_request_context(request)   # required so verify_payment can identify the caller
    result = await kirak.payments.verify_payment({
        "payment_id":      payment_id,
    })
    return JSONResponse(result)


@app.post("/api/pay/{payment_id}/refund")
async def refund(payment_id: str, request: Request):
    """Refund a payment (full or partial). refund_payment is admin/system only --
    the caller identified by `request` must carry an admin (or system) role."""
    kirak  = app.get_kirak()
    set_request_context(request)   # required so refund_payment can identify the caller
    body   = await request.json()
    result = await kirak.payments.refund_payment({
        "payment_id":      payment_id,
        "amount":          body.get("amount"),   # omit for full refund
    })
    return JSONResponse(result)


# The webhook endpoint is provided automatically by the payments module:
#   POST /payments/webhook/acmepay
# No extra code needed -- the generic route resolves the "acmepay" instance from
# kirak.json, reads the signature from WEBHOOK_SIGNATURE_HEADER and calls
# AcmePayProvider.handle_webhook().
#
# The calls above omit "provider", so they use default_provider. To use another
# configured instance for one call, pass it: {"provider": "backup", ...}.


# ==============================================================================
# Run
# ==============================================================================

if __name__ == "__main__":
    import uvicorn

    print("Custom Payment Provider Example")
    print("Docs:            http://localhost:8000/docs")
    print("Initiate:        POST http://localhost:8000/api/pay")
    print("Verify:          GET  http://localhost:8000/api/pay/{id}/verify")
    print("Refund:          POST http://localhost:8000/api/pay/{id}/refund")
    print("Webhook:         POST http://localhost:8000/payments/webhook/acmepay")
    print("")
    print("Required kirak.json: payments.default_provider = 'acmepay' and")
    print("  payments.providers.acmepay = {'type': 'acmepay'}")
    print("Required env vars:")
    print("  KIRAK_PAYMENT_ACMEPAY_API_KEY")
    print("  KIRAK_PAYMENT_ACMEPAY_WEBHOOK_SECRET")
    print("")

    uvicorn.run("custom_payment_provider:app", host="0.0.0.0", port=8000, reload=True)
