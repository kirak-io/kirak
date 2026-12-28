# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Square payment provider."""

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from typing import Any, Optional

import httpx
from square import Square
from square.core.api_error import ApiError
from square.environment import SquareEnvironment

from kirak.catalog.specs import payments as _specs
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, GatewayError
from kirak.core.provider_check import RESOURCE_NOT_FOUND, CheckResult, http_failure, http_get

from ..utils.constants import SUBSCRIPTION_CANCELED, SUBSCRIPTION_TRIALING
from ..utils.constants import DISPUTE_CLOSED, DISPUTE_LOST, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_FAILED, REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import (
    SupportsDisputes, SupportsOffSessionCharge, SupportsPause, SupportsPaymentMethods,
    SupportsSubscriptionLifecycle,
)
from ..utils import method_store
from ..utils.constants import REQUIRES_ACTION

# An off-session payment's reference_id is "kirak-<row id>-<random hex>": Square allows
# 40 characters, so the row id (a UUID) is written as 26 base32 characters, leaving 7 hex
# digits for the random part.
REFERENCE_SEPARATOR = "-"
REFERENCE_RANDOM_HEX = 7
REFERENCE_ID_CHARS = 26  # 16 bytes in base32, without its padding
# transaction_type of the rows a payment link checkout made (their order has line items).
CHECKOUT_TRANSACTION_TYPES = ("one_time", "subscription")
# Square subscription statuses and the scheduled action that ends one.
SQUARE_CANCELED = "CANCELED"
SUBSCRIPTION_ENDED_EVENT = "subscription.updated.canceled"
SQUARE_PAUSED = "PAUSED"
SQUARE_CANCEL_ACTION = "CANCEL"


