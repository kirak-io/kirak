"""
6. Payments - Payment Gateway Integration

Demonstrates Kirak's payment module:
- Initiating Stripe / Razorpay / Square checkouts
- Handling webhooks via kirak hooks (no manual event routing)
- Querying transaction history
- Issuing refunds through the payment gateway

Prerequisites:
    Stripe and Stripe Connect need no extra: they call Stripe's REST API over kirak.core.http.
    pip install "kirak[payments-razorpay]" # Razorpay
    pip install "kirak[payments-square]"   # Square
    Configure KIRAK_PAYMENT_* env vars (see .env.example)

kirak.json (required for this example):
    {
      "modules": ["payments"],
      "payments": {
        "default_provider": "stripe",
        "providers": {
          "stripe":   {"type": "stripe"},
          "razorpay": {"type": "razorpay"},
          "square":   {"type": "square", "location_id": "...", "environment": "sandbox"}
        }
      }
    }

Pass "provider" in a call to use a non-default instance, e.g. "razorpay".
Secrets are read from KIRAK_PAYMENT_<INSTANCE>_<FIELD>.
"""

from fastapi import HTTPException, Request
from kirak import create_kirak_app
from kirak.core.context import reset_user_context, set_request_context, set_user_context
from kirak.core.exceptions import KirakException
import logging
from typing import Optional

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ==================== Hooks ====================
#
# Kirak's payment providers verify webhook signatures, update the DB, and
# fire the right hook automatically.  Register your business logic here --
# don't parse raw event types in the route handler.

def register_payment_hooks(kirak):
    """Called by on_kirak_ready before routers mount."""

    @kirak.payments.hook("after_webhook")
    async def on_payment_event(result):
        event = result["data"].get("event")

        if event == "payment_completed":
            logger.info(f"Payment completed: transaction={result['data'].get('transaction_id')}")
            # Send confirmation email, provision access, etc.
        elif event == "payment_failed":
            logger.warning(f"Payment failed: {result}")
            # Notify user, retry logic, etc.
        elif event == "subscription_renewed":
            user_id = result["data"].get("user_id")
            logger.info(f"Subscription renewed for user {user_id}")
            # Extend access, send receipt, etc.
        elif event == "subscription_cancelled":
            user_id = result["data"].get("user_id")
            logger.info(f"Subscription cancelled for user {user_id}")
            # Downgrade to free plan, notify user, etc.
        elif event == "refund_completed":
            logger.info(f"Refund processed: {result['data'].get('refund_id')}")

        return result


app = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=register_payment_hooks,
)


# ==================== Initiate Payments ====================

