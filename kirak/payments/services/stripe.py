# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe payment provider."""

import calendar
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from kirak.catalog.specs import payments as _specs
from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, GatewayError
from kirak.core.provider_check import CheckResult

from ..utils.constants import DISPUTE_CLOSED, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_FAILED
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, SETTLED_STATUSES, PaymentProvider
from ..utils.constants import SUBSCRIPTION_CANCELED, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_PAUSED
from ..providers.capabilities import (
    SupportsDisputes,
    SupportsPause,
    SupportsPlanCatalog,
    SupportsSubscriptionLifecycle,
)
from . import stripe_check
from .stripe_api import (
    BALANCE_PATH,
    BILLING_PORTAL_SESSIONS_PATH,
    CHECKOUT_SESSIONS_PATH,
    CUSTOMERS_PATH,
    DISPUTES_PATH,
    PAYMENT_INTENTS_PATH,
    PRICES_PATH,
    PRODUCTS_PATH,
    REFUNDS_PATH,
    SUBSCRIPTIONS_PATH,
    StripeApi,
    verify_webhook,
)
from .stripe_methods import (
    INSTANCE_METADATA_KEY, OFF_SESSION_EVENT_MAP, OTHER_INSTANCE_RESULT, SAVE_METADATA_KEY, SAVED_METHOD_EVENT_MAP,
    SETUP_METADATA_KEY, StripeSavedMethods, consent_metadata,
)

# invoice.billing_reason of a subscription's first invoice, which checkout completion
# already records; only later invoices are renewals.
FIRST_INVOICE_REASON = "subscription_create"
DAY_INTERVALS = {"day": 1, "week": 7}
CHECKOUT_SESSION_PREFIX = "cs_"
MONTH_INTERVALS = {"month": 1, "year": 12}
# A subscription in these states can no longer be resumed.
STRIPE_ENDED_STATUSES = ("canceled", "incomplete_expired")


def _is_missing(error: GatewayError) -> bool:
    """True when Stripe's refusal means the object simply does not exist yet, so the caller
    creates it. Anything else (bad key, rate limit) must surface instead."""
    details = error.details or {}
    if details.get("status") == 404:
        return True
    body = details.get("body") or {}
    return ((body.get("error") or {}).get("code")) == "resource_missing"


def _item_terms(item: dict[str, Any]) -> dict[str, Any]:
    """A subscription item's price id and billing interval. `price` is the current field; `plan` is
    Stripe's deprecated one, still sent for a single-price subscription. Reading `plan` on its own
    makes its absence a failed webhook, which Stripe retries and then abandons, leaving the
    subscription row out of sync for good."""
    price = item.get("price") or {}
    plan = item.get("plan") or {}
    recurring = price.get("recurring") or {}
    return {
        "id": price.get("id") or plan.get("id") or "",
        "interval": recurring.get("interval") or plan.get("interval") or "",
        "interval_count": int(recurring.get("interval_count") or plan.get("interval_count") or 1),
    }


def _period_end(subscription: dict[str, Any]) -> Optional[datetime]:
    """The end of a subscription's current billing period. API 2025-03-31.basil (stripe
    12.x) moved current_period_end from the subscription onto its items; without either,
    the billing anchor plus one interval of the item's terms (calendar months and years)."""
    items = (subscription.get("items") or {}).get("data") or []
    end = subscription.get("current_period_end") or (items[0].get("current_period_end") if items else None)
    if end:
        return datetime.fromtimestamp(int(end), tz=timezone.utc)
    anchor = subscription.get("billing_cycle_anchor")
    terms = _item_terms(items[0]) if items else {}
    interval = terms.get("interval")
    if not anchor or not interval:
        return None
    start = datetime.fromtimestamp(int(anchor), tz=timezone.utc)
    count = terms["interval_count"]
    if interval in DAY_INTERVALS:
        return start + timedelta(days=DAY_INTERVALS[interval] * count)
    months = start.month - 1 + MONTH_INTERVALS.get(interval, 1) * count
    year, month = start.year + months // 12, months % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


def _invoice_subscription(invoice: dict[str, Any]) -> Optional[str]:
    """An invoice's subscription id: top level before API 2025-03-31.basil, under
    parent.subscription_details since."""
    details = (invoice.get("parent") or {}).get("subscription_details") or {}
    return invoice.get("subscription") or details.get("subscription")


