# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paddle Billing payment provider (merchant of record).

Every gateway call goes through one seam, _paddle_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK:
paddle-python-sdk requires Python >= 3.11 and is synchronous.

One-time payment (webhooks find the row by the stored Paddle transaction id;
custom_data.kirak_transaction_id is only a fallback):

    initiate_payment -- POST /transactions --> PENDING, transaction_id = txn id,
                        url = checkout.url (default payment link + ?_ptxn=)
    buyer pays through Paddle.js on that page
    transaction.completed (origin api/web) --> claim_completion --> COMPLETED
    transaction.completed (origin subscription_recurring) --> new renewal row
    transaction.canceled --> FAILED

Refund (Paddle approves it asynchronously):

    refund_payment -- POST /adjustments --> pending_approval, nothing recorded
    adjustment.created (pending_approval) --> refund_pending
    adjustment.created/updated (approved) --> _record_refund --> refund_completed

Subscription (a recurring price_id through the same transaction create; Paddle creates
the subscription when the transaction completes and copies its custom_data to it):

    subscription.* --> subscriptions row (status, plan, quantity, expires_on)
    transaction.completed (origin subscription_recurring) --> renewal row
    charge_off_session -- POST /subscriptions/{id}/charge (price custom_data tag)
                       --> PROCESSING; transaction.completed (origin
                           subscription_charge) --> claim_completion by that tag