@app.post("/api/payments/create-checkout")
async def create_checkout_session(
    request: Request,
    user_id: str,
    amount: float,
    currency: str = "USD",
    provider: Optional[str] = None,   # omitted -> default_provider from kirak.json
):
    """
    Create a payment checkout session.

    Every provider (Stripe, Razorpay, Square, PayPal, Paddle, Paystack, ...) saves a pending transaction record
    internally -- do NOT duplicate it with kirak.create("transactions", ...).

    Example: POST /api/payments/create-checkout?user_id=0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a&amount=29.99
    """
    kirak = app.get_kirak()
    set_request_context(request)   # required so initiate_payment can identify the caller

    user = await kirak.fetch("users", {"id": user_id}, select="id,email,first_name,last_name")
    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")
    user_data = user["data"][0]

    try:
        result = await kirak.payments.initiate_payment({
            "user_id": user_id,
            "amount": int(amount * 100),           # minor units: cents (USD) or paise (INR)
            "currency": currency,
            "name": f"Order -- {user_data['first_name']} {user_data['last_name']}",
            "type": "one_time",                    # "one_time" | "subscription"
            "provider": provider,
            "payment_email": user_data["email"],
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Providers return "url" (checkout redirect) and "transaction_id" (our DB record)
    return {
        "success": True,
        "checkout_url": result["data"].get("url"),
        "session_id": result["data"].get("session_id"),
        "transaction_id": result["data"].get("transaction_id"),
    }


# ==================== Webhook Handling ====================

@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    """
    Stripe sends events here.  Kirak verifies the signature and dispatches
    the appropriate hook automatically.  Your business logic lives in hooks
    (see register_payment_hooks above), not here.

    Configure: KIRAK_PAYMENT_STRIPE_WEBHOOK_SECRET=whsec_...
    """
    kirak = app.get_kirak()
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")

    result = await kirak.payments.handle_webhook({
        "service": "stripe",
        "payload": payload,
        "signature": signature,
    })
    return result


@app.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request):
    """
    Handle Razorpay webhooks.

    Configure: KIRAK_PAYMENT_RAZORPAY_WEBHOOK_SECRET=...
    """
    kirak = app.get_kirak()
    payload = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")

    result = await kirak.payments.handle_webhook({
        "service": "razorpay",
        "payload": payload,
        "signature": signature,
    })
    return result


# ==================== Transaction Management ====================

@app.get("/api/users/{user_id}/transactions")
async def get_user_transactions(user_id: str, status: str = None, limit: int = 50):
    """Get a user's transaction history."""
    kirak = app.get_kirak()

    filters = {"user_id": user_id}
    if status:
        filters["payment_status"] = status

    return await kirak.fetch("transactions", filters, limit=limit, order_by="-created_at")


@app.get("/api/transactions/{transaction_id}")
async def get_transaction_details(transaction_id: str):
    """Get detailed transaction information."""
    kirak = app.get_kirak()

    result = await kirak.fetch("transactions", {"transaction_id": transaction_id})
    if not result["data"]:
        raise HTTPException(status_code=404, detail="Transaction not found")

    return result["data"][0]


# ==================== Subscriptions ====================

@app.post("/api/subscriptions/create")
async def create_subscription(
    request: Request,
    user_id: str,
    subscription_plan_id: str,   # Stripe Price ID or Razorpay Plan ID
    amount: float,
    provider: Optional[str] = None,   # omitted -> default_provider from kirak.json
):
    """
    Create a subscription checkout session.

    The provider saves the transaction and subscription records internally --
    do NOT duplicate them with kirak.create().

    Webhooks (invoice.payment_succeeded / subscription.charged) fire
    after_webhook with event="subscription_renewed", which you can hook for
    access provisioning.
    """
    kirak = app.get_kirak()
    set_request_context(request)   # required so initiate_payment can identify the caller

    user = await kirak.fetch("users", {"id": user_id}, select="email,first_name,last_name")
    if not user["data"]:
        raise HTTPException(status_code=404, detail="User not found")
    user_data = user["data"][0]

    try:
        result = await kirak.payments.initiate_payment({
            "user_id": user_id,
            "amount": int(amount * 100),
            "currency": "USD",
            "name": "Monthly Subscription",
            "type": "subscription",
            "subscription_plan_id": subscription_plan_id,
            "provider": provider,
            "payment_email": user_data["email"],
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return {
        "success": True,
        "checkout_url": result["data"].get("url"),
        "transaction_id": result["data"].get("transaction_id"),
    }


# ==================== Refunds ====================

@app.post("/api/transactions/{transaction_id}/refund")
async def refund_transaction(
    request: Request,
    transaction_id: str,
    amount: float = None,
    provider: Optional[str] = None,   # omitted -> default_provider from kirak.json
):
    """
    Issue a refund through the payment gateway.

    `transaction_id` is the gateway's payment reference stored in the
    transactions.transaction_id column by the webhook handler.

    refund_payment is admin/system only -- the caller identified by
    `request` must carry an admin (or system) role.
    """
    kirak = app.get_kirak()
    set_request_context(request)   # required so refund_payment can identify the caller

    txn = await kirak.fetch("transactions", {"transaction_id": transaction_id})
    if not txn["data"]:
        raise HTTPException(status_code=404, detail="Transaction not found")

    txn_data = txn["data"][0]
    if txn_data["payment_status"] != "completed":
        raise HTTPException(
            status_code=400,
            detail="Only completed transactions can be refunded",
        )

    refund_params = {
        "payment_id": transaction_id,
        "provider": provider,
    }
    if amount is not None:
        refund_params["amount"] = int(amount * 100)

    try:
        result = await kirak.payments.refund_payment(refund_params)
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return result


# ==================== Analytics ====================

REVENUE_BY_PROVIDER = """
query {
  transactions_aggregate(payment_status: "completed", groupBy: "payment_service") {
    payment_service
    count
    sum { amount net_amount }
  }
}
"""


@app.get("/api/analytics/revenue")
async def revenue_analytics(request: Request):
    """Completed revenue per payment provider. Admins only."""
    kirak = app.get_kirak()
    caller = (await kirak.auth.get_current_user({"request": request})).get("data") or {}
    if caller.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admins only")

    # Run as the caller, so the access rules of the payment models apply
    token = set_user_context(caller)
    try:
        result = await kirak.graphql({"query": REVENUE_BY_PROVIDER})
        recent = await kirak.fetch("transactions", {"payment_status": "completed"}, limit=10, order_by="-created_at")
    finally:
        reset_user_context(token)

    by_provider = (result.get("data") or {}).get("transactions_aggregate") or []
    return {
        "total_revenue": sum(row["sum_amount"] for row in by_provider),
        "by_payment_service": by_provider,
        "recent_transactions": recent["data"],
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting Payments Example...")
    print("Docs: http://localhost:8000/docs")
    print("Webhook URLs:")
    print("  Stripe:   http://localhost:8000/webhooks/stripe")
    print("  Razorpay: http://localhost:8000/webhooks/razorpay")
    print("")
    print("Required env vars (set the ones for your chosen provider):")
    print("  Stripe:")
    print("    KIRAK_PAYMENT_STRIPE_SECRET_KEY=sk_test_...")
    print("    KIRAK_PAYMENT_STRIPE_WEBHOOK_SECRET=whsec_...")
    print("  Razorpay:")
    print("    KIRAK_PAYMENT_RAZORPAY_KEY_ID=rzp_test_...")
    print("    KIRAK_PAYMENT_RAZORPAY_KEY_SECRET=...")
    print("  Square:")
    print("    KIRAK_PAYMENT_SQUARE_ACCESS_TOKEN=...")
    print("    (location_id and environment go in kirak.json)")

    uvicorn.run("payments:app", host="0.0.0.0", port=8000, reload=True)