class StripeProvider(PaymentProvider, StripeSavedMethods, SupportsSubscriptionLifecycle, SupportsPause,
                     SupportsDisputes, SupportsPlanCatalog):
    """
    Stripe implementation of PaymentProvider.

    Config keys: secret_key and webhook_secret (secrets, from env),
    success_url, cancel_url.

    Stripe's REST API is called directly (stripe_api.StripeApi), not through the
    stripe SDK. Each instance holds its own client, with its own key and timeout,
    so several stripe-type instances (different accounts) can run in one app.
    """

    TYPE_NAME = "stripe"
    SECRET_FIELDS = _specs.STRIPE.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "stripe-signature"
    # Kirak's statuses are Stripe's; incomplete_expired is an ended one
    SUBSCRIPTION_STATUS_MAP = {"INCOMPLETE_EXPIRED": SUBSCRIPTION_CANCELED}
    SAVES_DURING_PAYMENT = True
    # Stripe currency special cases (docs.stripe.com/currencies "Special cases",
    # confirmed 2026-09-24): ISK and UGX transitioned to zero-decimal currencies but
    # Stripe still requires them represented as 2-decimal with the decimal part "00"
    # (e.g. 5 ISK -> amount 500). HUF and TWD accept 2-decimal charge amounts and need
    # no override -- the "whole number" rule the same page documents for HUF/TWD is
    # for manual payouts, not charges.
    MAJOR_UNITS = False
    CURRENCY_EXPONENTS = {"ISK": 2, "UGX": 2}
    REFUND_STATUS_MAP = {"CANCELED": REFUND_FAILED}
    DISPUTE_STATUS_MAP = {
        "WARNING_NEEDS_RESPONSE": DISPUTE_NEEDS_RESPONSE,
        "WARNING_UNDER_REVIEW": DISPUTE_UNDER_REVIEW,
        "WARNING_CLOSED": DISPUTE_CLOSED,
        "PREVENTED": DISPUTE_CLOSED,
    }
    EVENT_MAP = {
        "checkout.session.completed": "payment_completed",
        "checkout.session.async_payment_succeeded": "payment_completed",
        "checkout.session.async_payment_failed": "payment_failed",
        "invoice.payment_failed": "payment_failed",
        "invoice.payment_succeeded": "subscription_renewed",
        "customer.subscription.updated": "subscription_updated",
        "customer.subscription.updated.past_due": "subscription_past_due",
        "customer.subscription.deleted": "subscription_cancelled",
        "charge.refunded": "refund_completed",
        "charge.dispute.created": "dispute_created",
        "charge.dispute.closed": "dispute_updated",
        **SAVED_METHOD_EVENT_MAP,
        **OFF_SESSION_EVENT_MAP,
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("secret_key")
        self._api_key: str = config["secret_key"]
        self.webhook_secret: str = config.get("webhook_secret", "")
        self.success_url: str = config.get("success_url", "/payment/success")
        self.cancel_url: str = config.get("cancel_url", "/payment/cancel")
        # Per instance, so this instance's key and timeout apply to its calls only.
        self._api = StripeApi(self._api_key, timeout=self.gateway_timeout, logger=self.logger,
                              label=f"[STRIPE:{self.instance_name}]")
        self.logger.info("[STRIPE] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return stripe_check.check_keys(self._api_key, {"webhook_secret": self.webhook_secret})

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        return await stripe_check.check_call(lambda: self._api.get(BALANCE_PATH), "the balance")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Stripe Checkout session (one-time or subscription)."""
        user_id = params.get("user_id")
        return await self._create_checkout_session(user_id, params)

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieve a PaymentIntent, or the Checkout Session a success URL names, and
        return its status."""
        payment_id = self._required_param(params, "payment_id")
        if payment_id.startswith(CHECKOUT_SESSION_PREFIX):
            session = await self._api.get(f"{CHECKOUT_SESSIONS_PATH}/{payment_id}")
            return create_success_response(data={"status": session.get("payment_status"), "session": dict(session)})
        pi = await self._api.get(f"{PAYMENT_INTENTS_PATH}/{payment_id}")
        return create_success_response(data={"status": pi["status"], "payment_intent": dict(pi)})

    async def _payment_row(self, payment_id: str) -> Optional[dict[str, Any]]:
        """Also by the Checkout Session id a success URL carries: completion replaces the
        row's transaction_id (the session id) with the PaymentIntent, which the browser
        never sees, but keeps the session id in ipn_dump."""
        row = await super()._payment_row(payment_id)
        if row is not None or not payment_id.startswith(CHECKOUT_SESSION_PREFIX):
            return row
        try:
            session = await self._api.get(f"{CHECKOUT_SESSIONS_PATH}/{payment_id}")
        except GatewayError as e:
            # Stripe does not know this session (the SDK raised InvalidRequestError here). An
            # unavailable Stripe is not an answer, so only a refusal means "no such session".
            if e.kind == KIND_REJECTED:
                return None
            raise
        db_tid = parse_uuid((session.get("metadata") or {}).get("db_transaction_id"))
        return await self._own_checkout_row(db_tid, payment_id) if db_tid else None

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Issue a full or partial refund."""
        payment_id = self._required_param(params, "payment_id")
        body: dict[str, Any] = {"payment_intent": payment_id}
        if params.get("amount"):
            currency = (params.get("currency") or "usd").upper()
            body["amount"] = int(self._to_gateway_amount(int(params["amount"]), currency))
        # Protects the outbound call itself: a network-level retry of the same request must
        # not create a second refund at Stripe.
        key = self._gateway_idempotency_key("refund", payment_id, params)
        refund = await self._api.post(REFUNDS_PATH, body, idempotency_key=key)
        return create_success_response(data={"refund_id": refund["id"], "status": refund["status"]})

    async def get_billing_portal(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Create a Stripe Customer Portal session.

        The portal lets the subscriber view invoices, update their payment
        method, and cancel their subscription.  Cancellation fires the
        customer.subscription.deleted webhook which the kirak hook handles.

        Params:
            user_id     - look up active subscription to find the customer
            return_url  - absolute URL Stripe redirects to after the portal is closed
        """
        user_id = self._required_param(params, "user_id")
        return_url = self._required_param(params, "return_url")

        # This instance's subscriptions only: the user's newest one may be on another
        # provider, whose id Stripe does not know.
        rows = await self._kirak_fetch("subscriptions", {
            "user_id": user_id,
            "status": "active",
            "payment_service": self.instance_name,
        }, 1, order_by="-created_at")
        sub_row = rows[0] if rows else None
        if not sub_row or not sub_row.get("subscription_id"):
            raise KirakException("No active subscription found", code="NO_ACTIVE_SUBSCRIPTION", status_code=404)

        try:
            subscription = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{sub_row['subscription_id']}")
            session = await self._api.post(BILLING_PORTAL_SESSIONS_PATH, {
                "customer": subscription["customer"],
                "return_url": return_url,
            })
        except GatewayError as e:
            self.logger.error(f"[STRIPE] billing_portal error for user {user_id}: {e}")
            raise
        return create_success_response(data={"portal_url": session["url"]})

    # ------------------------------------------------------------------
    # SupportsSubscriptionLifecycle
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel a subscription immediately, or at the end of the billing period.

        customer.subscription.deleted (immediate) or .updated (at_period_end) keep
        payments_subscriptions in sync; a scheduled cancel is also recorded at once.
        """
        subscription_id = self._required_param(params, "subscription_id")
        if params.get("at_period_end"):
            sub = await self._api.post(f"{SUBSCRIPTIONS_PATH}/{subscription_id}",
                                       {"cancel_at_period_end": True})
            await self._set_cancel_at_period_end(subscription_id, True)
        else:
            sub = await self._api.delete(f"{SUBSCRIPTIONS_PATH}/{subscription_id}")
        return create_success_response(data={"subscription_id": sub["id"], "status": self._stored_status(sub)})

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Change a subscription's plan (Stripe Price ID) and/or quantity.

        No local DB write: customer.subscription.updated already keeps
        payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        existing = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{subscription_id}")
        item_id = existing["items"]["data"][0]["id"]
        item: dict[str, Any] = {"id": item_id, "price": new_plan_id}
        if params.get("quantity"):
            item["quantity"] = int(params["quantity"])
        sub = await self._api.post(f"{SUBSCRIPTIONS_PATH}/{subscription_id}", {"items": [item]})
        return create_success_response(data={"subscription_id": sub["id"], "status": self._stored_status(sub)})

    # ------------------------------------------------------------------
    # SupportsPause
    # ------------------------------------------------------------------

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pause billing collection without cancelling the subscription."""
        subscription_id = self._required_param(params, "subscription_id")
        sub = await self._api.post(f"{SUBSCRIPTIONS_PATH}/{subscription_id}",
                                   {"pause_collection": {"behavior": "void"}})
        return create_success_response(data={"subscription_id": sub["id"], "status": self._stored_status(sub)})

    def _stored_status(self, sub: dict[str, Any]) -> Optional[str]:
        """Stripe keeps a paused subscription "active" with pause_collection set; Kirak calls it PAUSED,
        as every provider does."""
        if sub.get("pause_collection") and sub.get("status") == "active":
            return SUBSCRIPTION_PAUSED
        return self._subscription_status(sub.get("status"))

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Make the subscription renew normally again: resume a paused billing collection and
        remove a scheduled cancel (cancel_at_period_end, or a cancel_at date), in one update."""
        subscription_id = self._required_param(params, "subscription_id")
        sub = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{subscription_id}")
        if sub.get("status") in STRIPE_ENDED_STATUSES:
            raise self._subscription_ended(subscription_id)
        changes: dict[str, Any] = {}
        undid: list[str] = []
        if sub.get("pause_collection"):
            changes["pause_collection"] = ""
            undid.append("pause")
        if sub.get("cancel_at_period_end") or sub.get("cancel_at"):
            changes["cancel_at_period_end"] = False
            if sub.get("cancel_at") and not sub.get("cancel_at_period_end"):
                changes["cancel_at"] = ""
            undid.append("scheduled_cancel")
        if changes:
            sub = await self._api.post(f"{SUBSCRIPTIONS_PATH}/{subscription_id}", changes)
        if "scheduled_cancel" in undid:
            await self._set_cancel_at_period_end(subscription_id, False)
        return self._resumed(subscription_id, sub.get("status"), undid)

    # ------------------------------------------------------------------
    # SupportsDisputes
    # ------------------------------------------------------------------

    async def ensure_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        """Find-or-create the Price a subscription checkout charges, and its Product.

        Stripe splits a plan into a Product (what is sold) and a Price (how much, how often), and
        a Price is immutable, so a changed amount is a new Price rather than an edit. Both are
        found by a durable key instead of created blind: the Price by its lookup_key, the Product
        by the id product_key gives it."""
        key = str(params["key"])
        currency = str(params["currency"])
        product_id = await self._ensure_product(str(params.get("product_key") or key), str(params["name"]))
        found = await self._api.get(PRICES_PATH, {"lookup_keys": [key], "active": True, "limit": 1})
        existing = found.get("data") or []
        if existing:
            return create_success_response(data={"plan_id": existing[0]["id"], "created": False})
        body: dict[str, Any] = {
            "product": product_id,
            "currency": currency.lower(),
            "unit_amount": int(self._to_gateway_amount(int(params["amount"]), currency.upper())),
            "recurring": {
                "interval": str(params["interval"]),
                "interval_count": int(params.get("interval_count") or 1),
            },
            "lookup_key": key,
        }
        if params.get("metadata"):
            body["metadata"] = params["metadata"]
        price = await self._api.post(PRICES_PATH, body)
        return create_success_response(data={"plan_id": price["id"], "created": True})

    async def _ensure_product(self, product_key: str, name: str) -> str:
        try:
            return (await self._api.get(f"{PRODUCTS_PATH}/{product_key}"))["id"]
        except GatewayError as e:
            if not _is_missing(e):
                raise
        created = await self._api.post(PRODUCTS_PATH, {"id": product_key, "name": name})
        return created["id"]

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieve a dispute/chargeback by its Stripe dispute id."""
        dispute_id = self._required_param(params, "dispute_id")
        dispute = await self._api.get(f"{DISPUTES_PATH}/{dispute_id}")
        return create_success_response(
            data={"dispute_id": dispute["id"], "status": dispute["status"], "dispute": dict(dispute)}
        )

    async def submit_dispute_evidence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Submit evidence for a dispute and mark it for Stripe's review."""
        dispute_id = self._required_param(params, "dispute_id")
        dispute = await self._api.post(f"{DISPUTES_PATH}/{dispute_id}",
                                       {"evidence": params.get("evidence", {}), "submit": True})
        return create_success_response(data={"dispute_id": dispute["id"], "status": dispute["status"]})

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify signature and dispatch to the appropriate event handler."""
        payload: bytes = params.get("payload", b"")
        signature: str = params.get("signature", "")

        verification = await self._verify_webhook(payload, signature)
        event = verification["event"]
        event_id = event.get("id", "")
        # Per instance: an event another instance received first (and ignored) must not
        # look processed to the instance it belongs to.
        service = f"{self.TYPE_NAME}:{self.instance_name}"

        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[STRIPE] Duplicate webhook event skipped: {event_id}")
            return create_success_response(data={
                "message": "Duplicate event, already processed",
                "event_type": event["type"],
                "already_processed": True,
            })

        result = await self._dispatch_event(event)
        if result.get("success") is False:
            raise KirakException(
                result.get("error", "Webhook event processing failed"),
                code="WEBHOOK_EVENT_PROCESSING_FAILED",
                status_code=500,
                details={"event_type": event["type"]},
            )
        # Surface event_type so payments.handle_webhook() can fire the right hook
        result.setdefault("event_type", event["type"])
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, event["type"])
        return create_success_response(data=result)

    # ------------------------------------------------------------------
    # DB helpers -- all routed through CRUD engine so hooks fire
    # ------------------------------------------------------------------

    async def _save_transaction(self, data: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[STRIPE] Saving transaction: {data}")
        try:
            result = await self._kirak_create("transactions", {
                "user_id":          data["user_id"],
                "payment_email":    data.get("payment_email", ""),
                "payment_status":   data["payment_status"],
                "transaction_id":   data.get("transaction_id"),
                "transaction_type": data["transaction_type"],
                "subscription_id":  data.get("subscription_id"),
                "quantity":         data.get("quantity", 1),
                "amount":           data["amount"],
                "net_amount":       data["net_amount"],
                "currency":         data.get("currency"),
                "payment_service":  self.instance_name,
                "payment_meta":     data.get("payment_meta", {}),
                "ipn_dump":         data.get("ipn_dump", {}),
            })
            tid = result.get("data", {}).get("id")
            self.logger.info(f"[STRIPE] Transaction saved, id={tid}")
            return {"success": True, "transaction_id": tid}
        except Exception as e:
            self.logger.error(f"[STRIPE] DB save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        try:
            await self._kirak_update("transactions",
                where={"id": tid},
                data={
                    "transaction_id": data.get("stripe_transaction_id", ""),
                    "payment_status": data.get("payment_status", "pending"),
                    "ipn_dump":       data.get("ipn_dump", {}),
                },
            )
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[STRIPE] DB update error (id={tid}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction_complete(self, tid: str, data: dict[str, Any], email: str = "", once: bool = False) -> dict[str, Any]:
        """Write the transaction. With once=True the write only happens if the payment was
        not already completed, and the result carries "first" (see claim_completion)."""
        try:
            update_data: dict[str, Any] = {
                "payment_status": data.get("payment_status", "pending"),
                "ipn_dump":       data.get("ipn_dump", {}),
            }
            if email:
                update_data["payment_email"] = email
            if data.get("stripe_transaction_id"):
                # The row was created with the checkout session id in transaction_id
                # (_create_checkout_session); replace it with the real payment_intent
                # (or invoice id, for a subscription) so a later refund/dispute lookup
                # by transaction_id can find this row.
                update_data["transaction_id"] = data["stripe_transaction_id"]
            if once:
                return {"success": True, "first": await self.claim_completion(tid, update_data)}
            await self._kirak_update("transactions", where={"id": tid}, data=update_data)
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[STRIPE] DB complete-update error (id={tid}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _save_subscription(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            rows = await self._kirak_fetch("subscriptions", {"subscription_id": data["subscription_id"]}, 1)
            if rows:
                await self._kirak_update("subscriptions",
                    where={"subscription_id": data["subscription_id"]},
                    data={
                        "status": data["status"], "expires_on": data["expires_on"],
                        "plan_id": data.get("plan_id", ""),
                    },
                )
                sid = rows[0]["id"]
            else:
                result = await self._kirak_create("subscriptions", {
                    "user_id":         data["user_id"],
                    "payment_service": self.instance_name,
                    "subscription_id": data["subscription_id"],
                    "payment_email":   data.get("payment_email", ""),
                    "plan_id":         data.get("plan_id", ""),
                    "quantity":        data.get("quantity", 1),
                    "amount":          data.get("amount", 0),
                    "net_amount":      data.get("net_amount", 0),
                    "currency":        data.get("currency"),
                    "duration":        data["duration"],
                    "status":          data["status"],
                    "expires_on":      data["expires_on"],
                })
                sid = result.get("data", {}).get("id")
            return {"success": True, "subscription_id": sid}
        except Exception as e:
            self.logger.error(f"[STRIPE] Subscription save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Payment creation
    # ------------------------------------------------------------------

    async def _create_checkout_session(self, user_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[STRIPE] Creating checkout session for user={user_id}")
        db_tid = None
        # Before anything is persisted or sent: a refused URL must not leave a PENDING row behind
        # for a checkout that can never exist.
        success_to = self._absolute_redirect(self.success_url, "success_url")
        cancel_to = self._absolute_redirect(self.cancel_url, "cancel_url")
        try:
            currency = params.get("currency", "usd").lower()
            payment_type = params["type"]
            quantity = int(params.get("quantity", 1))
            plan_id = params.get("subscription_plan_id")
            if payment_type == "subscription":
                if not plan_id:
                    raise KirakException("subscription_plan_id is required", code="MISSING_SUBSCRIPTION_PLAN_ID", status_code=400)
                # The Price is what Stripe charges, so it is also what the row records; the
                # caller's amount / currency are not trusted.
                price = await self._api.get(f"{PRICES_PATH}/{plan_id}")
                currency = (price.get("currency") or currency).lower()
                params = {**params, "amount": self._from_gateway_amount_lenient(price.get("unit_amount") or 0, currency.upper())}
            # amount stays in Kirak's ISO minor units for the stored row; only the value
            # Stripe itself receives (gateway_amount) is converted (F1c).
            amount = int(params["amount"])
            gateway_amount = int(self._to_gateway_amount(amount, currency.upper()))

            # 1. Persist pending transaction first, with the random reference the session's
            # idempotency key is derived from
            ref = self._new_kirak_ref()
            pending = {
                "user_id": user_id,
                "payment_email": params.get("payment_email", ""),
                "payment_status": "pending",
                "transaction_type": payment_type,
                "quantity": quantity,
                "amount": amount,
                "net_amount": amount,
                "currency": currency.upper(),
                "transaction_id": None,
                "payment_meta": {**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref},
                "ipn_dump": {},
            }
            saved = await self._save_transaction(pending)
            if not saved["success"]:
                raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            # 2. Build Stripe session params
            separator = "&" if "?" in success_to else "?"
            session_params: dict[str, Any] = {
                "line_items": [{
                    "price_data": {
                        "currency": currency,
                        "unit_amount": gateway_amount,
                        "product_data": {
                            "name": params["name"],
                            **( {"description": desc} if (desc := params.get("description", "")) else {} ),
                        },
                    },
                    "quantity": quantity,
                }],
                "mode": "payment" if payment_type == "one_time" else "subscription",
                "success_url": f"{success_to}{separator}tid={db_tid}",
                "cancel_url": cancel_to,
                "metadata": {
                    "user_id": str(user_id),
                    "db_transaction_id": str(db_tid),
                    "quantity": str(quantity),
                    "payment_type": payment_type,
                },
            }

            if payment_type == "subscription":
                # The plan's own Price, never an inline price built from the caller's
                # amount: that let a client buy the premium plan at any price.
                session_params["line_items"] = [{"price": plan_id, "quantity": quantity}]
                session_params["metadata"]["subscription_plan_id"] = plan_id

            if params.get("save_payment_method"):
                session_params["customer"] = await self._stripe_customer_for(user_id, params.get("payment_email", ""))
                session_params["metadata"][SAVE_METADATA_KEY] = "1"
                session_params["metadata"][INSTANCE_METADATA_KEY] = self.instance_name
                session_params["metadata"].update(consent_metadata(params["consent"]))
                if payment_type == "one_time":
                    session_params["payment_intent_data"] = {"setup_future_usage": "off_session"}

            # Complements Payments.initiate_payment's own idempotency_key check (which only
            # short-circuits before the provider is called at all) by also protecting this
            # outbound call from a network-level retry.
            key = self._gateway_idempotency_key("checkout", ref, params)
            session = await self._api.post(CHECKOUT_SESSIONS_PATH, session_params, idempotency_key=key)
            self.logger.info(f"[STRIPE] Session created: {session['id']}")

            # 3. Update transaction with session ID. Raises on failure, so the URL is never
            # returned: the webhook completes only the row holding this session's id.
            await self._kirak_update("transactions", where={"id": db_tid}, data={
                "transaction_id": session["id"], "payment_status": "pending",
                "ipn_dump": {"session_id": session["id"], "checkout_url": session["url"],
                             "db_transaction_id": db_tid},
            })

            return create_success_response(
                data={
                    "url": session["url"],
                    "session_id": session["id"],
                    "transaction_id": db_tid,
                    "reference": ref,
                },
                message="Stripe checkout session created",
            )
        except GatewayError as e:
            # Before the KirakException arm: a GatewayError is one, and letting it through
            # there would leave the row PENDING for good. The buyer never got a checkout URL,
            # so nothing can be paid on this row.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error("CHECKOUT_ERROR", e)

    # ------------------------------------------------------------------
    # Webhook verification & dispatch
    # ------------------------------------------------------------------

    async def _verify_webhook(self, payload: bytes, signature: str) -> dict[str, Any]:
        if not self.webhook_secret:
            # The SDK would check an HMAC keyed with "", which anyone can compute.
            self.logger.error("[STRIPE] webhook_secret is not configured")
            raise KirakException("Webhook secret not configured", code="WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500)
        try:
            return {"event": verify_webhook(payload, signature, self.webhook_secret)}
        except Exception as e:
            raise KirakException(str(e), code="INVALID_WEBHOOK_SIGNATURE", status_code=400)

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event["type"]
        event_data = event["data"]["object"]
        self.logger.debug(f"[STRIPE] Dispatching event: {event_type}")

        handlers = {
            "checkout.session.completed": self._on_checkout_completed,
            "checkout.session.async_payment_succeeded": self._on_checkout_completed,
            "checkout.session.async_payment_failed": self._on_checkout_async_failed,
            "customer.subscription.updated": self._on_subscription_updated,
            "customer.subscription.deleted": self._on_subscription_deleted,
            "invoice.payment_succeeded": self._on_invoice_succeeded,
            "invoice.payment_failed": self._on_invoice_failed,
            "charge.refunded": self._on_charge_refunded,
            "charge.dispute.created": self._on_dispute_created,
            "charge.dispute.closed": self._on_dispute_closed,
            **self._saved_method_handlers(),
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[STRIPE] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}

        return await handler(event_data)

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_checkout_completed(self, session: dict[str, Any]) -> dict[str, Any]:
        try:
            if session.get("mode") == "setup":
                if (session.get("metadata") or {}).get(SETUP_METADATA_KEY) != "1":
                    return {"success": True, "message": "Setup session not started by Kirak"}
                return await self._on_setup_session_completed(session)

            metadata = session.get("metadata", {})
            db_tid = parse_uuid(metadata.get("db_transaction_id"))
            if not db_tid:
                # A checkout Kirak did not create (a payment link, another integration on
                # the account): acknowledged and left alone.
                return dict(FOREIGN_RESULT)
            row = await self._own_checkout_row(db_tid, session.get("id"))
            if row is None:
                return dict(OTHER_INSTANCE_RESULT)

            email = ""
            if session.get("customer"):
                try:
                    customer = await self._api.get(f"{CUSTOMERS_PATH}/{session['customer']}")
                    email = customer.get("email") or ""
                except Exception as _ce:
                    self.logger.warning("[STRIPE] Customer fetch failed, using fallback email: %s", _ce)
            email = email or session.get("customer_details", {}).get("email", "") or session.get("customer_email", "")

            quantity = int(metadata.get("quantity", 1))
            mode = session.get("mode")
            stripe_tid = session.get("invoice") if mode == "subscription" else session.get("payment_intent")
            subscription_id = session.get("subscription") if mode == "subscription" else None

            status_map = {"paid": "completed", "unpaid": "pending", "no_payment_required": "completed"}
            payment_status = status_map.get(session.get("payment_status"), "processing")

            if payment_status == "completed" and metadata.get(SAVE_METADATA_KEY) == "1":
                # Before the completion claim: if saving fails, the redelivery must still
                # find the transaction unclaimed and try again. Once settled, the card was
                # handled already, and saving again could reactivate a detached one.
                row = await self._transaction_row(db_tid)
                if not row or row.get("payment_status") not in SETTLED_STATUSES:
                    await self._save_method_from_checkout(session)

            ipn_dump = {
                "session_id": session.get("id"), "stripe_transaction_id": stripe_tid,
                "subscription_id": subscription_id, "customer_email": email,
                "amount_total": session.get("amount_total"), "currency": session.get("currency"),
                "mode": mode, "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            if session.get("payment_status") == "paid":
                # amount_subtotal: before discounts and tax, which Stripe applies on its page.
                currency = (session.get("currency") or "").upper() or None
                mismatch = await self._amount_mismatch(
                    row, self._from_gateway_amount_lenient(session.get("amount_subtotal"), currency), currency,
                    {"transaction_id": stripe_tid, "ipn_dump": ipn_dump},
                )
                if mismatch:
                    return mismatch

            recorded = await self._update_transaction_complete(db_tid, {
                "stripe_transaction_id": stripe_tid,
                "payment_status": payment_status,
                "ipn_dump": ipn_dump,
            }, email, once=payment_status == "completed")
            if not recorded["success"]:
                return recorded

            result: dict[str, Any] = {
                "success": True, "message": "Checkout completed", "transaction_id": db_tid,
                "payment_status": payment_status,
                "user_id": row.get("user_id") or metadata.get("user_id"),
                "customer_id": session.get("customer"),
            }
            if payment_status == "completed" and session.get("currency"):
                result["currency"] = session["currency"].upper()
            if recorded.get("first") is False:
                # A redelivery: the payment was already processed, so the completed hook must not run again.
                result["already_processed"] = True
            if payment_status != "completed":
                # Not paid yet (e.g. a bank debit): the money arrives later as async_payment_succeeded
                # or async_payment_failed, so this event must not run the completed hook.
                result["event_type"] = "checkout.session.awaiting_payment"

            if subscription_id and mode == "subscription":
                await self._activate_subscription(session, subscription_id, email, quantity)
                result["payment_type"] = "subscription"
                result["subscription_plan_id"] = metadata.get("subscription_plan_id")

            return result
        except Exception as e:
            self.logger.error(f"[STRIPE] checkout.completed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_checkout_async_failed(self, session: dict[str, Any]) -> dict[str, Any]:
        """A delayed payment method (e.g. a bank debit) was declined after checkout."""
        try:
            db_tid = parse_uuid(session.get("metadata", {}).get("db_transaction_id"))
            if not db_tid:
                return dict(FOREIGN_RESULT)
            row = await self._own_checkout_row(db_tid, session.get("id"))
            if row is None:
                return dict(OTHER_INSTANCE_RESULT)
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed",
                "ipn_dump": {"session_id": session.get("id"), "failed_at": datetime.now(timezone.utc).isoformat()},
            })
            return {
                "success": True, "message": "Asynchronous payment failed", "transaction_id": db_tid,
                "payment_status": "failed", "user_id": row.get("user_id"),
            }
        except Exception as e:
            self.logger.error(f"[STRIPE] checkout.async_payment_failed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _activate_subscription(self, session: dict, sub_id: str, email: str, quantity: int) -> None:
        try:
            sub = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{sub_id}")
            metadata = session.get("metadata", {})
            currency = (session.get("currency") or "").upper() or None
            gateway_total = session.get("amount_total") or 0
            amount = self._from_gateway_amount_lenient(gateway_total, currency)
            await self._save_subscription({
                "user_id": metadata.get("user_id"),
                "subscription_id": sub_id,
                "payment_email": email,
                "plan_id": metadata.get("subscription_plan_id", ""),
                "quantity": quantity,
                "amount": amount,
                "net_amount": amount,
                "currency": currency,
                "duration": _item_terms(sub["items"]["data"][0])["interval_count"],
                "status": self._stored_status({**sub, "status": sub.get("status") or "active"}),
                "expires_on": _period_end(sub),
            })
        except Exception as e:
            self.logger.error(f"[STRIPE] Subscription activation error: {e}", exc_info=True)

    async def _on_subscription_updated(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription["id"]
            items = subscription.get("items", {}).get("data", [])
            if not items:
                raise ValueError("No subscription items")
            status = subscription.get("status") or "active"
            terms = _item_terms(items[0])
            data: dict[str, Any] = {
                "status":   self._stored_status({**subscription, "status": status}),
                "plan_id":  terms["id"],
                "duration": terms["interval_count"],
                # A portal cancel may set cancel_at (a date) instead of cancel_at_period_end.
                "cancel_at_period_end": bool(subscription.get("cancel_at_period_end") or subscription.get("cancel_at")),
            }
            period_end = _period_end(subscription)
            if period_end:
                data["expires_on"] = period_end
            where = {"subscription_id": sub_id, "payment_service": self.instance_name}
            if not await self._kirak_fetch("subscriptions", {**where}, 1):
                # Not a subscription Kirak started: no event for a stranger's.
                return dict(FOREIGN_RESULT)
            await self._kirak_update("subscriptions", where=where, data=data)
            result: dict[str, Any] = {"success": True, "message": "Subscription updated"}
            if status in ("past_due", "unpaid"):
                result["event_type"] = "customer.subscription.updated.past_due"
            return result
        except Exception as e:
            self.logger.error(f"[STRIPE] subscription.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_subscription_deleted(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription["id"]

            # Look up user_id before cancelling so hooks can act on it
            rows = await self._kirak_fetch("subscriptions", {
                "subscription_id": sub_id,
                "payment_service": self.instance_name,
            }, 1)
            if not rows:
                # Not a subscription Kirak started: no subscription_cancelled for a stranger's.
                return dict(FOREIGN_RESULT)
            user_id = rows[0]["user_id"]

            await self._kirak_update("subscriptions",
                where={"subscription_id": sub_id},
                data={"status": SUBSCRIPTION_CANCELED},
            )
            return {"success": True, "message": "Subscription cancelled", "user_id": user_id}
        except Exception as e:
            self.logger.error(f"[STRIPE] subscription.deleted error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_invoice_succeeded(self, invoice: dict[str, Any]) -> dict[str, Any]:
        try:
            tid = invoice.get("payment_intent") or invoice.get("id")
            sub_id = _invoice_subscription(invoice)
            if not sub_id:
                self.logger.info("[STRIPE] invoice.payment_succeeded skipped -- no subscription ID (non-subscription invoice)")
                return dict(FOREIGN_RESULT)
            if invoice.get("billing_reason") == FIRST_INVOICE_REASON:
                # The subscription's first invoice, which checkout completion records. Checked
                # before the user lookup: it can arrive before checkout.session.completed has
                # created the subscriptions row.
                return {"success": True, "message": "First invoice, recorded by checkout", "already_processed": True}

            # Skip if already processed. A failed attempt at the same invoice is saved under the
            # same payment_intent, so it must not count: the retry that succeeds is a new renewal.
            # Checkout completion stores the first invoice under its invoice id, so that id is
            # looked up too.
            attempts = await self._kirak_fetch("transactions", {"transaction_id": tid}, 20)
            if invoice.get("id") and invoice.get("id") != tid:
                attempts += await self._kirak_fetch("transactions", {"transaction_id": invoice["id"]}, 20)
            existing = [t for t in attempts if t.get("payment_status") != "failed"]
            # Lookup user -- the result carries user_id whether or not the transaction was already saved
            sub_rows = await self._kirak_fetch("subscriptions", {
                "subscription_id": sub_id,
                "payment_service": self.instance_name,
            }, 1)
            if not sub_rows:
                # A renewal of a subscription Kirak did not start.
                return dict(FOREIGN_RESULT)
            user_id = sub_rows[0]["user_id"]

            if existing:
                # A redelivery: not a renewal, so the hook must not run.
                return {"success": True, "message": "Already processed", "user_id": user_id, "already_processed": True}

            # Extend the subscription first and save the transaction last: the transaction is what
            # marks the renewal as done, so a failure before it lets the retry do everything again.
            sub = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{sub_id}")
            period_end = _period_end(sub)
            if period_end:
                await self._kirak_update("subscriptions",
                    where={"subscription_id": sub_id},
                    data={"status": "active", "expires_on": period_end},
                )

            currency = (invoice.get("currency") or "").upper() or None
            amount_paid = invoice.get("amount_paid", 0)
            amount = self._from_gateway_amount_lenient(amount_paid, currency)
            saved = await self._save_transaction({
                "user_id": user_id,
                "payment_email": invoice.get("customer_email", ""),
                "payment_status": "completed",
                "transaction_id": tid,
                "transaction_type": "subscription_renewal",
                "quantity": 1,
                "amount": amount,
                "net_amount": amount,
                "currency": currency,
                "ipn_dump": invoice,
            })
            if not saved["success"]:
                raise Exception(saved.get("error"))

            result = {"success": True, "message": "Invoice payment processed", "user_id": user_id}
            if currency:
                result["currency"] = currency
            return result
        except Exception as e:
            self.logger.error(f"[STRIPE] invoice.succeeded error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_invoice_failed(self, invoice: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = _invoice_subscription(invoice)
            if not sub_id:
                raise ValueError("Missing subscription in invoice")
            customer = await self._api.get(f"{CUSTOMERS_PATH}/{invoice.get('customer')}")

            rows = await self._kirak_fetch("subscriptions", {"subscription_id": sub_id}, 1)
            user_id = rows[0]["user_id"] if rows else None

            await self._kirak_update("subscriptions",
                where={"subscription_id": sub_id},
                data={"status": SUBSCRIPTION_PAST_DUE},
            )

            if user_id:
                currency = (invoice.get("currency") or "").upper() or None
                amount_due = invoice.get("amount_due", 0)
                amount = self._from_gateway_amount_lenient(amount_due, currency)
                await self._save_transaction({
                    "user_id": user_id,
                    "payment_email": customer.get("email"),
                    "payment_status": "failed",
                    "transaction_id": invoice.get("payment_intent"),
                    "transaction_type": "subscription_renewal",
                    "amount": amount,
                    "net_amount": amount,
                    "currency": currency,
                    "ipn_dump": invoice,
                })
            return {"success": True, "message": "Failed payment recorded"}
        except Exception as e:
            self.logger.error(f"[STRIPE] invoice.failed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_dispute_created(self, dispute: dict[str, Any]) -> dict[str, Any]:
        return await self._on_dispute(dispute, "Dispute recorded")

    async def _on_dispute_closed(self, dispute: dict[str, Any]) -> dict[str, Any]:
        return await self._on_dispute(dispute, "Dispute closed")

    async def _on_dispute(self, dispute: dict[str, Any], message: str) -> dict[str, Any]:
        """Reported as a notification, as on every provider; the transaction row is not changed (a
        DISPUTED status is not settled, so it would let a late completion event rewrite the row)."""
        pi_id = dispute.get("payment_intent")
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": pi_id,
            "payment_service": self.instance_name,
        }, 1) if pi_id else []
        if not rows:
            # A dispute of a charge Kirak did not create.
            return dict(FOREIGN_RESULT)
        currency = (dispute.get("currency") or "").upper() or None
        result: dict[str, Any] = {
            "success": True, "message": message, "dispute_id": dispute.get("id"),
            "dispute_status": dispute.get("status"), "transaction_id": rows[0]["id"], "user_id": rows[0].get("user_id"),
        }
        if currency and dispute.get("amount") is not None:
            result["amount"] = self._from_gateway_amount_lenient(dispute["amount"], currency)
            result["currency"] = currency
        return result