"""

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..utils.constants import DISPUTE_LOST, DISPUTE_UNDER_REVIEW, DISPUTE_WON
from ..providers.base import REFUND_FAILED, REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import SupportsOffSessionCharge, SupportsPause, SupportsSubscriptionLifecycle
from ..utils.constants import GATEWAY_RETRY, OFF_SESSION_TYPE

PADDLE_CODE = "PADDLE"
SANDBOX_BASE_URL = "https://sandbox-api.paddle.com"
LIVE_BASE_URL = "https://api.paddle.com"
ENVIRONMENTS = {"sandbox": SANDBOX_BASE_URL, "production": LIVE_BASE_URL}
API_VERSION_HEADERS = {"Paddle-Version": "1"}
TRANSACTIONS_PATH = "/transactions"
PRICES_PATH = "/prices"
ADJUSTMENTS_PATH = "/adjustments"
DEFAULT_TAX_CATEGORY = "standard"
DEFAULT_REASON = "Requested by merchant"
DOCS_POINTER = "see docs/modules/payments/paddle.md"
# Transactions a checkout (or the API) created; every other origin is a subscription billing.
CHECKOUT_ORIGINS = ("api", "web")
RENEWAL_ORIGIN = "subscription_recurring"
RENEWAL_TYPE = "subscription_renewal"
CHARGE_ORIGIN = "subscription_charge"
# An immediate plan-change proration (update_subscription), recorded as its own row type.
UPDATE_ORIGIN = "subscription_update"
UPDATE_CHARGE_TYPE = "subscription_update"
SUBSCRIPTION_TYPE = "subscription"
SUBSCRIPTIONS_PATH = "/subscriptions"
# Paddle's proration_billing_mode values (required when subscription items change).
PRORATION_BILLING_MODES = (
    "prorated_immediately", "prorated_next_billing_period", "full_immediately",
    "full_next_billing_period", "do_not_bill",
)
DEFAULT_PRORATION_BILLING_MODE = "prorated_immediately"
EFFECTIVE_IMMEDIATELY = "immediately"
EFFECTIVE_NEXT_PERIOD = "next_billing_period"
# A failed one-time charge is not applied to the subscription (Paddle's default).
CHARGE_ON_PAYMENT_FAILURE = "prevent_change"
ACTIVE_STATUS = "active"
PAST_DUE_STATUS = "past_due"
CANCELED_STATUS = "canceled"
# Gateway values (lowercase): a paused subscription, and the scheduled_change actions.
GATEWAY_PAUSED_STATUS = "paused"
SCHEDULED_CANCEL = "cancel"
SCHEDULED_PAUSE = "pause"
# Stored subscription status -> the result event_type that names the neutral event, so a
# subscription.updated that moves to past_due reports subscription_past_due.
SUBSCRIPTION_STATUS_EVENTS = {PAST_DUE_STATUS: "subscription.past_due", CANCELED_STATUS: "subscription.canceled"}
SUBSCRIPTION_CHANGED_EVENT = "subscription.updated"
REFUND_ACTION = "refund"
CHARGEBACK_ACTION = "chargeback"
ADJUSTMENT_PENDING = "pending_approval"
ADJUSTMENT_APPROVED = "approved"
# Not Paddle events: the result event_type of transaction.completed / adjustment.* by
# origin, action and status, so EVENT_MAP can tell them apart.
RENEWAL_EVENT = "transaction.completed.subscription_recurring"
REFUND_PENDING_EVENT = "adjustment.refund.pending_approval"
REFUND_APPROVED_EVENT = "adjustment.refund.approved"
CHARGEBACK_EVENT = "adjustment.chargeback"


class PaddleProvider(PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsOffSessionCharge):
    """
    Paddle Billing implementation of PaymentProvider.

    Config keys: api_key and webhook_secret (secrets, from env); environment
    ("sandbox" default, or "production"), default_tax_category ("standard"),
    checkout_url (an approved domain; the account's default payment link otherwise).

    Paddle is the merchant of record: a completed transaction's amount is its grand
    total (tax included) and net_amount its earnings (after tax and Paddle's fee).

    No SupportsPaymentMethods: Paddle keeps the payment method on its customer, so
    charge_off_session charges an active subscription (params["subscription_id"]).
    """

    TYPE_NAME = "paddle"
    # The refund API takes no idempotency key: refund_payment replays a retry locally
    # and refuses one whose first call's outcome is unknown.
    REFUND_IDEMPOTENT_AT_GATEWAY = False
    SECRET_FIELDS = _specs.PADDLE.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "paddle-signature"
    # Paddle amounts are minor-unit strings with ISO 4217 exponents for all its currencies.
    MAJOR_UNITS = False
    # Paddle answers chargebacks itself: approved = the chargeback stands, reversed = Paddle won it
    REFUND_STATUS_MAP = {"APPROVED": REFUND_SUCCEEDED, "REJECTED": REFUND_FAILED}
    DISPUTE_STATUS_MAP = {"PENDING_APPROVAL": DISPUTE_UNDER_REVIEW, "APPROVED": DISPUTE_LOST, "REVERSED": DISPUTE_WON}
    EVENT_MAP = {
        "transaction.completed": "payment_completed",
        RENEWAL_EVENT: "subscription_renewed",
        "transaction.canceled": "payment_failed",
        REFUND_PENDING_EVENT: "refund_pending",
        REFUND_APPROVED_EVENT: "refund_completed",
        CHARGEBACK_EVENT: "dispute_created",
        SUBSCRIPTION_CHANGED_EVENT: "subscription_updated",
        "subscription.past_due": "subscription_past_due",
        "subscription.canceled": "subscription_cancelled",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("api_key")
        environment = config.get("environment", "sandbox")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self.base_url: str = ENVIRONMENTS[environment]
        self._api_key: str = config["api_key"]
        self.webhook_secret: str = config.get("webhook_secret", "")
        self.tax_category: str = config.get("default_tax_category") or DEFAULT_TAX_CATEGORY
        self.checkout_url: str = config.get("checkout_url", "")
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[PADDLE] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        sandbox = self.base_url == SANDBOX_BASE_URL
        return self._mode_result(sandbox, f"environment '{'sandbox' if sandbox else 'production'}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/event-types", timeout=timeout,
                                  headers={**API_VERSION_HEADERS, "Authorization": f"Bearer {self._api_key}"})
        if not response.is_success:
            return http_failure(response, "Paddle", resource=False)
        return CheckResult.ok("Paddle accepted the API key (listed event types)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Paddle transaction (the caller's price_id, or a non-catalog price) and
        return its checkout.url. A subscription needs a recurring price_id: Paddle creates
        the subscription when that transaction completes."""
        if params.get("type") == SUBSCRIPTION_TYPE and not params.get("price_id"):
            raise KirakException(
                "price_id (a recurring Paddle price) is required for a subscription",
                code="MISSING_PRICE_ID", status_code=400,
            )
        currency = params["currency"].upper()
        amount = int(params["amount"])
        if params.get("price_id"):
            # Paddle charges the catalog price, so the row records it: the caller's amount
            # and currency are not trusted.
            price = await self._paddle_http("GET", f"{PRICES_PATH}/{params['price_id']}")
            unit_price = (price or {}).get("unit_price") or {}
            currency = (unit_price.get("currency_code") or currency).upper()
            amount = self._from_gateway_amount_lenient(unit_price.get("amount") or 0, currency)
        # Converted before the row is saved, so an amount Paddle cannot take saves nothing.
        unit_amount = str(self._to_gateway_amount(amount, currency))
        ref = self._new_kirak_ref()
        params = dict(params, payment_meta={**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref})
        db_tid = await self._save_pending_transaction(params, amount, currency)
        body: dict[str, Any] = {
            "items": [self._item(params, unit_amount, currency)],
            "custom_data": self._custom_data(db_tid, ref),
        }
        if self.checkout_url:
            body["checkout"] = {"url": self.checkout_url}
        try:
            transaction = await self._paddle_http("POST", TRANSACTIONS_PATH, json=body)
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the checkout, so nothing can be paid
            # on this row: FAILED, not PENDING for good.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed", "ipn_dump": {"error_status": e.details.get("status"), "error": self._error_code(e)},
            })
            raise
        txn_id = transaction["id"]
        # Stored before the url is read: the transaction exists at Paddle either way.
        await self._kirak_update("transactions", where={"id": db_tid}, data={
            "transaction_id": txn_id, "ipn_dump": {"paddle_transaction_id": txn_id, "status": transaction.get("status")},
        })
        url = (transaction.get("checkout") or {}).get("url")
        if not url:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed", "ipn_dump": {"paddle_transaction_id": txn_id, "error": "checkout_not_configured"},
            })
            raise KirakException(
                "Paddle returned no checkout URL: set a default payment link on an approved domain "
                f"whose page loads Paddle.js ({DOCS_POINTER})",
                code="PADDLE_CHECKOUT_NOT_CONFIGURED", status_code=500,
            )
        return create_success_response(data={"url": url, "paddle_transaction_id": txn_id, "transaction_id": db_tid, "reference": ref})

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a Paddle transaction (payment_id = its txn id). Never completes the row:
        only transaction.completed does. data["status"] is the Kirak row's status."""
        txn_id = self._required_param(params, "payment_id")
        transaction = await self._paddle_http("GET", f"{TRANSACTIONS_PATH}/{txn_id}")
        row = await self._row_by_paddle_id(txn_id)
        if row is None:
            raise KirakException(f"No transaction for {txn_id}", code="TRANSACTION_NOT_FOUND", status_code=404)
        return create_success_response(data={
            "transaction_id": row["id"], "paddle_transaction_id": txn_id,
            "paddle_status": transaction.get("status"), "status": row.get("payment_status"),
        })

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Request a refund adjustment (payment_id = Paddle txn id): full, or amount (minor
        units, tax included) of a single-item transaction. Paddle approves it later; the
        adjustment webhooks record it. Paddle takes no idempotency key."""
        txn_id = self._required_param(params, "payment_id")
        row = await self._row_by_paddle_id(txn_id)
        if row is None:
            raise KirakException(f"No transaction for {txn_id}", code="TRANSACTION_NOT_FOUND", status_code=404)
        body: dict[str, Any] = {
            "action": REFUND_ACTION, "type": "full", "transaction_id": txn_id,
            "reason": params.get("reason") or DEFAULT_REASON,
        }
        if params.get("amount"):
            currency = (params.get("currency") or row.get("currency") or "").upper()
            amount = str(self._to_gateway_amount(int(params["amount"]), currency))
            item_id = await self._single_line_item(txn_id)
            body["type"] = "partial"
            body["items"] = [{"item_id": item_id, "type": "partial", "amount": amount}]
        adjustment = await self._paddle_http("POST", ADJUSTMENTS_PATH, json=body)
        return create_success_response(data={
            "refund_id": adjustment.get("id"), "status": adjustment.get("status"), "transaction_id": row["id"],
        })

    async def _single_line_item(self, txn_id: str) -> str:
        """The transaction's only line item id (txnitm_...), which a partial refund names."""
        transaction = await self._paddle_http("GET", f"{TRANSACTIONS_PATH}/{txn_id}")
        line_items = ((transaction or {}).get("details") or {}).get("line_items") or []
        if len(line_items) != 1:
            raise KirakException(
                "A partial refund needs a transaction with exactly one line item; refund it in full "
                "or in Paddle's dashboard",
                code="PADDLE_PARTIAL_REFUND_NOT_SUPPORTED", status_code=400,
            )
        return line_items[0]["id"]

    def _item(self, params: dict[str, Any], unit_amount: str, currency: str) -> dict[str, Any]:
        quantity = int(params.get("quantity", 1))
        if params.get("price_id"):
            return {"price_id": params["price_id"], "quantity": quantity}
        # amount is the unit price, so Paddle bills it quantity times.
        return {"quantity": quantity, "price": self._ad_hoc_price(params, unit_amount, currency)}

    def _ad_hoc_price(self, params: dict[str, Any], unit_amount: str, currency: str) -> dict[str, Any]:
        return {
            "description": params.get("description") or params["name"],
            "unit_price": {"amount": unit_amount, "currency_code": currency},
            "product": {"name": params["name"], "tax_category": self.tax_category},
        }

    # ------------------------------------------------------------------
    # SupportsSubscriptionLifecycle / SupportsPause
    # No local writes: the subscription.* webhooks keep subscriptions in sync.
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel now, or at the end of the billing period with at_period_end=True (recorded at once
        as cancel_at_period_end)."""
        sub_id = self._required_param(params, "subscription_id")
        subscription = await self._paddle_http(
            "POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/cancel", json={"effective_from": self._effective_from(params)},
        )
        if params.get("at_period_end"):
            await self._set_cancel_at_period_end(sub_id, True)
        return self._subscription_result(sub_id, subscription)

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Replace the subscription's items with new_plan_id (a Paddle price id) at quantity
        (default: the stored quantity, else 1), billed per proration_billing_mode."""
        sub_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        mode = params.get("proration_billing_mode") or DEFAULT_PRORATION_BILLING_MODE
        if mode not in PRORATION_BILLING_MODES:
            raise KirakException(
                f"proration_billing_mode must be one of {', '.join(PRORATION_BILLING_MODES)}",
                code="INVALID_PRORATION_BILLING_MODE", status_code=400,
            )
        quantity = params.get("quantity")
        if not quantity:
            stored = await self._subscription_row(sub_id)
            quantity = (stored or {}).get("quantity") or 1
        body = {"items": [{"price_id": new_plan_id, "quantity": int(quantity)}], "proration_billing_mode": mode}
        subscription = await self._paddle_http("PATCH", f"{SUBSCRIPTIONS_PATH}/{sub_id}", json=body)
        return create_success_response(data={
            "subscription_id": sub_id, "plan_id": new_plan_id, "status": self._status(subscription),
        })

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pause now, or at the end of the billing period with at_period_end=True."""
        sub_id = self._required_param(params, "subscription_id")
        subscription = await self._paddle_http(
            "POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/pause", json={"effective_from": self._effective_from(params)},
        )
        return self._subscription_result(sub_id, subscription)

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Make the subscription renew normally again: a paused one resumes now (Paddle starts a new
        billing period); a scheduled cancel or pause is removed (scheduled_change set to null)."""
        sub_id = self._required_param(params, "subscription_id")
        subscription = await self._paddle_http("GET", f"{SUBSCRIPTIONS_PATH}/{sub_id}")
        status = (subscription or {}).get("status")
        if status == CANCELED_STATUS.lower():
            raise self._subscription_ended(sub_id)
        undid: list[str] = []
        if status == GATEWAY_PAUSED_STATUS:
            subscription = await self._paddle_http(
                "POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/resume", json={"effective_from": EFFECTIVE_IMMEDIATELY},
            )
            undid.append("pause")
        action = ((subscription or {}).get("scheduled_change") or {}).get("action")
        if action in (SCHEDULED_CANCEL, SCHEDULED_PAUSE):
            subscription = await self._paddle_http(
                "PATCH", f"{SUBSCRIPTIONS_PATH}/{sub_id}", json={"scheduled_change": None},
            )
            undid.append("scheduled_cancel" if action == SCHEDULED_CANCEL else "pause")
        if "scheduled_cancel" in undid:
            await self._set_cancel_at_period_end(sub_id, False)
        return self._resumed(sub_id, (subscription or {}).get("status"), undid)

    @staticmethod
    def _effective_from(params: dict[str, Any]) -> str:
        return EFFECTIVE_NEXT_PERIOD if params.get("at_period_end") else EFFECTIVE_IMMEDIATELY

    def _status(self, subscription: Any) -> Optional[str]:
        return self._subscription_status((subscription or {}).get("status"))

    def _subscription_result(self, sub_id: str, subscription: Any) -> dict[str, Any]:
        return create_success_response(data={
            "subscription_id": sub_id, "status": self._status(subscription),
            "scheduled_change": (subscription or {}).get("scheduled_change"),
        })

    # ------------------------------------------------------------------
    # Billing portal
    # ------------------------------------------------------------------

    async def get_billing_portal(self, params: dict[str, Any]) -> dict[str, Any]:
        """A customer portal session for the user's newest subscription of this instance
        that is not canceled. The links sign the customer in; they are not stored."""
        user_id = self._required_param(params, "user_id")
        rows = await self._kirak_fetch("subscriptions", {
            "user_id": user_id,
            "payment_service": self.instance_name,
            "status__not_in": [CANCELED_STATUS],
        }, 1, order_by="-created_at")
        if not rows:
            raise KirakException("No active subscription found", code="NO_ACTIVE_SUBSCRIPTION", status_code=404)
        sub_id = rows[0]["subscription_id"]
        subscription = await self._paddle_http("GET", f"{SUBSCRIPTIONS_PATH}/{sub_id}")
        session = await self._paddle_http(
            "POST", f"/customers/{subscription['customer_id']}/portal-sessions", json={"subscription_ids": [sub_id]},
        )
        urls = (session or {}).get("urls") or {}
        links = next((s for s in urls.get("subscriptions") or [] if s.get("id") == sub_id), {})
        return create_success_response(data={
            "portal_url": (urls.get("general") or {}).get("overview"), "subscription_id": sub_id,
            "cancel_url": links.get("cancel_subscription"),
            "update_payment_method_url": links.get("update_subscription_payment_method"),
        })

    # ------------------------------------------------------------------
    # SupportsOffSessionCharge: a one-time charge on an active subscription
    # ------------------------------------------------------------------

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """POST /subscriptions/{id}/charge with a non-catalog price tagged in its
        custom_data (the request has no custom_data of its own, and the response is the
        subscription). The row stays PROCESSING until transaction.completed (origin
        subscription_charge). Paddle takes no idempotency key: a retry is guarded only by
        Kirak's idempotency_key row."""
        sub_id = params.get("subscription_id")
        subscription = await self._subscription_row(sub_id) if sub_id else None
        if (
            subscription is None or subscription.get("status") != ACTIVE_STATUS
            or str(subscription.get("user_id")) != str(params["user_id"])
        ):
            raise KirakException(
                "Paddle can only charge an active subscription of this user (subscription_id)",
                code="NOT_SUPPORTED", status_code=501,
            )
        currency = params["currency"].upper()
        unit_amount = str(self._to_gateway_amount(params["amount"], currency))
        ref = self._new_kirak_ref()
        tid = await self._save_off_session_transaction(dict(params, payment_meta={
            **(params.get("payment_meta") or {}), "subscription_id": sub_id, KIRAK_REF_KEY: ref,
        }))
        price = dict(self._ad_hoc_price(params, unit_amount, currency), custom_data=self._custom_data(tid, ref))
        body = {
            "effective_from": EFFECTIVE_IMMEDIATELY, "on_payment_failure": CHARGE_ON_PAYMENT_FAILURE,
            "items": [{"quantity": 1, "price": price}],
        }
        try:
            await self._paddle_http("POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/charge", json=body)
        except GatewayUnavailable as e:
            return await self._off_session_unknown(tid, e)
        except KirakException as e:
            decline_code = self._error_code(e) or e.code
            await self.update_unless_settled(tid, {
                "payment_status": "failed",
                "ipn_dump": {"error_status": e.details.get("status"), "decline_code": decline_code, "subscription_id": sub_id},
            })
            return self._off_session_result(tid, "failed", None, decline_code)
        await self.update_unless_settled(tid, {"payment_status": "processing", "ipn_dump": {"subscription_id": sub_id}})
        return self._off_session_result(tid, "processing", None)

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify the Paddle-Signature, skip a repeat delivery, then dispatch."""
        event = self._verify_webhook(params.get("payload", b""), params.get("headers") or {})
        event_id = event.get("event_id", "")
        event_type = event.get("event_type", "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"

        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[PADDLE] Duplicate webhook event skipped: {event_id}")
            return create_success_response(data={
                "message": "Duplicate event, already processed",
                "event_type": event_type,
                "already_processed": True,
            })

        result = await self._dispatch_event(event)
        if result.get("success") is False:
            raise KirakException(
                result.get("error", "Webhook event processing failed"),
                code="WEBHOOK_EVENT_PROCESSING_FAILED",
                status_code=500,
                details={"event_type": event_type},
            )
        result.setdefault("event_type", event_type)
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, event_type)
        return create_success_response(data=result)

    # ------------------------------------------------------------------
    # Webhook verification & dispatch
    # ------------------------------------------------------------------

    def _verify_webhook(self, payload: Any, headers: dict[str, str]) -> dict[str, Any]:
        """Check Paddle-Signature (HMAC-SHA256 of "ts:raw body"; any h1 may match during
        secret rotation).

        There is no freshness window on ts: Paddle retries a delivery for up to 3 days
        and does not document re-signing a retry, so a window could reject every retry.
        Replays are covered by webhook_events dedup on the event id.
        """
        if not self.webhook_secret:
            self.logger.error("[PADDLE] webhook_secret is not configured")
            raise KirakException(
                "Webhook secret not configured", code="WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500,
            )
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        received = {name.lower(): value for name, value in headers.items()}
        ts, signatures = self._parse_signature(received.get(self.WEBHOOK_SIGNATURE_HEADER) or "")
        if not ts or not signatures:
            self.logger.warning("[PADDLE] Missing or malformed Paddle-Signature header")
            raise KirakException(
                "Missing or malformed Paddle-Signature header", code="MISSING_WEBHOOK_SIGNATURE", status_code=400,
            )
        expected = hmac.new(
            self.webhook_secret.encode("utf-8"), ts.encode("utf-8") + b":" + payload, hashlib.sha256,
        ).hexdigest()
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        expected_bytes = expected.encode("ascii")
        if not any(hmac.compare_digest(expected_bytes, s.encode("utf-8")) for s in signatures):
            self.logger.warning("[PADDLE] Webhook signature verification failed")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    @staticmethod
    def _parse_signature(header: str) -> tuple[str, list[str]]:
        """ "ts=<unix>;h1=<hex>[;h1=<hex>...]" -> (ts, [h1, ...])."""
        ts = ""
        signatures: list[str] = []
        for part in header.split(";"):
            key, _, value = part.strip().partition("=")
            if key == "ts":
                ts = value
            elif key == "h1" and value:
                signatures.append(value)
        return ts, signatures

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event.get("event_type", "")
        handlers = {
            "transaction.completed": self._on_transaction_completed,
            "transaction.payment_failed": self._on_payment_failed,
            "transaction.canceled": self._on_transaction_canceled,
            "adjustment.created": self._on_adjustment_created,
            "adjustment.updated": self._on_adjustment_updated,
            "subscription.created": self._on_subscription,
            "subscription.activated": self._on_subscription,
            "subscription.updated": self._on_subscription,
            "subscription.trialing": self._on_subscription,
            "subscription.paused": self._on_subscription,
            "subscription.resumed": self._on_subscription,
            "subscription.past_due": self._on_subscription,
            "subscription.canceled": self._on_subscription,
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[PADDLE] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        try:
            return await handler(event.get("data") or {})
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Paddle redelivers.
            self.logger.error(f"[PADDLE] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_transaction_completed(self, transaction: dict[str, Any]) -> dict[str, Any]:
        """Branch on origin first: renewals and other subscription billings inherit the
        subscription's custom_data, which names the initial transaction's row."""
        origin = transaction.get("origin")
        if origin == RENEWAL_ORIGIN:
            return await self._on_renewal(transaction, RENEWAL_TYPE, RENEWAL_EVENT)
        if origin == UPDATE_ORIGIN:
            # A plan-change proration: recorded, but no neutral event fits it.
            return await self._on_renewal(transaction, UPDATE_CHARGE_TYPE, f"transaction.completed.{UPDATE_ORIGIN}")
        if origin == CHARGE_ORIGIN:
            row = await self._charge_transaction(transaction)
        elif origin in CHECKOUT_ORIGINS:
            row = await self._own_transaction(transaction)
        else:
            # A payment-method change: never completes the subscription's initial row.
            self.logger.info(f"[PADDLE] Transaction {transaction.get('id')} with origin {origin} not handled")
            return {**FOREIGN_RESULT, "message": f"Transaction origin {origin} not handled"}
        if row is None:
            return dict(FOREIGN_RESULT)
        currency, amount, net_amount = self._totals(transaction)
        mismatch = await self._amount_mismatch(
            row, self._from_gateway_amount_lenient(self._price_total(transaction), currency), currency,
            {"transaction_id": transaction["id"], "ipn_dump": {
                "paddle_transaction_id": transaction["id"], "status": transaction.get("status"), "origin": origin,
            }},
        )
        if mismatch:
            return mismatch
        # The grand total covers every unit, so the row becomes 1 x total (amount x quantity
        # stays what was charged); the quantity ordered is kept in ipn_dump.
        data: dict[str, Any] = {
            "transaction_id": transaction["id"], "payment_status": "completed", "amount": amount,
            "net_amount": net_amount, "currency": currency, "quantity": 1,
            "ipn_dump": {
                "paddle_transaction_id": transaction["id"], "status": transaction.get("status"), "origin": origin,
                "customer_id": transaction.get("customer_id"), "subscription_id": transaction.get("subscription_id"),
                "quantity": int(row.get("quantity") or 1),
            },
        }
        if transaction.get("subscription_id"):
            data["subscription_id"] = transaction["subscription_id"]
        first = await self.claim_completion(row["id"], data)
        result: dict[str, Any] = {
            "success": True, "message": "Payment completed", "transaction_id": row["id"],
            "payment_status": "completed", "user_id": row.get("user_id"), "amount": amount, "currency": currency,
        }
        if not first:
            result["already_processed"] = True
        return result

    async def _on_renewal(self, transaction: dict[str, Any], row_type: str, event_type: str) -> dict[str, Any]:
        """A subscription billing (a renewal, or a plan-change proration): a new row of
        row_type, one per Paddle transaction id. A renewal also sets the subscriptions
        row's amount, before the row that marks it done, so a failure is retried."""
        txn_id = transaction.get("id")
        sub_id = transaction.get("subscription_id")
        if not txn_id or not sub_id:
            return dict(FOREIGN_RESULT)
        initial = await self._subscription_origin_row(transaction)
        if initial is None:
            return dict(FOREIGN_RESULT)
        currency, amount, net_amount = self._totals(transaction)
        result: dict[str, Any] = {
            "success": True, "subscription_id": sub_id, "payment_status": "completed",
            "user_id": initial.get("user_id"), "amount": amount, "currency": currency, "event_type": event_type,
        }
        recorded = await self._row_by_paddle_id(txn_id)
        if recorded is not None:
            return {**result, "message": "Payment already recorded", "transaction_id": recorded["id"], "already_processed": True}
        if row_type == RENEWAL_TYPE:
            await self._kirak_update(
                "subscriptions", where={"subscription_id": sub_id, "payment_service": self.instance_name},
                data={"amount": amount, "net_amount": net_amount},
            )
        created = await self._kirak_create("transactions", {
            "user_id":          initial["user_id"],
            "payment_email":    initial.get("payment_email", ""),
            "payment_status":   "completed",
            "transaction_id":   txn_id,
            "transaction_type": row_type,
            "subscription_id":  sub_id,
            "quantity":         1,
            "amount":           amount,
            "net_amount":       net_amount,
            "currency":         currency,
            "payment_service":  self.instance_name,
            "payment_meta":     {},
            "ipn_dump":         {"paddle_transaction_id": txn_id, "subscription_id": sub_id, "origin": transaction.get("origin")},
        })
        return {**result, "message": "Subscription payment recorded", "transaction_id": (created.get("data") or {}).get("id")}

    async def _on_subscription(self, subscription: dict[str, Any]) -> dict[str, Any]:
        """Save the subscriptions row from any subscription.* event (each carries the whole
        entity). The event reported follows the stored status, not the event name, so a
        subscription.updated that moves to past_due reports subscription_past_due.

        Events are applied in the order received (the subscriptions model has no field to
        order them by), except that CANCELED is final. A delivery that changes neither
        status, plan nor quantity reports no event; a new billing period alone is written.
        """
        sub_id = subscription.get("id")
        status = self._status(subscription)
        if not sub_id or not status:
            raise ValueError(f"Subscription event without id or status: {sub_id}")
        existing = await self._subscription_row(sub_id)
        initial = None
        if existing is None:
            initial = await self._subscription_start_row(subscription)
            if initial is None:
                return dict(FOREIGN_RESULT)
        item = (subscription.get("items") or [{}])[0]
        data: dict[str, Any] = {
            "status": status,
            "cancel_at_period_end": (subscription.get("scheduled_change") or {}).get("action") == SCHEDULED_CANCEL,
        }
        if (item.get("price") or {}).get("id"):
            data["plan_id"] = item["price"]["id"]
        if item.get("quantity"):
            data["quantity"] = int(item["quantity"])
        expires_on = self._period_end(subscription)
        owner = existing or initial
        result: dict[str, Any] = {
            "success": True, "subscription_id": sub_id, "subscription_status": status, "user_id": owner.get("user_id"),
            "event_type": SUBSCRIPTION_STATUS_EVENTS.get(status, SUBSCRIPTION_CHANGED_EVENT),
        }
        if existing is None:
            await self._kirak_create("subscriptions", {
                "user_id":         initial["user_id"],
                "payment_service": self.instance_name,
                "subscription_id": sub_id,
                "payment_email":   initial.get("payment_email", ""),
                "plan_id":         data.get("plan_id", ""),
                "quantity":        data.get("quantity", 1),
                "amount":          initial.get("amount") or 0,
                "net_amount":      initial.get("net_amount") or initial.get("amount") or 0,
                "currency":        (subscription.get("currency_code") or initial.get("currency") or "").upper() or None,
                "status":          status,
                "expires_on":      expires_on,
                "cancel_at_period_end": data["cancel_at_period_end"],
            })
            return {**result, "message": "Subscription saved", "transaction_id": initial["id"]}
        if existing.get("status") == CANCELED_STATUS:
            return {**result, "message": "Subscription already canceled", "already_processed": True}
        # A row from before the cancel_at_period_end column reads None: the same as false.
        changed = any((bool(existing.get(key)) if isinstance(value, bool) else existing.get(key)) != value
                      for key, value in data.items())
        if expires_on:
            data["expires_on"] = expires_on
        if changed or expires_on:
            await self._kirak_update(
                "subscriptions", where={"subscription_id": sub_id, "payment_service": self.instance_name}, data=data,
            )
        if not changed:
            return {**result, "message": "Subscription unchanged", "already_processed": True}
        return {**result, "message": "Subscription updated"}

    def _period_end(self, subscription: dict[str, Any]) -> Optional[datetime]:
        """current_billing_period.ends_at (null while paused or canceled), else next_billed_at,
        as an aware datetime."""
        value = ((subscription.get("current_billing_period") or {}).get("ends_at")) or subscription.get("next_billed_at")
        return self._parse_rfc3339(value, f"billing date on subscription {subscription.get('id')}")

    async def _on_payment_failed(self, transaction: dict[str, Any]) -> dict[str, Any]:
        """Not final: the checkout stays open and the customer may retry, so nothing is
        written and no event is reported. transaction.canceled is the final failure."""
        self.logger.info(f"[PADDLE] Payment attempt failed for {transaction.get('id')}; transaction still payable")
        return {"success": True, "message": "Payment attempt failed; transaction still payable"}

    async def _on_transaction_canceled(self, transaction: dict[str, Any]) -> dict[str, Any]:
        """Final failure of a checkout transaction or of a charge_off_session charge."""
        origin = transaction.get("origin")
        if origin == CHARGE_ORIGIN:
            row = await self._charge_transaction(transaction)
        elif origin in CHECKOUT_ORIGINS:
            row = await self._own_transaction(transaction)
        else:
            return dict(FOREIGN_RESULT)
        if row is None:
            return dict(FOREIGN_RESULT)
        # FAILED is not settled, so a repeat would write it again: skip the same cancellation.
        repeat = row.get("payment_status") == "failed" and row.get("transaction_id") == transaction["id"]
        written = not repeat and await self.update_unless_settled(row["id"], {
            "transaction_id": transaction["id"], "payment_status": "failed",
            "ipn_dump": {"paddle_transaction_id": transaction["id"], "status": transaction.get("status")},
        })
        if not written:
            return {
                "success": True, "message": "Transaction already settled", "transaction_id": row["id"],
                "already_processed": True,
            }
        return {
            "success": True, "message": "Transaction canceled", "transaction_id": row["id"],
            "payment_status": "failed", "user_id": row.get("user_id"),
        }

    async def _on_adjustment_created(self, adjustment: dict[str, Any]) -> dict[str, Any]:
        """A new refund (pending, or approved at once) or chargeback. Adjustments carry no
        custom_data, so the row is found by the Paddle transaction id stored on it."""
        action = adjustment.get("action")
        if action not in (REFUND_ACTION, CHARGEBACK_ACTION):
            self.logger.info(f"[PADDLE] Adjustment {adjustment.get('id')} action {action} not handled")
            return {"success": True, "message": f"Adjustment action {action} not handled"}
        row = await self._row_by_paddle_id(adjustment.get("transaction_id"))
        if row is None:
            return dict(FOREIGN_RESULT)
        if action == CHARGEBACK_ACTION:
            return self._chargeback_result(adjustment, row)
        status = adjustment.get("status")
        if status == ADJUSTMENT_PENDING:
            return {
                "success": True, "message": "Refund pending approval", "refund_id": adjustment.get("id"),
                "transaction_id": row["id"], "user_id": row.get("user_id"), "event_type": REFUND_PENDING_EVENT,
            }
        return await self._refund_status_changed(adjustment, row)

    async def _on_adjustment_updated(self, adjustment: dict[str, Any]) -> dict[str, Any]:
        """Only a refund's approval is reported; any other change (a later chargeback status,
        a refund still pending, rejected or reversed) reports nothing."""
        if adjustment.get("action") != REFUND_ACTION:
            return {"success": True, "message": f"Adjustment {adjustment.get('id')} updated"}
        row = await self._row_by_paddle_id(adjustment.get("transaction_id"))
        if row is None:
            return dict(FOREIGN_RESULT)
        return await self._refund_status_changed(adjustment, row)

    async def _refund_status_changed(self, adjustment: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        status = adjustment.get("status")
        if status == ADJUSTMENT_APPROVED:
            return await self._record_approved_refund(adjustment, row)
        self.logger.info(f"[PADDLE] Refund {adjustment.get('id')} is {status}; no refund recorded")
        return {"success": True, "message": f"Refund {status}", "refund_id": adjustment.get("id"), "transaction_id": row["id"]}

    def _chargeback_result(self, adjustment: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """Reported as a notification; the row is not changed (a non-settled DISPUTED status
        would let a late completion event rewrite it)."""
        currency, amount = self._adjustment_amount(adjustment, row)
        return {
            "success": True, "message": "Chargeback reported", "dispute_id": adjustment.get("id"),
            "dispute_status": adjustment.get("status"), "transaction_id": row["id"], "user_id": row.get("user_id"),
            "amount": amount, "currency": currency, "event_type": CHARGEBACK_EVENT,
        }

    async def _record_approved_refund(self, adjustment: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        if row.get("payment_status") not in SETTLED_STATUSES:
            # Delivery order is not guaranteed: recording it now would settle the row and turn
            # the later transaction.completed into a repeat. Fail so Paddle redelivers.
            raise RuntimeError(f"Refund {adjustment.get('id')} arrived before transaction {row['id']} completed")
        currency, amount = self._adjustment_amount(adjustment, row)
        # Running total over the refunds already recorded, so refunds arriving out of order
        # never move a REFUNDED row back to PARTIALLY_REFUNDED.
        already_refunded = await self._refunded_amount(row, exclude_refund_id=adjustment.get("id"))
        status = "refunded" if already_refunded + amount >= self._charged_total(row) else "partially_refunded"
        if row.get("payment_status") == "refunded":
            status = "refunded"
        recorded = await self._record_refund(
            row["id"], adjustment.get("id"), amount,
            {"refund_id": adjustment.get("id"), "status": adjustment.get("status"), "amount": amount, "currency": currency},
            payment_status=status,
        )
        if not recorded:
            return {
                "success": True, "message": "Refund already processed", "refund_id": adjustment.get("id"),
                "already_processed": True,
            }
        return {
            "success": True, "message": "Refund recorded", "refund_id": adjustment.get("id"),
            "transaction_id": row["id"], "payment_status": status, "user_id": row.get("user_id"),
            "amount": amount, "currency": currency, "event_type": REFUND_APPROVED_EVENT,
        }

    # ------------------------------------------------------------------
    # Transaction helpers
    # ------------------------------------------------------------------

    def _totals(self, transaction: dict[str, Any]) -> tuple[str, int, int]:
        """(currency, grand total, earnings) in Kirak minor units. earnings is null at Paddle
        until completion; the grand total stands in for it then."""
        totals = (transaction.get("details") or {}).get("totals") or {}
        currency = (totals.get("currency_code") or transaction.get("currency_code") or "").upper()
        amount = self._from_gateway_amount_lenient(totals["grand_total"], currency)
        earnings = totals.get("earnings")
        net_amount = self._from_gateway_amount_lenient(earnings, currency) if earnings is not None else amount
        return currency, amount, net_amount

    def _price_total(self, transaction: dict[str, Any]) -> Optional[int]:
        """What the items' prices bill (unit price x quantity, in Paddle's units), before
        discount and before tax is added; None when an item has no unit price. Not
        details.totals.subtotal: that excludes the tax a tax-inclusive price contains."""
        total = 0
        for item in transaction.get("items") or []:
            unit_amount = ((item.get("price") or {}).get("unit_price") or {}).get("amount")
            if unit_amount is None:
                return None
            total += int(unit_amount) * int(item.get("quantity") or 1)
        return total or None

    def _adjustment_amount(self, adjustment: dict[str, Any], row: dict[str, Any]) -> tuple[str, int]:
        totals = adjustment.get("totals") or {}
        currency = (totals.get("currency_code") or adjustment.get("currency_code") or row.get("currency") or "").upper()
        return currency, self._from_gateway_amount_lenient(totals["total"], currency)

    async def _row_by_paddle_id(self, txn_id: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a Paddle transaction id, or None."""
        if not txn_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": txn_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    def _custom_data(self, tid: str, ref: str) -> dict[str, str]:
        """The tag a Paddle object carries back to its row: the row id, this instance and
        the row's random kirak_ref (see _custom_data_row)."""
        return {"kirak_transaction_id": str(tid), "kirak_instance": self.instance_name, KIRAK_REF_KEY: ref}

    async def _custom_data_row(self, transaction: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The row custom_data names, when custom_data is this instance's own tag and
        carries the row's kirak_ref: other software on the same Paddle account can set
        custom_data naming a row id and this instance (see _matches_kirak_ref)."""
        custom = transaction.get("custom_data") or {}
        if not isinstance(custom, dict) or custom.get("kirak_instance") != self.instance_name:
            return None
        reference = parse_uuid(custom.get("kirak_transaction_id"))
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "id": reference,
            "payment_service": self.instance_name,
        }, 1)
        if not rows or not self._matches_kirak_ref(rows[0], custom.get(KIRAK_REF_KEY)):
            return None
        return rows[0]

    async def _own_transaction(self, transaction: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The row this instance created for a checkout transaction, or None.

        Matched by the stored Paddle transaction id. custom_data is only a fallback, for a
        row that never stored one (initiate_payment's outcome was unknown); a row holding a
        different id is never taken.
        """
        row = await self._row_by_paddle_id(transaction.get("id"))
        if row is not None:
            return row
        row = await self._custom_data_row(transaction)
        if row is None or row.get("transaction_id"):
            return None
        return row

    async def _subscription_origin_row(self, transaction: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The row whose payment started a subscription: the one of this instance holding
        its subscription id (not a renewal). The inherited custom_data is not used: it can
        name any row of this instance, including a one-time payment."""
        rows = await self._kirak_fetch("transactions", {
            "subscription_id": transaction["subscription_id"],
            "transaction_type__not_in": [RENEWAL_TYPE, UPDATE_CHARGE_TYPE],
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _subscription_start_row(self, subscription: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The transaction that started a subscription, for a subscription event.

        Matched by the stored subscription id. A subscription event can arrive before the
        transaction.completed that stores it. The custom_data copied from the transaction
        then names a candidate: a subscription-type row of this instance, not settled, with
        no subscription id. It is bound only when it holds the Paddle transaction id that
        subscription.created reports as the one that created the subscription. Other
        subscription events carry no transaction_id, so for a candidate they raise and are
        redelivered until transaction.completed has stored the subscription id.
        """
        sub_id = subscription["id"]
        row = await self._subscription_origin_row({"subscription_id": sub_id})
        if row is not None:
            return row
        row = await self._custom_data_row(subscription)
        if (
            row is None or row.get("transaction_type") != SUBSCRIPTION_TYPE
            or row.get("payment_status") in SETTLED_STATUSES or row.get("subscription_id")
        ):
            return None
        creating_txn = subscription.get("transaction_id")
        if not creating_txn:
            raise RuntimeError(f"Subscription {sub_id} is not bound to a transaction yet; awaiting its completion")
        if row.get("transaction_id") != creating_txn:
            return None
        await self._kirak_update("transactions", where={"id": row["id"]}, data={"subscription_id": sub_id})
        return {**row, "subscription_id": sub_id}

    async def _subscription_row(self, sub_id: str) -> Optional[dict[str, Any]]:
        """This instance's subscriptions row, or None."""
        rows = await self._kirak_fetch("subscriptions", {
            "subscription_id": sub_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _charge_transaction(self, transaction: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The off-session row a subscription_charge transaction pays, or None.

        Matched by the stored Paddle transaction id (a redelivery after completion), else by
        the tag charge_off_session put in the charged price's custom_data: an off_session row
        of this instance with no Paddle id yet, charged on this very subscription. The
        transaction's own custom_data is the subscription's (the initial row) and is never
        used here.
        """
        row = await self._row_by_paddle_id(transaction.get("id"))
        if row is not None:
            return row
        sub_id = transaction.get("subscription_id")
        for item in transaction.get("items") or []:
            row = await self._custom_data_row({"custom_data": (item.get("price") or {}).get("custom_data")})
            if (
                row is not None and row.get("transaction_type") == OFF_SESSION_TYPE and not row.get("transaction_id")
                and sub_id and (row.get("payment_meta") or {}).get("subscription_id") == sub_id
            ):
                return row
        return None

    @staticmethod
    def _error_code(error: KirakException) -> Optional[str]:
        """The code of a Paddle error body ({"error": {"code": ...}})."""
        body = error.details.get("body")
        if not isinstance(body, dict):
            return None
        return (body.get("error") or {}).get("code")

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _paddle_http(
        self, method: str, path: str, *, json: Any = None, headers: Optional[dict[str, str]] = None,
    ) -> Any:
        """Call a Paddle API endpoint and return the entity under "data". Raises like
        http.request_json; a 2xx without "data" is an unknown outcome (GatewayUnavailable)."""
        request_headers = {**(headers or {}), **API_VERSION_HEADERS, "Authorization": f"Bearer {self._api_key}"}
        body = await http.request_json(
            self._http, method, self.base_url + path, error_code=PADDLE_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json, headers=request_headers,
        )
        if not isinstance(body, dict) or "data" not in body:
            raise GatewayUnavailable(PADDLE_CODE, "PADDLE returned a response without data")
        return body["data"]