class SquareProvider(
    PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsDisputes,
    SupportsPaymentMethods, SupportsOffSessionCharge,
):
    """
    Square implementation of PaymentProvider.

    Config keys: access_token and webhook_signature_key (secrets, from env);
    location_id (required), environment ("sandbox" default, or "production"),
    webhook_notification_url, success_url, cancel_url.
    """

    TYPE_NAME = "square"
    SECRET_FIELDS = _specs.SQUARE.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "x-square-hmacsha256-signature"
    SAVES_DURING_PAYMENT = True   # one-time checkouts only; a subscription checkout is a 501
    GATEWAY_FAILURES = (ApiError, httpx.RequestError)
    # No time window on the signed created_at: Square retries the original event for up
    # to 3 days. Repeats and replays are deduplicated on the event's event_id instead.
    # Square's Money object uses ISO 4217 minor units for every currency it supports
    # (developer.squareup.com/docs/build-basics/common-data-types/working-with-monetary-amounts,
    # developer.squareup.com/reference/square/enums/Currency; confirmed 2026-09-24) -- no overrides.
    MAJOR_UNITS = False
    # Square's payment and refund events fire for every status change, so the
    # status decides the hook: handle_webhook reports "payment.completed", "payment.failed"
    # or "refund.completed" for those (see _hook_event_type). order.updated never fires a
    # payment hook; the payment event is the source of truth.
    # PENDING: the start date is in the future; DEACTIVATED: Square stopped it (e.g. unpaid invoices)
    SUBSCRIPTION_STATUS_MAP = {"PENDING": SUBSCRIPTION_TRIALING, "DEACTIVATED": SUBSCRIPTION_CANCELED}
    REFUND_STATUS_MAP = {"COMPLETED": REFUND_SUCCEEDED, "REJECTED": REFUND_FAILED}
    DISPUTE_STATUS_MAP = {
        "EVIDENCE_REQUIRED": DISPUTE_NEEDS_RESPONSE,
        "INQUIRY_EVIDENCE_REQUIRED": DISPUTE_NEEDS_RESPONSE,
        "PROCESSING": DISPUTE_UNDER_REVIEW,
        "INQUIRY_PROCESSING": DISPUTE_UNDER_REVIEW,
        "ACCEPTED": DISPUTE_LOST,
        "INQUIRY_CLOSED": DISPUTE_CLOSED,
    }
    EVENT_MAP = {
        "payment.completed": "payment_completed",
        "payment.failed": "payment_failed",
        "refund.completed": "refund_completed",
        "subscription.created": "subscription_updated",
        "subscription.updated": "subscription_updated",
        # Not a Square event: a subscription.updated that ended the subscription, reported as every provider does
        SUBSCRIPTION_ENDED_EVENT: "subscription_cancelled",
        "card.disabled": "payment_method_removed",
        "card.forgotten": "payment_method_removed",
    }
    # Square error codes meaning the buyer must verify (SCA) -- confirmed in Step 1.
    SCA_CODES = frozenset({"CARD_DECLINED_VERIFICATION_REQUIRED"})
    # Marks a Square payment's reference_id as ours, so unrelated Square traffic on the
    # same seller account (POS sales, invoices, another Kirak provider instance) with a
    # digit-only reference_id of its own cannot be mistaken for one of our transactions.
    REFERENCE_PREFIX = "kirak-"

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("access_token", "location_id")
        env = SquareEnvironment.PRODUCTION if config.get("environment") == "production" else SquareEnvironment.SANDBOX
        self._environment = env
        self.client = Square(environment=env, token=config["access_token"], timeout=self.gateway_timeout)
        self.location_id: str = config["location_id"]
        self.webhook_signature_key: str = config.get("webhook_signature_key", "")
        self.webhook_notification_url: str = config.get("webhook_notification_url", "")
        self.success_url: str = config.get("success_url", "/payment/success")
        self.cancel_url: str = config.get("cancel_url", "/payment/cancel")
        self.logger.info("[SQUARE] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        sandbox = self._environment is SquareEnvironment.SANDBOX
        return self._mode_result(sandbox, f"environment '{'sandbox' if sandbox else 'production'}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Reads the configured location: a valid token for this environment, and the location."""
        response = await http_get(f"{self._environment.value}/v2/locations/{self.location_id}", timeout=timeout,
                                  headers={"Authorization": f"Bearer {self.config['access_token']}"})
        if response.status_code == 404:
            return CheckResult.failed(RESOURCE_NOT_FOUND, f"Location '{self.location_id}' does not exist for this "
                                                          "access token")
        if not response.is_success:
            return http_failure(response, "Square")
        return CheckResult.ok(f"Square accepted the access token; location '{self.location_id}' exists")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Square payment link (one-time or subscription)."""
        user_id = params.get("user_id")
        if params.get("type") == "subscription":
            if params.get("save_payment_method"):
                raise KirakException(
                    "Square cannot save a card from a subscription checkout",
                    code="NOT_SUPPORTED", status_code=501,
                )
            return await self._create_subscription_link(user_id, params)
        return await self._create_payment_link(user_id, params)

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch a Square payment, or the payment of the order a return page names, and
        return its status."""
        payment_id = self._required_param(params, "payment_id")
        try:
            row = await super()._payment_row(payment_id)
            if row is not None:
                # An order id (what the row holds): verify the order's payment.
                payment_id = await self._order_payment_id(payment_id)
                if not payment_id:
                    return create_success_response(data={"status": None, "order_id": row.get("transaction_id")})
            result = await asyncio.to_thread(self.client.payments.get, payment_id=payment_id)
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            return create_success_response(data={"status": result.payment.status, "payment": vars(result.payment)})
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    async def _order_payment_id(self, order_id: str) -> Optional[str]:
        """The payment of a Square order (its first tender), or None while it has none."""
        result = await asyncio.to_thread(self.client.orders.get, order_id=order_id)
        tenders = (result.order.tenders if result.order else None) or []
        return tenders[0].payment_id if tenders else None

    async def _payment_row(self, payment_id: str) -> Optional[dict[str, Any]]:
        """The row holds the order id; verify_payment and refund_payment are also given
        the Square payment id, found through the payment's order or reference_id."""
        row = await super()._payment_row(payment_id)
        if row is not None:
            return row
        try:
            result = await asyncio.to_thread(self.client.payments.get, payment_id=payment_id)
        except ApiError:
            return None
        payment = result.payment
        if payment is None:
            return None
        tid = await self._payment_transaction({"order_id": payment.order_id, "reference_id": payment.reference_id})
        return await self._transaction(tid) if tid is not None else None

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Issue a refund via Square."""
        payment_id = self._required_param(params, "payment_id")
        try:
            amount_money = None
            if params.get("amount"):
                currency = (params.get("currency") or "GBP").upper()
                amount_money = {"amount": int(self._to_gateway_amount(int(params["amount"]), currency)), "currency": currency}
            # A retry must send the same key, derived from the caller's, not a fresh
            # random one -- a fresh key per call defeats Square's dedup, since Square
            # only recognizes a retry as a duplicate when the key matches.
            idempotency_key = self._gateway_idempotency_key("refund", payment_id, params) or str(uuid.uuid4())
            row = await super()._payment_row(payment_id)
            if row is not None:
                # An order id (what the row holds): Square refunds the order's payment.
                payment_id = (row.get("ipn_dump") or {}).get("payment_id") or await self._order_payment_id(payment_id)
                if not payment_id:
                    raise KirakException("The order has no payment to refund", code="SQUARE_ERROR", status_code=400)
            result = await asyncio.to_thread(self.client.refunds.refund_payment,
                idempotency_key=idempotency_key,
                payment_id=payment_id,
                amount_money=amount_money,
                reason=params.get("reason", ""),
            )
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            return create_success_response(data={"refund_id": result.refund.id, "status": result.refund.status})
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsPaymentMethods / SupportsOffSessionCharge
    # ------------------------------------------------------------------

    async def _square_customer_for(self, user_id: Any, email: str = "") -> str:
        row = await method_store.find_customer(self._crud, self.instance_name, user_id)
        if row:
            return row["gateway_customer_id"]
        result = await asyncio.to_thread(self.client.customers.create,
            idempotency_key=f"kirak-customer-{self.instance_name}-{user_id}",
            reference_id=str(user_id),
            email_address=email or None,
        )
        if result.errors:
            raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
        await method_store.save_customer(self._crud, self.instance_name, user_id, result.customer.id, email)
        return result.customer.id

    async def _save_square_card(self, user_id: Any, customer_id: str, source_id: str, idempotency_key: str, consent: dict[str, Any]):
        result = await asyncio.to_thread(self.client.cards.create,
            idempotency_key=idempotency_key,
            source_id=source_id,
            card={"customer_id": customer_id, "reference_id": str(user_id)},
        )
        if result.errors:
            raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
        card = result.card
        return await method_store.save_method(
            self._crud, self.instance_name, user_id, card.id, gateway_customer_id=customer_id,
            brand=str(card.card_brand or ""), last4=card.last4 or "",
            exp_month=card.exp_month, exp_year=card.exp_year, consent=consent,
        )

    async def attach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Save a card from a Web Payments SDK token."""
        user_id = params["user_id"]
        try:
            customer_id = await self._square_customer_for(user_id, params.get("payment_email", ""))
            row, _ = await self._save_square_card(
                user_id, customer_id, params["payment_method_token"], str(uuid.uuid4()), params["consent"]
            )
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)
        return create_success_response(data={"payment_method_id": row["id"], "gateway_method_id": row["gateway_method_id"]})

    async def detach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await asyncio.to_thread(self.client.cards.disable, card_id=params["method"]["gateway_method_id"])
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)
        if result.errors:
            raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
        return create_success_response(data={})

    async def set_default_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Square has no default card; the choice is kept only in payment_methods."""
        return create_success_response(data={})

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params["method"]
        gateway_amount = int(self._to_gateway_amount(params["amount"], params["currency"].upper()))
        # reference_id holds at most 40 characters: the row id (to find the row) and a
        # random part, saved on the row first (see _payment_transaction).
        suffix = uuid.uuid4().hex[:REFERENCE_RANDOM_HEX]
        tid = await self._save_off_session_transaction(
            dict(params, payment_meta={**(params.get("payment_meta") or {}), KIRAK_REF_KEY: suffix}),
        )
        try:
            result = await asyncio.to_thread(self.client.payments.create,
                idempotency_key=self._gateway_idempotency_key("off_session", suffix, params),
                source_id=method["gateway_method_id"],
                customer_id=method["gateway_customer_id"],
                amount_money={"amount": gateway_amount, "currency": params["currency"]},
                reference_id=f"{self.REFERENCE_PREFIX}{self._short_id(tid)}{REFERENCE_SEPARATOR}{suffix}",
                location_id=self.location_id,
                autocomplete=True,
                note=params.get("description") or params["name"],
            )
        except ApiError as e:
            if (e.status_code or 0) >= 500:
                # Outcome unknown: a Square 5xx may still have created/confirmed the
                # payment. Marking FAILED would invite a caller to retry with a new
                # idempotency_key and double-charge; leave it PROCESSING and let the
                # idempotency_key (already sent to Square) and the payment webhook
                # settle the real outcome.
                self.logger.warning(f"[SQUARE] charge_off_session ambiguous error (tid={tid}): {e}")
                await self.update_unless_settled(tid, {
                    "payment_status": "processing", "ipn_dump": {"error": str(e), "outcome": "unknown"},
                })
                return self._off_session_result(tid, "processing", None)
            code = (e.errors[0].code if e.errors else None) or "SQUARE_ERROR"
            status = REQUIRES_ACTION if code in self.SCA_CODES else "failed"
            await self.update_unless_settled(tid, {"payment_status": status, "ipn_dump": {"error_code": code}})
            decline_code = code if status == "failed" else None
            return self._off_session_result(tid, status, None, decline_code)
        except httpx.RequestError as e:
            # Network/connection errors and timeouts: outcome unknown, same handling as
            # a Square 5xx above.
            self.logger.warning(f"[SQUARE] charge_off_session ambiguous error (tid={tid}): {e}")
            await self.update_unless_settled(tid, {
                "payment_status": "processing", "ipn_dump": {"error": str(e), "outcome": "unknown"},
            })
            return self._off_session_result(tid, "processing", None)
        payment = result.payment
        # The payment webhook finds the row by order id (or reference_id) and completes it.
        await self.update_unless_settled(tid, {
            "transaction_id": payment.order_id or payment.id, "payment_status": "processing",
            "ipn_dump": {"payment_id": payment.id, "status": payment.status},
        })
        status = "completed" if payment.status == "COMPLETED" else "processing"
        return self._off_session_result(tid, status, payment.id)

    # ------------------------------------------------------------------
    # SupportsSubscriptionLifecycle
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Schedule a subscription for cancellation.

        Square's cancel endpoint always schedules the cancellation for the end of the
        current billing period -- there is no immediate-cancel variant, so
        params["at_period_end"] has no effect here (unlike Stripe/Razorpay). The
        subscription.updated webhook keeps payments_subscriptions in sync; the scheduled
        cancel is also recorded at once as cancel_at_period_end.
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            result = await asyncio.to_thread(self.client.subscriptions.cancel, subscription_id)
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            await self._set_cancel_at_period_end(subscription_id, True)
            return create_success_response(
                data={"subscription_id": result.subscription.id, "status": self._subscription_status(result.subscription.status)}
            )
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Swap a subscription to a different plan variation.

        Square subscriptions have no per-subscription quantity concept, so
        params["quantity"] is ignored (unlike Stripe/Razorpay). No local DB write:
        the subscription.updated webhook already keeps payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        try:
            result = await asyncio.to_thread(self.client.subscriptions.swap_plan, subscription_id, new_plan_variation_id=new_plan_id)
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            return create_success_response(
                data={"subscription_id": result.subscription.id, "status": self._subscription_status(result.subscription.status)}
            )
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsPause
    # ------------------------------------------------------------------

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pause a subscription starting at the next billing cycle (Square's default
        when no pause_effective_date is given).

        No local DB write: the subscription.updated webhook already keeps
        payments_subscriptions in sync (its PAUSED status is already handled there).
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            result = await asyncio.to_thread(self.client.subscriptions.pause, subscription_id)
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            return create_success_response(
                data={"subscription_id": result.subscription.id, "status": self._subscription_status(result.subscription.status)}
            )
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Make the subscription renew normally again: resume a paused one, and delete a scheduled
        CANCEL action. The subscription.updated webhook keeps payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            result = await asyncio.to_thread(self.client.subscriptions.get, subscription_id, include="actions")
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            subscription = result.subscription
            if subscription.status == SQUARE_CANCELED:
                raise self._subscription_ended(subscription_id)
            undid: list[str] = []
            status = subscription.status
            if status == SQUARE_PAUSED:
                resumed = await asyncio.to_thread(self.client.subscriptions.resume, subscription_id)
                if resumed.errors:
                    raise GatewayError("SQUARE_ERROR", str(resumed.errors), KIND_REJECTED)
                status = resumed.subscription.status
                undid.append("pause")
            for action in subscription.actions or []:
                if action.type != SQUARE_CANCEL_ACTION:
                    continue
                deleted = await asyncio.to_thread(self.client.subscriptions.delete_action, subscription_id, action.id)
                if deleted.errors:
                    raise GatewayError("SQUARE_ERROR", str(deleted.errors), KIND_REJECTED)
                undid.append("scheduled_cancel")
            if "scheduled_cancel" in undid:
                await self._set_cancel_at_period_end(subscription_id, False)
            return self._resumed(subscription_id, status, undid)
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsDisputes
    # ------------------------------------------------------------------

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieve a dispute/chargeback by its Square dispute id."""
        dispute_id = self._required_param(params, "dispute_id")
        try:
            result = await asyncio.to_thread(self.client.disputes.get, dispute_id)
            if result.errors:
                raise GatewayError("SQUARE_ERROR", str(result.errors), KIND_REJECTED)
            return create_success_response(
                data={"dispute_id": result.dispute.id, "status": result.dispute.state, "dispute": vars(result.dispute)}
            )
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    async def submit_dispute_evidence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Attach text evidence to a dispute and submit it for the cardholder's bank to review.

        params["evidence"] = {"evidence_text": ..., "evidence_type": ... (optional)}.
        Square also accepts file evidence (create_evidence_file), which needs a binary
        upload and does not fit this generic dict-based interface -- not supported here.
        """
        dispute_id = self._required_param(params, "dispute_id")
        evidence = params.get("evidence") or {}
        evidence_text = evidence.get("evidence_text")
        if not evidence_text:
            raise KirakException("evidence.evidence_text is required", code="MISSING_EVIDENCE_TEXT", status_code=400)
        try:
            created = await asyncio.to_thread(self.client.disputes.create_evidence_text,
                dispute_id,
                idempotency_key=str(uuid.uuid4()),
                evidence_text=evidence_text,
                evidence_type=evidence.get("evidence_type"),
            )
            if created.errors:
                raise KirakException(str(created.errors), code="SQUARE_ERROR", status_code=400)
            submitted = await asyncio.to_thread(self.client.disputes.submit_evidence, dispute_id)
            if submitted.errors:
                raise KirakException(str(submitted.errors), code="SQUARE_ERROR", status_code=400)
            return create_success_response(data={"dispute_id": submitted.dispute.id, "status": submitted.dispute.state})
        except ApiError as e:
            raise self._gateway_error("SQUARE_ERROR", e)

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify Square webhook signature and dispatch event."""
        payload: bytes = params.get("payload", b"")
        signature: str = params.get("signature", "")

        verification = await self._verify_webhook(payload, signature)
        event = verification["event"]
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = str(event.get("event_id") or "")
        if await self._kirak_event_already_processed(service, event_id):
            return create_success_response(data={
                "message": "Duplicate event, already processed", "event_type": self._hook_event_type(event),
                "square_event_type": event.get("type", ""), "already_processed": True,
            })
        result = await self._dispatch_event(event)
        if result.get("success") is False:
            raise KirakException(
                result.get("error", "Webhook event processing failed"),
                code="WEBHOOK_EVENT_PROCESSING_FAILED",
                status_code=500,
                details={"event_type": event.get("type", "")},
            )
        result.setdefault("event_type", self._hook_event_type(event))
        result.setdefault("square_event_type", event.get("type", ""))
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, event.get("type", ""))
        return create_success_response(data=result)

    @staticmethod
    def _hook_event_type(event: dict[str, Any]) -> str:
        """The event name EVENT_MAP is keyed on.

        Payment and refund events carry every status, not just the final ones, so they map
        to "payment.completed", "payment.failed" or "refund.completed" only for those
        statuses. Any other status keeps Square's own type, which has no hook.
        """
        event_type = event.get("type", "")
        data = (event.get("data") or {}).get("object", {})
        if event_type in ("payment.created", "payment.updated"):
            status = (data.get("payment") or {}).get("status")
            if status == "COMPLETED":
                return "payment.completed"
            if status == "FAILED":
                return "payment.failed"
        if event_type in ("refund.created", "refund.updated"):
            if (data.get("refund") or {}).get("status") == "COMPLETED":
                return "refund.completed"
        return event_type

    # ------------------------------------------------------------------
    # DB helpers -- all routed through CRUD engine so hooks fire
    # ------------------------------------------------------------------

    async def _save_transaction(self, data: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[SQUARE] Saving transaction: {data}")
        try:
            result = await self._kirak_create("transactions", {
                "user_id":          data["user_id"],
                "payment_email":    data.get("payment_email", ""),
                "payment_status":   data.get("payment_status", "pending"),
                "transaction_id":   data.get("transaction_id"),
                "transaction_type": data.get("transaction_type"),
                "quantity":         data.get("quantity", 1),
                "amount":           data.get("amount", 0),
                "net_amount":       data.get("net_amount", 0),
                "currency":         data.get("currency"),
                "payment_service":  self.instance_name,
                "payment_meta":     data.get("payment_meta", {}),
                "ipn_dump":         data.get("ipn_dump", {}),
            })
            tid = result.get("data", {}).get("id")
            self.logger.info(f"[SQUARE] Transaction saved, id={tid}")
            return {"success": True, "transaction_id": tid}
        except Exception as e:
            self.logger.error(f"[SQUARE] DB save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        try:
            update_data: dict[str, Any] = {
                "payment_status": data.get("payment_status", "pending"),
                "ipn_dump":       data.get("ipn_dump", {}),
            }
            if data.get("square_order_id"):
                update_data["transaction_id"] = data["square_order_id"]
            await self._kirak_update("transactions", where={"id": tid}, data=update_data)
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[SQUARE] DB update error (id={tid}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _save_subscription(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            rows = await self._kirak_fetch("subscriptions", {"subscription_id": data["subscription_id"]}, 1)
            if rows:
                await self._kirak_update("subscriptions",
                    where={"subscription_id": data["subscription_id"]},
                    data={"status": data["status"], "plan_id": data.get("plan_id", "")},
                )
                sid = rows[0]["id"]
            else:
                result = await self._kirak_create("subscriptions", {
                    "user_id":         data["user_id"],
                    "payment_service": self.instance_name,
                    "subscription_id": data["subscription_id"],
                    "payment_email":   data.get("payment_email", ""),
                    "plan_id":         data.get("plan_id", ""),
                    "currency":        data.get("currency"),
                    "status":          data["status"],
                })
                sid = result.get("data", {}).get("id")
            return {"success": True, "subscription_id": sid}
        except Exception as e:
            self.logger.error(f"[SQUARE] Subscription save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction_complete(self, tid: str, data: dict[str, Any], email: str = "", extra: Optional[dict[str, Any]] = None, once: bool = False) -> dict[str, Any]:
        """Write the transaction. With once=True the write only happens if the payment was
        not already completed, and the result carries "first" (see claim_completion)."""
        try:
            update_data: dict[str, Any] = {
                "payment_status": data.get("payment_status", "pending"),
                "ipn_dump":       data.get("ipn_dump", {}),
            }
            if email:
                update_data["payment_email"] = email
            if extra:
                update_data.update(extra)
            if once:
                return {"success": True, "first": await self.claim_completion(tid, update_data)}
            await self._kirak_update("transactions", where={"id": tid}, data=update_data)
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[SQUARE] DB complete-update error (id={tid}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _lookup_transaction_by_order(self, order_id: str) -> Optional[str]:
        """This instance's row holding a Square order id, or None (never a lookup by a
        missing id, which would match rows without one)."""
        if not order_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": order_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0]["id"] if rows else None

    # ------------------------------------------------------------------
    # Payment creation
    # ------------------------------------------------------------------

    async def _create_payment_link(self, user_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[SQUARE] Creating payment link for user={user_id}")
        db_tid = None
        try:
            currency = params.get("currency", "GBP").upper()
            # amount stays in Kirak's ISO minor units for the stored row; only the
            # value Square itself receives (gateway_amount) is converted (F1c).
            amount = int(params["amount"])
            gateway_amount = int(self._to_gateway_amount(amount, currency))
            quantity = int(params.get("quantity", 1))

            # 1. Persist pending transaction first, with the random reference the link's
            # idempotency key is derived from
            ref = self._new_kirak_ref()
            saved = await self._save_transaction({
                "user_id": user_id, "payment_email": params.get("payment_email", ""),
                "payment_status": "pending", "transaction_type": params["type"],
                "quantity": quantity, "amount": amount, "net_amount": amount,
                "currency": currency,
                "payment_meta": {
                    **params.get("payment_meta", {}),
                    **({"save_payment_method": True, "consent": params["consent"]} if params.get("save_payment_method") else {}),
                    KIRAK_REF_KEY: ref,
                },
                "ipn_dump": {},
            })
            if not saved["success"]:
                raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            # Derived from a caller-supplied key: a network-level retry of this call must
            # not create a second payment link at Square.
            idempotency_key = self._gateway_idempotency_key("payment_link", ref, params) or str(uuid.uuid4())

            # 2. Create the payment link from an order carrying the line item's quantity
            # (a quick_pay link charges one price once) and our reference_id; Square
            # creates that order for the link.
            link_result = await asyncio.to_thread(self.client.checkout.payment_links.create,
                idempotency_key=idempotency_key,
                order={
                    "location_id": self.location_id,
                    "reference_id": str(db_tid),
                    "line_items": [{
                        "quantity": str(quantity),
                        "base_price_money": {"amount": gateway_amount, "currency": currency},
                        "name": params["name"],
                        "note": params.get("description", ""),
                    }],
                },
                checkout_options={"redirect_url": self.success_url, "allow_tipping": False},
            )
            if link_result.errors:
                raise ApiError(link_result.errors)

            link_url = link_result.payment_link.url
            link_id = link_result.payment_link.id
            link_order_id = link_result.payment_link.order_id
            self.logger.info(f"[SQUARE] Payment link created: {link_id}, order: {link_order_id}")

            await self._update_transaction(db_tid, {
                "square_order_id": link_order_id,
                "ipn_dump": {
                    "payment_link_order_id": link_order_id,
                    "payment_link_id": link_id, "payment_link_url": link_url,
                    "reference_id": str(db_tid),
                },
            })

            return create_success_response(data={
                "url": link_url,
                "order_id": link_order_id,
                "transaction_id": db_tid,
                "reference": ref,
            })
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error("SQUARE_ERROR" if isinstance(e, ApiError) else "PAYMENT_LINK_ERROR", e)

    async def _variation_price(self, variation_id: str) -> dict[str, Any]:
        """The price money ({"amount", "currency"}) of a subscription plan variation's
        first phase: what Square charges, so what the link asks for and the row records."""
        result = await asyncio.to_thread(self.client.catalog.object.get, object_id=variation_id)
        data = getattr(result.object, "subscription_plan_variation_data", None) if result.object else None
        phases = (data.phases if data else None) or []
        phase = phases[0] if phases else None
        money = None
        if phase is not None:
            money = (phase.pricing.price_money if phase.pricing else None) or phase.recurring_price_money
        if money is None or money.amount is None:
            raise KirakException(
                f"Square plan variation {variation_id} has no fixed price for its first phase",
                code="SQUARE_PLAN_PRICE_UNKNOWN", status_code=400,
            )
        return {"amount": int(money.amount), "currency": str(money.currency)}

    async def _create_subscription_link(self, user_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[SQUARE] Creating subscription link for user={user_id}")
        db_tid = None
        try:
            variation_id = self._required_param(params, "subscription_plan_variation_id")
            # The plan variation's own price: Square requires the link's quick_pay price to
            # be it, and the row records it rather than the caller's amount.
            price = await self._variation_price(variation_id)
            currency = price["currency"].upper()
            amount = self._from_gateway_amount(price["amount"], currency)

            ref = self._new_kirak_ref()
            saved = await self._save_transaction({
                "user_id": user_id, "payment_email": params.get("payment_email", ""),
                "payment_status": "pending", "transaction_type": "subscription",
                "quantity": 1, "amount": amount, "net_amount": amount,
                "currency": currency,
                "payment_meta": {**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref},
                "ipn_dump": {"subscription_plan_variation_id": variation_id},
            })
            if not saved["success"]:
                raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            # The plan goes in checkout_options with a quick_pay item: create() has no
            # subscription_plan_id argument, so every subscription checkout raised a
            # TypeError.
            link_result = await asyncio.to_thread(self.client.checkout.payment_links.create,
                idempotency_key=self._gateway_idempotency_key("subscription_link", ref, params) or str(uuid.uuid4()),
                quick_pay={
                    "name": params.get("name") or "Subscription",
                    "price_money": price,
                    "location_id": self.location_id,
                },
                checkout_options={
                    "subscription_plan_id": variation_id, "redirect_url": self.success_url, "allow_tipping": False,
                },
            )
            if link_result.errors:
                raise ApiError(link_result.errors)

            link_url = link_result.payment_link.url
            link_id = link_result.payment_link.id
            order_id = link_result.payment_link.order_id
            self.logger.info(f"[SQUARE] Subscription link created: {link_id}")

            await self._update_transaction(db_tid, {
                "square_order_id": order_id,
                "ipn_dump": {
                    "order_id": order_id, "subscription_plan_variation_id": variation_id,
                    "payment_link_id": link_id, "payment_link_url": link_url,
                },
            })

            return create_success_response(data={
                "url": link_url,
                "order_id": order_id,
                "transaction_id": db_tid,
                "reference": ref,
            })
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error("SQUARE_ERROR" if isinstance(e, ApiError) else "SUBSCRIPTION_ERROR", e)

    # ------------------------------------------------------------------
    # Webhook verification & dispatch
    # ------------------------------------------------------------------

    async def _verify_webhook(self, payload: bytes, signature: str) -> dict[str, Any]:
        """
        Verify the Square webhook signature.

        Square computes: Base64(HMAC-SHA256(signature_key, notification_url + raw_body))
        and sends the result in the ``x-square-hmacsha256-signature`` header.
        """
        if not self.webhook_signature_key:
            self.logger.error("[SQUARE] webhook_signature_key is not configured")
            raise KirakException("Webhook signature key not configured", code="WEBHOOK_SIGNATURE_KEY_NOT_CONFIGURED", status_code=500)

        if not self.webhook_notification_url:
            self.logger.error("[SQUARE] webhook_notification_url is not configured")
            raise KirakException("Webhook notification URL not configured", code="WEBHOOK_NOTIFICATION_URL_NOT_CONFIGURED", status_code=500)

        if not signature:
            self.logger.warning("[SQUARE] Missing x-square-hmacsha256-signature header")
            raise KirakException("Missing webhook signature", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)

        try:
            message = self.webhook_notification_url.encode("utf-8") + payload
            expected = base64.b64encode(
                hmac.new(
                    self.webhook_signature_key.encode("utf-8"),
                    message,
                    hashlib.sha256,
                ).digest()
            ).decode("utf-8")

            if not hmac.compare_digest(expected, signature):
                self.logger.warning("[SQUARE] Webhook signature verification failed")
                raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)

            event = json.loads(payload.decode("utf-8"))
            return {"event": event}

        except KirakException:
            raise
        except json.JSONDecodeError as e:
            self.logger.error(f"[SQUARE] Webhook payload is not valid JSON: {e}")
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        except Exception as e:
            self.logger.error(f"[SQUARE] Webhook verification error: {e}", exc_info=True)
            raise KirakException(str(e), code="WEBHOOK_VERIFICATION_ERROR", status_code=400)

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event.get("type")
        event_data = event.get("data", {}).get("object", {})
        self.logger.debug(f"[SQUARE] Dispatching event: {event_type}")

        if event_type and event_type.startswith("payment."):
            event_data = event_data.get("payment", event_data)
        elif event_type and event_type.startswith("order."):
            event_data = event_data.get("order", event_data)
        elif event_type and event_type.startswith("subscription."):
            event_data = event_data.get("subscription", event_data)
        elif event_type and event_type.startswith("refund."):
            event_data = event_data.get("refund", event_data)
        elif event_type and event_type.startswith("card."):
            event_data = event_data.get("card", event_data)

        handlers = {
            "payment.created": self._on_payment_created,
            "payment.updated": self._on_payment_updated,
            "order.updated": self._on_order_updated,
            "refund.created": self._on_refund,
            "refund.updated": self._on_refund,
            "subscription.created": self._on_subscription_created,
            "subscription.updated": self._on_subscription_updated,
            "card.disabled": self._on_card_removed,
            "card.forgotten": self._on_card_removed,
            "card.updated": self._on_card_updated,
            "card.automatically_updated": self._on_card_updated,
        }
        handler = handlers.get(event_type)
        if not handler:
            return {"success": True, "message": f"Unhandled event: {event_type}"}

        return await handler(event_data)

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _short_id(tid: str) -> str:
        """A row id as REFERENCE_ID_CHARS lowercase base32 characters."""
        return base64.b32encode(uuid.UUID(tid).bytes).decode("ascii").rstrip("=").lower()

    @staticmethod
    def _row_id(short: str) -> Optional[str]:
        """The row id _short_id wrote, or None when short is not one."""
        if len(short) != REFERENCE_ID_CHARS:
            return None
        try:
            raw = base64.b32decode(short.upper() + "=" * (-len(short) % 8))
        except ValueError:
            return None
        return str(uuid.UUID(bytes=raw))

    async def _payment_transaction(self, payment: dict[str, Any]) -> Optional[str]:
        """The transaction for a payment: by order id (checkout links), else by the
        reference_id charge_off_session puts on the payment.

        The reference_id ("kirak-<row id>-<random>") is only trusted when it names a row
        of this instance holding that random part -- other Square traffic on the same
        seller account (POS sales, invoices, another Kirak provider instance) can carry
        a reference_id naming one of this instance's rows. One without the random part ("kirak-<row
        id>") predates it and is matched by id alone.
        """
        order_id = payment.get("order_id")
        if order_id:
            db_tid = await self._lookup_transaction_by_order(order_id)
            if db_tid is not None:
                return db_tid
        reference_id = str(payment.get("reference_id") or "")
        if not reference_id.startswith(self.REFERENCE_PREFIX):
            return None
        tid_text, _, suffix = reference_id[len(self.REFERENCE_PREFIX):].partition(REFERENCE_SEPARATOR)
        tid = self._row_id(tid_text)
        if not tid:
            return None
        rows = await self._kirak_fetch("transactions", {"id": tid, "payment_service": self.instance_name}, 1)
        if not rows or not self._matches_kirak_ref(rows[0], suffix):
            return None
        return tid

    async def _on_payment_created(self, payment: dict[str, Any]) -> dict[str, Any]:
        if payment.get("status") in ("COMPLETED", "FAILED"):
            # Delegate to the update handler: writing PROCESSING unconditionally below
            # would move a charge_off_session decline's FAILED/REQUIRES_ACTION row back
            # to PROCESSING; _on_payment_updated writes FAILED over FAILED and leaves a
            # REQUIRES_ACTION row as it is.
            return await self._on_payment_updated(payment)
        try:
            order_id = payment.get("order_id")
            db_tid = await self._payment_transaction(payment)
            if db_tid is None:
                # Other Square traffic on the seller account (POS sales, invoices): not ours.
                return dict(FOREIGN_RESULT)
            email = payment.get("buyer_email_address", "")
            fields: dict[str, Any] = {
                "payment_status": "processing",
                "ipn_dump": {
                    "payment_id": payment.get("id"), "order_id": order_id,
                    "status": payment.get("status"), "buyer_email": email,
                    "amount": payment.get("amount_money", {}).get("amount"),
                },
            }
            if email:
                fields["payment_email"] = email
            await self.update_unless_settled(db_tid, fields)
            return {"success": True, "message": "Payment creation recorded", "transaction_id": db_tid}
        except Exception as e:
            self.logger.error(f"[SQUARE] payment.created error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_payment_updated(self, payment: dict[str, Any]) -> dict[str, Any]:
        try:
            order_id = payment.get("order_id")
            db_tid = await self._payment_transaction(payment)
            if db_tid is None:
                return dict(FOREIGN_RESULT)

            # The payment_status every provider uses: an APPROVED payment is authorized, not captured yet
            status_map = {
                "APPROVED": "processing", "PENDING": "pending", "COMPLETED": "completed",
                "CANCELED": "failed", "FAILED": "failed",
            }
            status = status_map.get(payment.get("status", ""), payment.get("status", ""))
            email = payment.get("buyer_email_address", "")

            fields = {
                "payment_status": status,
                "ipn_dump": {
                    "payment_id": payment.get("id"), "order_id": order_id, "status": payment.get("status"),
                    "buyer_email": email, "receipt_url": payment.get("receipt_url"),
                    "amount": payment.get("amount_money", {}).get("amount"),
                    "currency": payment.get("amount_money", {}).get("currency"),
                },
            }
            result: dict[str, Any] = {"success": True, "message": "Payment update recorded", "transaction_id": db_tid}
            if status == "completed":
                row = await self._transaction(db_tid)
                if row.get("payment_status") not in SETTLED_STATUSES:
                    # Square repeats payment.updated: a settled row is a repeat, not checked again.
                    mismatch = await self._amount_mismatch(
                        row, await self._paid_amount(row, payment), fields["ipn_dump"].get("currency"),
                        {"ipn_dump": fields["ipn_dump"]},
                    )
                    if mismatch:
                        return mismatch
                result.update({"payment_status": "completed", "user_id": row.get("user_id")})
                card_note = await self._save_card_if_requested(db_tid, payment)
                if card_note:
                    fields["ipn_dump"] = {**fields["ipn_dump"], **card_note}
                recorded = await self._update_transaction_complete(db_tid, fields, email, once=True)
                if not recorded["success"]:
                    return recorded
                if fields["ipn_dump"].get("currency"):
                    result["currency"] = fields["ipn_dump"]["currency"].upper()
                if recorded["first"] is False:
                    # Square sends payment.updated repeatedly: the payment was already processed.
                    result["already_processed"] = True
            else:
                if status == "failed" and await self._awaits_verification(db_tid):
                    # The charge asked the buyer to verify (SCA): that is recoverable
                    # through the recovery checkout, not a decline.
                    return {"success": True, "message": "Kept REQUIRES_ACTION", "already_processed": True}
                if email:
                    fields["payment_email"] = email
                await self.update_unless_settled(db_tid, fields)
            return result
        except Exception as e:
            self.logger.error(f"[SQUARE] payment.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _paid_amount(self, row: dict[str, Any], payment: dict[str, Any]) -> Optional[int]:
        """What a completed payment paid for, in Kirak minor units, to check against the
        row: a checkout's order line items before tax and discounts (gross sales, which
        Square computes on its page), else the payment's own amount."""
        money = payment.get("amount_money") or {}
        currency = (money.get("currency") or row.get("currency") or "").upper() or None
        order_id = payment.get("order_id")
        if order_id and row.get("transaction_type") in CHECKOUT_TRANSACTION_TYPES:
            result = await asyncio.to_thread(self.client.orders.get, order_id=order_id)
            items = (result.order.line_items if result.order else None) or []
            gross = [i.gross_sales_money.amount for i in items if i.gross_sales_money and i.gross_sales_money.amount is not None]
            if gross:
                return self._from_gateway_amount_lenient(sum(gross), currency)
        return self._from_gateway_amount_lenient(money.get("amount"), currency)

    async def _awaits_verification(self, db_tid: str) -> bool:
        rows = await self._kirak_fetch("transactions", {"id": db_tid}, 1)
        return bool(rows) and rows[0].get("payment_status") == REQUIRES_ACTION

    async def _save_card_if_requested(self, db_tid: str, payment: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Keep the card of a completed checkout that asked for it. Runs before the
        completion claim.

        A definite failure (a 4xx from Square, or a result carrying .errors -- the card
        cannot be stored: a wallet payment, a payment older than 24h, etc.) must not
        block completion forever, since the payment itself did succeed -- it is logged
        and returned as a note for the caller to record on the completed row, instead of
        raising. Only an ambiguous outcome (a Square 5xx, or a connection/timeout error)
        raises, so the delivery is retried and the fixed idempotency key lets that retry
        pick up the same card without double-saving.
        """
        rows = await self._kirak_fetch("transactions", {"id": db_tid}, 1)
        row = rows[0] if rows else None
        meta = (row.get("payment_meta") or {}) if row else {}
        if not meta.get("save_payment_method"):
            return None
        if row and row.get("payment_status") in SETTLED_STATUSES:
            # A later payment.updated (e.g. a refund) for an already-completed payment:
            # the card was already handled by the delivery that first completed it.
            return None
        user_id = row["user_id"]
        try:
            customer_id = payment.get("customer_id") or await self._square_customer_for(user_id, payment.get("buyer_email_address", ""))
            await method_store.save_customer(self._crud, self.instance_name, user_id, customer_id)
            await self._save_square_card(user_id, customer_id, payment["id"], f"kirak-card-{payment['id']}", meta.get("consent") or {})
        except ApiError as e:
            if (e.status_code or 0) >= 500:
                raise
            code = (e.errors[0].code if e.errors else None) or "SQUARE_ERROR"
            self.logger.warning(f"[SQUARE] card could not be saved (tid={db_tid}): {e}")
            return {"card_save_error": code}
        except KirakException as e:
            # _square_customer_for/_save_square_card raise this when Square returns a
            # 200 response that itself carries .errors -- also a definite failure.
            self.logger.warning(f"[SQUARE] card could not be saved (tid={db_tid}): {e}")
            return {"card_save_error": e.code}
        return None

    async def _on_card_removed(self, card: dict[str, Any]) -> dict[str, Any]:
        try:
            row = await method_store.revoke_method(self._crud, self.instance_name, card.get("id"))
            if row is None:
                return {"success": True, "message": "Card was not active", "already_processed": True}
            return {"success": True, "message": "Card removed", "user_id": row["user_id"], "payment_method_id": row["id"]}
        except Exception as e:
            self.logger.error(f"[SQUARE] card removal error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_card_updated(self, card: dict[str, Any]) -> dict[str, Any]:
        try:
            await method_store.update_method_display(self._crud, self.instance_name, card.get("id"), {
                "brand": card.get("card_brand") or "", "last4": card.get("last_4") or "",
                "exp_month": card.get("exp_month"), "exp_year": card.get("exp_year"),
            })
            return {"success": True, "message": "Card updated"}
        except Exception as e:
            self.logger.error(f"[SQUARE] card update error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_order_updated(self, order: dict[str, Any]) -> dict[str, Any]:
        try:
            order_id = order.get("id")
            state = order.get("state")
            # By the order id stored on this instance's row, never by the order's
            # reference_id alone: other Square orders on the account carry their own.
            db_tid = await self._lookup_transaction_by_order(order_id)
            if db_tid is None:
                return dict(FOREIGN_RESULT)

            if state == "COMPLETED":
                # Only the payment event marks a transaction COMPLETED: it is the one that fires
                # the completed hook, and writing the status here would make it look like a repeat.
                return {"success": True, "message": "Order completed; the payment event sets the status"}

            state_map = {"OPEN": "pending", "CANCELED": "failed"}
            status = state_map.get(state, "pending")
            await self.update_unless_settled(db_tid, {
                "payment_status": status,
                "ipn_dump": {"order_state": state, "order_updated_at": order.get("updated_at")},
            })
            return {"success": True, "message": "Order update recorded"}
        except Exception as e:
            self.logger.error(f"[SQUARE] order.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_refund(self, refund: dict[str, Any]) -> dict[str, Any]:
        try:
            # A refund has its own order (the refund order): the payment it refunds is what
            # names the transaction. Looking the refund's order up failed every refund
            # with a 500, forever.
            row = await self._payment_row(refund["payment_id"]) if refund.get("payment_id") else None
            if row is None:
                # A refund of a payment Kirak did not take.
                return dict(FOREIGN_RESULT)
            db_tid = row["id"]
            if refund.get("status") != "COMPLETED":
                # A refund is requested as PENDING and settles later (refund.updated); it can
                # also end REJECTED or FAILED. Only a completed one changes the transaction.
                self.logger.info(f"[SQUARE] Refund {refund.get('id')} is {refund.get('status')}; transaction unchanged")
                return {"success": True, "message": "Refund not completed, nothing recorded"}

            refund_id = refund.get("id")
            amount_money = refund.get("amount_money", {})
            currency = (amount_money.get("currency") or "").upper() or None
            raw_amount = amount_money.get("amount")
            amount = self._from_gateway_amount_lenient(raw_amount, currency)
            recorded = await self._record_refund(
                db_tid, refund_id, amount,
                {"refund_id": refund_id, "status": refund.get("status"), "amount": amount},
            )
            if not recorded:
                # refund.created and refund.updated can both carry status COMPLETED for
                # one refund, and Square can also redeliver either outright.
                return {"success": True, "message": "Refund already processed", "refund_id": refund_id, "already_processed": True}
            return {
                "success": True, "message": "Refund recorded", "refund_id": refund_id, "transaction_id": db_tid,
                "user_id": row.get("user_id"),
            }
        except Exception as e:
            self.logger.error(f"[SQUARE] refund error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_subscription_created(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription.get("id")
            plan_id = subscription.get("plan_id")
            # Correlate to our transaction via the order_id Square embeds on the subscription
            order_id = subscription.get("order_id")
            db_tid = await self._lookup_transaction_by_order(order_id) if order_id else None
            if db_tid is None:
                # A subscription Kirak did not start: no event.
                return dict(FOREIGN_RESULT)
            row = await self._transaction(db_tid)
            # Store sub_id in subscription_id column so _on_subscription_updated can look it up
            # Not a payment status: the first payment completes this row (payment.updated).
            await self._kirak_update("transactions", where={"id": row["id"]}, data={
                "subscription_id": sub_id,
                "ipn_dump": {
                    "subscription_id": sub_id, "customer_id": subscription.get("customer_id"),
                    "plan_id": plan_id, "status": subscription.get("status"),
                },
            })
            # Square only reports a currency on the subscription itself when the price is
            # overridden; otherwise fall back to the pending transaction's own currency
            # (set from the caller's initiate_payment params, see _create_subscription_link).
            gateway_currency = (subscription.get("price_override_money") or {}).get("currency")
            currency = (gateway_currency or row.get("currency") or "").upper() or None
            await self._save_subscription({
                "user_id": row["user_id"],
                "subscription_id": sub_id,
                "payment_email": row.get("payment_email", ""),
                "plan_id": plan_id or "",
                "currency": currency,
                "status": (subscription.get("status") or "ACTIVE").upper(),
            })
            return {"success": True, "message": "Subscription creation recorded"}
        except Exception as e:
            self.logger.error(f"[SQUARE] subscription.created error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_subscription_updated(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription.get("id")
            status = subscription.get("status")
            # subscription_id column was set by _on_subscription_created
            rows = await self._kirak_fetch("transactions", {
                "subscription_id": sub_id,
                "payment_service": self.instance_name,
            }, 1) if sub_id else []
            if not rows:
                return dict(FOREIGN_RESULT)
            # The first payment's transaction keeps its own status: the subscription's is on the subscriptions row
            existing = await self._kirak_fetch("subscriptions", {"subscription_id": sub_id}, 1)
            if existing:
                # A scheduled cancel shows as a canceled_date while the subscription still runs.
                update_data: dict[str, Any] = {
                    "status": status,
                    "cancel_at_period_end": bool(subscription.get("canceled_date")) and status != SQUARE_CANCELED,
                }
                if subscription.get("plan_id"):
                    update_data["plan_id"] = subscription["plan_id"]
                await self._kirak_update("subscriptions", where={"subscription_id": sub_id}, data=update_data)
            result: dict[str, Any] = {"success": True, "message": "Subscription update recorded"}
            if self._subscription_status(status) == SUBSCRIPTION_CANCELED:
                result["event_type"] = SUBSCRIPTION_ENDED_EVENT
            return result
        except Exception as e:
            self.logger.error(f"[SQUARE] subscription.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
