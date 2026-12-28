# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Razorpay payment provider."""

import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Tuple

import razorpay
import requests

from kirak.catalog.specs import payments as _specs
from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_REJECTED, KIND_UNAVAILABLE
from kirak.core.provider_check import CREDENTIALS_MALFORMED, OFFLINE, CheckResult, http_failure, http_get

from ..utils.constants import (
    SUBSCRIPTION_CANCELED, SUBSCRIPTION_INCOMPLETE, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_TRIALING, SUBSCRIPTION_UNPAID,
)
from ..utils.constants import DISPUTE_NEEDS_RESPONSE
from ..providers.base import REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import (
    SupportsDisputes, SupportsOffSessionCharge, SupportsPause, SupportsPaymentMethods,
    SupportsSubscriptionLifecycle,
)
from ..utils import method_store
from ..utils.constants import OFF_SESSION_METADATA_KEY

# The code the Razorpay SDK's BadRequestError stands for; the exception carries only
# the message, so this is the decline_code a rejected recurring payment reports.
RAZORPAY_BAD_REQUEST = "BAD_REQUEST_ERROR"

# Used by the credential check, which calls the API directly (one request, no retries).
API_URL = "https://api.razorpay.com/v1"
KEY_ID_PREFIX = "rzp_"
TEST_KEY_ID_PREFIX = "rzp_test_"
# The description Razorpay gives (as a BAD_REQUEST_ERROR) when it refuses the key itself.
AUTH_FAILED_MESSAGE = "authentication failed"
# webhook_events key prefix of a delivery deduplicated on its signed body.
BODY_EVENT_PREFIX = "body-"
# Gateway subscription states: paused, and the ones that can no longer be resumed.
RAZORPAY_PAUSED_STATUS = "paused"
RAZORPAY_ENDED_STATUSES = ("cancelled", "completed", "expired")


class _TimeoutSession(requests.Session):
    """A requests session with a default timeout: the Razorpay SDK passes none, so a
    gateway that never answers would hang its thread for good."""

    def __init__(self, timeout: float):
        super().__init__()
        self._timeout = timeout

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self._timeout)
        return super().request(*args, **kwargs)


class RazorpayProvider(
    PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsDisputes,
    SupportsPaymentMethods, SupportsOffSessionCharge,
):
    """
    Razorpay implementation of PaymentProvider.

    Config keys: key_id, key_secret and webhook_secret (secrets, from env),
    success_url, cancel_url.
    """

    TYPE_NAME = "razorpay"
    SECRET_FIELDS = _specs.RAZORPAY.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "x-razorpay-signature"
    GATEWAY_FAILURES = (razorpay.errors.BadRequestError, razorpay.errors.GatewayError, razorpay.errors.ServerError)
    # Razorpay's amount is always the smallest currency unit (ISO 4217 minor units,
    # e.g. paise for INR; razorpay.com/docs/api/orders/create,
    # razorpay.com/docs/api/payments; confirmed 2026-09-24) -- no overrides.
    MAJOR_UNITS = False
    # pending: a renewal failed and Razorpay retries it; halted: the retries ran out (Stripe's unpaid);
    # authenticated: the mandate is in place and the first charge comes at start_at
    SUBSCRIPTION_STATUS_MAP = {
        "CREATED": SUBSCRIPTION_INCOMPLETE, "AUTHENTICATED": SUBSCRIPTION_TRIALING, "PENDING": SUBSCRIPTION_PAST_DUE,
        "HALTED": SUBSCRIPTION_UNPAID, "CANCELLED": SUBSCRIPTION_CANCELED, "COMPLETED": SUBSCRIPTION_CANCELED,
        "EXPIRED": SUBSCRIPTION_CANCELED,
    }
    REFUND_STATUS_MAP = {"PROCESSED": REFUND_SUCCEEDED}
    DISPUTE_STATUS_MAP = {"OPEN": DISPUTE_NEEDS_RESPONSE}
    EVENT_MAP = {
        "payment.captured": "payment_completed",
        "payment.failed": "payment_failed",
        "subscription.charged": "subscription_renewed",
        "subscription.activated": "subscription_updated",
        "subscription.updated": "subscription_updated",
        "subscription.pending": "subscription_past_due",
        "subscription.halted": "subscription_past_due",
        "subscription.paused": "subscription_updated",
        "subscription.resumed": "subscription_updated",
        "subscription.cancelled": "subscription_cancelled",
        "subscription.completed": "subscription_cancelled",
        "refund.created": "refund_completed",
        "payment_method.saved": "payment_method_saved",
        "token.cancelled": "payment_method_removed",
    }
    # First payment of a registration link, in paise, per method (Razorpay docs, Step 1).
    REGISTRATION_FIRST_AMOUNT = {"card": 100, "upi": 100, "emandate": 0, "nach": 0}
    DEFAULT_MAX_AMOUNT = 1000000   # paise; the mandate's per-charge ceiling when the caller gives none

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("key_id", "key_secret")
        self.client = razorpay.Client(
            session=_TimeoutSession(self.gateway_timeout), auth=(config["key_id"], config["key_secret"]),
        )
        self.key_id: str = config["key_id"]
        self.key_secret: str = config["key_secret"]
        self.webhook_secret: str = config.get("webhook_secret", "")
        self.success_url: str = config.get("success_url", "/payment/success")
        self.cancel_url: str = config.get("cancel_url", "/payment/cancel")

    def _check_offline(self) -> Optional[CheckResult]:
        if not self.key_id.startswith(KEY_ID_PREFIX):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"key_id does not start with {KEY_ID_PREFIX}",
                                      layer=OFFLINE)
        return self._mode_result(self.key_id.startswith(TEST_KEY_ID_PREFIX), "key_id")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{API_URL}/payments", params={"count": 1}, timeout=timeout,
                                  auth=(self.key_id, self.key_secret))
        if not response.is_success:
            return http_failure(response, "Razorpay", resource=False)
        return CheckResult.ok("Razorpay accepted the key (listed payments)")

    def _gateway_error_kind(self, error: Exception) -> str:
        """The SDK raises BadRequestError for every 4xx, including Razorpay refusing the
        key itself; only the former is the caller's fault."""
        if isinstance(error, razorpay.errors.BadRequestError) and AUTH_FAILED_MESSAGE not in str(error).lower():
            return KIND_REJECTED
        return KIND_UNAVAILABLE

    def _gateway_error_reason(self, error: Exception) -> Optional[str]:
        return str(error) or None

    def _error_code(self, error: Exception, fallback: str) -> str:
        """RAZORPAY_ERROR for an error Razorpay answered, else the operation's own code."""
        return "RAZORPAY_ERROR" if isinstance(error, self.GATEWAY_FAILURES) else fallback

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a payment link (one-time) or subscription."""
        user_id = params.get("user_id")
        if params.get("type") == "subscription":
            return await self._create_subscription(user_id, params)
        return await self._create_payment_link(user_id, params)

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch a Razorpay payment and return its status."""
        payment_id = self._required_param(params, "payment_id")
        try:
            payment = await asyncio.to_thread(self.client.payment.fetch, payment_id)
            return create_success_response(data={"status": payment.get("status"), "payment": payment})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Issue a refund via Razorpay."""
        payment_id = self._required_param(params, "payment_id")
        try:
            refund_data: dict[str, Any] = {}
            if params.get("amount"):
                currency = (params.get("currency") or "INR").upper()
                refund_data["amount"] = int(self._to_gateway_amount(int(params["amount"]), currency))
            kwargs: dict[str, Any] = {}
            key = self._gateway_idempotency_key("refund", payment_id, params)
            if key:
                # Protects the outbound call itself: a network-level retry of the same
                # request must not create a second refund at Razorpay. Razorpay scopes
                # idempotency to this header on the refund endpoint specifically.
                kwargs["headers"] = {"X-Refund-Idempotency": key}
            refund = await asyncio.to_thread(self.client.payment.refund, payment_id, refund_data, **kwargs)
            return create_success_response(data={"refund_id": refund.get("id"), "status": refund.get("status")})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsPaymentMethods / SupportsOffSessionCharge
    # ------------------------------------------------------------------

    async def start_payment_method_setup(self, params: dict[str, Any]) -> dict[str, Any]:
        """Registration link: the customer authorises a card, UPI or e-mandate token.

        The registration link create call has no way to attach an existing customer_id
        (it takes a nested "customer" object and Razorpay resolves/creates the customer
        itself -- see Step 1); the resulting customer_id comes back in the response and
        is saved here. The token itself is saved once the authorization payment webhook
        arrives (_on_registration_payment/_find_registration_link), matched by this
        link's own id (as the payment's invoice_id) rather than by customer_id alone,
        since a customer can have more than one registration link and Razorpay's
        token.confirmed does not report customer_id either.
        """
        user_id = params["user_id"]
        method = params.get("method", "card")
        try:
            link = await asyncio.to_thread(self.client.registration_link.create, {
                "customer": {
                    "name": params.get("customer_name", "Customer"),
                    "email": params.get("payment_email", ""),
                    "contact": params.get("customer_phone", ""),
                },
                "type": "link",
                "amount": self.REGISTRATION_FIRST_AMOUNT.get(method, 0),
                "currency": params.get("currency", "INR").upper(),
                "description": params.get("description", "Save a payment method"),
                "subscription_registration": {
                    "method": method,
                    "max_amount": int(params.get("max_amount", self.DEFAULT_MAX_AMOUNT)),
                },
                "email_notify": 1,
                "sms_notify": 1,
                "notes": {"user_id": str(user_id)},
            })
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)
        # One link's consent must stay with that link's own token -- a second setup (a
        # new link, possibly a new gateway customer_id) must not relabel an earlier
        # link's already-saved token with the new consent, so each link keeps its own
        # entry instead of a single "current" consent on the customer. Each Razorpay
        # customer id keeps its own row, so a link still open under an earlier id is
        # still matched when its payment arrives.
        existing = await method_store.find_customer(
            self._crud, self.instance_name, user_id, gateway_customer_id=link["customer_id"]
        )
        registration_links = dict(((existing or {}).get("meta") or {}).get("registration_links") or {})
        registration_links[link["id"]] = {
            "consent": params["consent"], "created_at": datetime.now(timezone.utc).isoformat(),
        }
        await method_store.save_customer(
            self._crud, self.instance_name, user_id, link["customer_id"], params.get("payment_email", ""),
            meta={"contact": params.get("customer_phone", ""), "registration_links": registration_links},
            per_gateway_customer=True,
        )
        return create_success_response(data={"url": link["short_url"], "registration_link_id": link["id"]})

    async def detach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params["method"]
        try:
            await asyncio.to_thread(self.client.token.delete, method["gateway_customer_id"], method["gateway_method_id"])
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)
        return create_success_response(data={})

    async def set_default_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Razorpay has no default token; the choice is kept only in payment_methods."""
        return create_success_response(data={})

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """Order + recurring payment on the saved token. Razorpay reports the result
        asynchronously: payment.captured / payment.authorized complete the row.

        Razorpay's order API takes no idempotency key; the operation's idempotency_key
        (already on the PENDING row from _save_off_session_transaction) is what a retry
        replays against, instead of creating a second order.
        """
        method = params["method"]
        gateway_amount = int(self._to_gateway_amount(params["amount"], params["currency"].upper()))
        ref = self._new_kirak_ref()
        tid = await self._save_off_session_transaction(
            dict(params, payment_meta={**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref}),
        )
        customer = await method_store.find_customer_by_gateway_id(
            self._crud, self.instance_name, method["gateway_customer_id"]
        ) or {}
        notes = {
            "db_transaction_id": str(tid), "user_id": str(params["user_id"]), OFF_SESSION_METADATA_KEY: "1",
            KIRAK_REF_KEY: ref,
        }
        try:
            order = await asyncio.to_thread(self.client.order.create, {
                "amount": gateway_amount, "currency": params["currency"],
                "receipt": f"kirak-{tid.replace('-', '')}",  # Razorpay allows 40 characters
                "notes": notes, "payment_capture": 1,
            })
        except (razorpay.errors.BadRequestError, razorpay.errors.ServerError, requests.exceptions.RequestException) as e:
            # No payment has been attempted yet, so an error here -- even an ambiguous
            # one -- is definitely not charged.
            await self.update_unless_settled(tid, {"payment_status": "failed", "ipn_dump": {"error": str(e)}})
            raise self._gateway_error("RAZORPAY_ERROR", e)
        try:
            payment = await asyncio.to_thread(self.client.payment.createRecurring, {
                "email": customer.get("email", ""),
                "contact": (customer.get("meta") or {}).get("contact", ""),
                "amount": gateway_amount, "currency": params["currency"],
                "order_id": order["id"], "customer_id": method["gateway_customer_id"],
                "token": method["gateway_method_id"], "recurring": "1",
                "description": params.get("description") or params["name"], "notes": notes,
            })
        except razorpay.errors.BadRequestError as e:
            # Razorpay rejected the payment: a decline, reported as a FAILED result
            # the way the other providers report theirs.
            await self.update_unless_settled(tid, {
                "payment_status": "failed",
                "ipn_dump": {"error_code": RAZORPAY_BAD_REQUEST, "error_description": str(e)},
            })
            return self._off_session_result(tid, "failed", None, RAZORPAY_BAD_REQUEST)
        except (razorpay.errors.ServerError, razorpay.errors.GatewayError, requests.exceptions.RequestException) as e:
            # Outcome unknown: the recurring payment may still have gone through at
            # Razorpay despite the error. Leave PROCESSING; the payment webhook settles
            # the real outcome instead of risking a double charge on retry.
            self.logger.warning(f"[RAZORPAY] charge_off_session ambiguous error (tid={tid}): {e}")
            await self.update_unless_settled(tid, {
                "payment_status": "processing",
                "ipn_dump": {"order_id": order["id"], "error": str(e), "outcome": "unknown"},
            })
            return self._off_session_result(tid, "processing", None)
        payment_id = payment.get("razorpay_payment_id")
        await self.update_unless_settled(tid, {
            "transaction_id": payment_id or order["id"], "payment_status": "processing",
            "ipn_dump": {"order_id": order["id"], "payment_id": payment_id},
        })
        return self._off_session_result(tid, "processing", payment_id)

    async def _find_registration_link(self, payment: dict[str, Any]) -> Optional[Tuple[dict, dict]]:
        """(customer, link) when this payment is a registration link's authorization
        payment: it has no subscription_id (a Razorpay subscription charge is settled
        by subscription.charged instead, not here), and its invoice_id is a key of the
        paying customer's meta.registration_links -- the ids start_payment_method_setup
        records (Razorpay's invoice-backed payments carry the source invoice's id as
        invoice_id; see Step 1 fix round 1).

        None for a subscription payment, an off-session charge (no invoice_id, since
        those go through order.create, not an invoice), an unknown customer, or an
        invoice_id that is not one of ours. The caller treats all of those as "not
        ours to handle here", never as a failure -- a payment this provider did not
        create is not this provider's problem, and failing it only causes Razorpay to
        retry a webhook nothing will ever resolve.
        """
        if payment.get("subscription_id"):
            return None
        invoice_id = payment.get("invoice_id")
        customer_id = payment.get("customer_id")
        if not invoice_id or not customer_id:
            return None
        customer = await method_store.find_customer_by_gateway_id(self._crud, self.instance_name, customer_id)
        if not customer:
            self.logger.info(f"[RAZORPAY] payment {payment.get('id')}: customer {customer_id} is not a Kirak customer")
            return None
        link = ((customer.get("meta") or {}).get("registration_links") or {}).get(invoice_id)
        if not link:
            self.logger.info(f"[RAZORPAY] payment {payment.get('id')}: invoice {invoice_id} is not a Kirak registration link")
            return None
        return customer, link

    def _token_is_confirmed(self, token: dict[str, Any]) -> bool:
        """Whether a token is usable yet. A card token carries no "recurring_details"
        at all (Razorpay's recurring-payments webhook docs show this field only on
        emandate/NACH/UPI mandates) and is usable as soon as its authorization payment
        succeeds. A mandate-style token needs recurring_details.status == "confirmed"
        -- "initiated", "rejected", "cancelled" and "paused" are all not yet usable
        (Razorpay docs, Step 1 fix round 1)."""
        recurring_details = token.get("recurring_details")
        if recurring_details is None:
            return True
        return recurring_details.get("status") == "confirmed"

    async def _on_registration_payment(self, payment: dict[str, Any], customer: dict[str, Any], link: dict[str, Any]) -> dict[str, Any]:
        """Save the token a registration link's authorization payment created. consent
        comes from this specific link (not the customer's latest setup), so a second
        setup's consent never gets attached to an earlier link's token. A mandate
        awaiting bank confirmation is saved PENDING -- not listed, not chargeable, not
        defaultable -- until token.confirmed activates it; a confirmed method (or a
        card/UPI token, which has no separate confirmation step) reports
        payment_method.saved right away."""
        try:
            token = await asyncio.to_thread(self.client.token.fetch, payment["customer_id"], payment["token_id"])
            card = token.get("card") or {}
            status = method_store.METHOD_ACTIVE if self._token_is_confirmed(token) else method_store.METHOD_PENDING
            row, created = await method_store.save_method(
                self._crud, self.instance_name, customer["user_id"], token["id"],
                gateway_customer_id=payment["customer_id"], method_type=token.get("method") or "card",
                brand=card.get("network") or "", last4=card.get("last4") or "",
                exp_month=card.get("expiry_month"), exp_year=card.get("expiry_year"),
                consent=link.get("consent") or {}, status=status,
            )
            if status == method_store.METHOD_PENDING:
                # No event_type override: this must not fall back to the raw gateway
                # event (payment.captured/authorized), which EVENT_MAP maps to
                # payment_completed -- a pending mandate is not a completed payment.
                return {
                    "success": True, "message": "Payment method pending bank confirmation",
                    "event_type": "payment_method.pending",
                }
            result: dict[str, Any] = {
                "success": True, "message": "Payment method saved", "event_type": "payment_method.saved",
                "user_id": customer["user_id"], "payment_method_id": row["id"],
            }
            if not created:
                result["already_processed"] = True
            return result
        except method_store.MethodOwnedByAnotherUser as e:
            self.logger.warning(f"[RAZORPAY] registration payment {payment.get('id')}: {e.message}; not saved")
            return {"success": True, "message": "Payment method belongs to another user", "already_processed": True}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] registration payment error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_token_confirmed(self, token: dict[str, Any]) -> dict[str, Any]:
        try:
            row = await method_store.activate_method(self._crud, self.instance_name, token.get("id"))
            if row is None:
                return {"success": True, "message": "Token was not pending", "already_processed": True}
            return {
                "success": True, "message": "Payment method saved", "event_type": "payment_method.saved",
                "user_id": row["user_id"], "payment_method_id": row["id"],
            }
        except Exception as e:
            self.logger.error(f"[RAZORPAY] token.confirmed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_token_rejected(self, token: dict[str, Any]) -> dict[str, Any]:
        try:
            await method_store.revoke_method(self._crud, self.instance_name, token.get("id"))
            return {"success": True, "message": "Token rejected"}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] token.rejected error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_token_cancelled(self, token: dict[str, Any]) -> dict[str, Any]:
        try:
            row = await method_store.revoke_method(self._crud, self.instance_name, token.get("id"))
            if row is None:
                return {"success": True, "message": "Token was not active", "already_processed": True}
            return {"success": True, "message": "Payment method removed", "user_id": row["user_id"], "payment_method_id": row["id"]}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] token.cancelled error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # SupportsSubscriptionLifecycle
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel a subscription immediately, or at the end of the billing cycle.

        The subscription.cancelled/.completed webhook keeps payments_subscriptions in sync. A
        cycle-end cancel is recorded here as cancel_at_period_end: no Razorpay event reports it.
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            data = {"cancel_at_cycle_end": bool(params.get("at_period_end"))}
            sub = await asyncio.to_thread(self.client.subscription.cancel, subscription_id, data)
            if params.get("at_period_end"):
                await self._set_cancel_at_period_end(subscription_id, True)
            return create_success_response(data={"subscription_id": sub.get("id"), "status": self._subscription_status(sub.get("status"))})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Change a subscription's plan and/or quantity.

        No local DB write: the subscription.updated webhook already keeps
        payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        try:
            data: dict[str, Any] = {"plan_id": new_plan_id, "schedule_change_at": params.get("schedule_change_at", "now")}
            if params.get("quantity"):
                data["quantity"] = int(params["quantity"])
            sub = await asyncio.to_thread(self.client.subscription.edit, subscription_id, data)
            return create_success_response(data={"subscription_id": sub.get("id"), "status": self._subscription_status(sub.get("status"))})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsPause
    # ------------------------------------------------------------------

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Pause billing collection without cancelling the subscription.

        No local DB write: the subscription.paused webhook already keeps
        payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            sub = await asyncio.to_thread(self.client.subscription.pause, subscription_id, {"pause_at": "now"})
            return create_success_response(data={"subscription_id": sub.get("id"), "status": self._subscription_status(sub.get("status"))})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Resume billing collection on a paused subscription. A cancel scheduled for the cycle end
        cannot be undone on Razorpay (its API has no call for it): NOT_SUPPORTED (501).

        No local DB write for a pause: the subscription.resumed webhook keeps
        payments_subscriptions in sync.
        """
        subscription_id = self._required_param(params, "subscription_id")
        try:
            sub = await asyncio.to_thread(self.client.subscription.fetch, subscription_id)
            if sub.get("status") in RAZORPAY_ENDED_STATUSES:
                raise self._subscription_ended(subscription_id)
            rows = await self._kirak_fetch("subscriptions", {
                "subscription_id": subscription_id,
                "payment_service": self.instance_name,
            }, 1)
            if rows and rows[0].get("cancel_at_period_end"):
                raise KirakException(
                    "Razorpay cannot undo a cancel scheduled for the end of the billing cycle; the subscription "
                    "ends then. Start a new subscription to continue.", code="NOT_SUPPORTED", status_code=501,
                )
            undid: list[str] = []
            if sub.get("status") == RAZORPAY_PAUSED_STATUS:
                sub = await asyncio.to_thread(self.client.subscription.resume, subscription_id, {"resume_at": "now"})
                undid.append("pause")
            return self._resumed(subscription_id, sub.get("status"), undid)
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    # ------------------------------------------------------------------
    # SupportsDisputes
    # ------------------------------------------------------------------

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieve a dispute/chargeback by its Razorpay dispute id."""
        dispute_id = self._required_param(params, "dispute_id")
        try:
            dispute = await asyncio.to_thread(self.client.dispute.fetch, dispute_id)
            return create_success_response(
                data={"dispute_id": dispute.get("id"), "status": dispute.get("status"), "dispute": dispute}
            )
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    async def submit_dispute_evidence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Contest a dispute with evidence (Razorpay's term: contest).

        params["evidence"] is forwarded as-is under the "evidence" key -- Razorpay
        expects document ids obtained beforehand via its Documents API (purpose
        "dispute_evidence") plus an "action": "submit" or "draft" field, which is
        the caller's responsibility to include, same as Stripe's evidence dict.
        """
        dispute_id = self._required_param(params, "dispute_id")
        try:
            data: dict[str, Any] = {"evidence": params.get("evidence", {})}
            if params.get("amount"):
                currency = (params.get("currency") or "INR").upper()
                data["amount"] = int(self._to_gateway_amount(int(params["amount"]), currency))
            dispute = await asyncio.to_thread(self.client.dispute.contest, dispute_id, data)
            return create_success_response(data={"dispute_id": dispute.get("id"), "status": dispute.get("status")})
        except razorpay.errors.BadRequestError as e:
            raise self._gateway_error("RAZORPAY_ERROR", e)

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify Razorpay signature and dispatch event."""
        payload: bytes = params.get("payload", b"")
        signature: str = params.get("signature", "")

        verification = await self._verify_webhook(payload, signature)
        event = verification["event"]
        event_type = event.get("event", event.get("type", ""))
        # Deduplicated on the signed body, not on the x-razorpay-event-id header: the
        # signature does not cover the header, so a replay of one genuine delivery under
        # new (or no) event ids would run again. Razorpay retries an event with
        # its original payload, so a retry hashes the same; two different events differ
        # in their entity or created_at.
        event_id = BODY_EVENT_PREFIX + hashlib.sha256(payload).hexdigest()
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        if await self._kirak_event_already_processed(service, event_id):
            return create_success_response(data={
                "message": "Duplicate event, already processed", "event_type": event_type, "already_processed": True,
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
    # DB helpers -- all routed through CRUD engine so hooks fire
    # ------------------------------------------------------------------

    async def _save_transaction(self, data: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[RAZORPAY] Saving transaction: {data}")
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
            self.logger.info(f"[RAZORPAY] Transaction saved, id={tid}")
            return {"success": True, "transaction_id": tid}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] DB save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        try:
            await self._kirak_update("transactions",
                where={"id": tid},
                data={
                    "transaction_id": data.get("transaction_id", ""),
                    "payment_status": data.get("payment_status", "pending"),
                    "ipn_dump":       data.get("ipn_dump", {}),
                },
            )
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] DB update error (id={tid}): {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction_complete(self, tid: str, data: dict[str, Any], payment_id: str = "", email: str = "", once: bool = False) -> dict[str, Any]:
        """Write the transaction. With once=True the write only happens if the payment was
        not already completed, and the result carries "first" (see claim_completion)."""
        try:
            update_data: dict[str, Any] = {
                "payment_status": data.get("payment_status", "pending"),
                "ipn_dump":       data.get("ipn_dump", {}),
            }
            if email:
                update_data["payment_email"] = email
            if payment_id:
                # Store Razorpay payment_id in transaction_id so refund lookup works
                update_data["transaction_id"] = payment_id
            if once:
                return {"success": True, "first": await self.claim_completion(tid, update_data)}
            await self._kirak_update("transactions", where={"id": tid}, data=update_data)
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] DB complete-update error (id={tid}): {e}", exc_info=True)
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
                    "currency":        data.get("currency"),
                    "duration":        data.get("duration", 1),
                    "status":          data["status"],
                    "expires_on":      data.get("expires_on"),
                })
                sid = result.get("data", {}).get("id")
            return {"success": True, "subscription_id": sid}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] Subscription save error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Payment creation
    # ------------------------------------------------------------------

    async def _create_payment_link(self, user_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[RAZORPAY] Creating payment link for user={user_id}")
        db_tid = None
        try:
            currency = params.get("currency", "INR").upper()
            # amount stays in Kirak's ISO minor units for the stored row; only the
            # value Razorpay itself receives (gateway_amount) is converted (F1c).
            amount = int(params["amount"])
            gateway_amount = int(self._to_gateway_amount(amount, currency))
            quantity = int(params.get("quantity", 1))

            # 1. Persist pending transaction first, with the reference the link's notes carry
            ref = self._new_kirak_ref()
            saved = await self._save_transaction({
                "user_id": user_id,
                "payment_email": params.get("payment_email", ""),
                "payment_status": "pending",
                "transaction_type": params["type"],
                "quantity": quantity,
                "amount": amount,
                "net_amount": amount,
                "currency": currency,
                "payment_meta": {**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref},
                "ipn_dump": {},
            })
            if not saved["success"]:
                raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            # 2. Create Razorpay payment link
            link = await asyncio.to_thread(self.client.payment_link.create, {
                "amount": gateway_amount * quantity,
                "currency": currency,
                "description": params.get("description", params["name"]),
                "customer": {
                    "name": params.get("customer_name", "Customer"),
                    "email": params.get("payment_email", ""),
                    "contact": params.get("customer_phone", ""),
                },
                "notify": {"sms": True, "email": True},
                "reminder_enable": True,
                "notes": {
                    "user_id": str(user_id), "db_transaction_id": str(db_tid), "product_name": params["name"],
                    KIRAK_REF_KEY: ref,
                },
                "callback_url": self.success_url,
                "callback_method": "get",
            })
            link_id = link["id"]
            short_url = link["short_url"]
            self.logger.info(f"[RAZORPAY] Payment link created: {link_id}")

            # 3. Update transaction
            await self._update_transaction(db_tid, {
                "transaction_id": link_id,
                "ipn_dump": {
                    "payment_link_id": link_id, "payment_link_url": short_url,
                    "db_transaction_id": db_tid, "amount": amount, "currency": currency,
                },
            })

            return create_success_response(data={
                "url": short_url,
                "payment_link_id": link_id,
                "transaction_id": db_tid,
                "reference": ref,
            })
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error(self._error_code(e, "PAYMENT_LINK_ERROR"), e)

    async def _create_subscription(self, user_id: str, params: dict[str, Any]) -> dict[str, Any]:
        self.logger.debug(f"[RAZORPAY] Creating subscription for user={user_id}")
        db_tid = None
        try:
            plan_id = self._required_param(params, "subscription_plan_id")
            quantity = int(params.get("quantity", 1))

            # 1. The row records the plan's own price: Razorpay charges the plan, and the
            # caller's amount / currency are not trusted.
            item = (await asyncio.to_thread(self.client.plan.fetch, plan_id)).get("item") or {}
            currency = (item.get("currency") or "").upper() or None
            amount = self._from_gateway_amount_lenient(item.get("amount"), currency) or 0

            # 2. Persist pending transaction, with the reference the subscription's notes carry
            ref = self._new_kirak_ref()
            saved = await self._save_transaction({
                "user_id": user_id,
                "payment_email": params.get("payment_email", ""),
                "payment_status": "pending",
                "transaction_type": "subscription",
                "quantity": quantity,
                "amount": amount,
                "net_amount": amount,
                "currency": currency,
                "payment_meta": {**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref},
                "ipn_dump": {"plan_id": plan_id},
            })
            if not saved["success"]:
                raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            # 3. Create subscription. No customer_id: Razorpay's hosted subscription page
            # (short_url) refuses a subscription created with one ("Hosted page is not
            # available") and collects the customer itself.
            sub_data: dict[str, Any] = {
                "plan_id": plan_id,
                "quantity": quantity,
                "total_count": params.get("total_count", 0),
                "customer_notify": 1,
                "notes": {"user_id": str(user_id), "db_transaction_id": str(db_tid), KIRAK_REF_KEY: ref},
            }
            for key in ("start_at", "expire_by"):
                if params.get(key):
                    sub_data[key] = params[key]

            subscription = await asyncio.to_thread(self.client.subscription.create, sub_data)
            sub_id = subscription["id"]
            short_url = subscription.get("short_url", "")
            self.logger.info(f"[RAZORPAY] Subscription created: {sub_id}")

            await self._update_transaction(db_tid, {
                "transaction_id": sub_id,
                "ipn_dump": {"subscription_id": sub_id, "plan_id": plan_id, "subscription_url": short_url},
            })

            return create_success_response(data={
                "url": short_url or self.success_url,
                "subscription_id": sub_id,
                "transaction_id": db_tid,
                "reference": ref,
            })
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error(self._error_code(e, "SUBSCRIPTION_ERROR"), e)

    # ------------------------------------------------------------------
    # Webhook verification & dispatch
    # ------------------------------------------------------------------

    async def _verify_webhook(self, payload: bytes, signature: str) -> dict[str, Any]:
        try:
            if not self.webhook_secret:
                self.logger.error("[RAZORPAY] webhook_secret is not configured")
                raise KirakException("Webhook secret not configured", code="WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500)

            if not signature:
                self.logger.warning("[RAZORPAY] Missing X-Razorpay-Signature header")
                raise KirakException("Missing webhook signature", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)

            expected = hmac.new(
                self.webhook_secret.encode("utf-8"),
                payload,
                hashlib.sha256,
            ).hexdigest()

            if not hmac.compare_digest(expected, signature):
                self.logger.warning("[RAZORPAY] Webhook signature verification failed")
                raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)

            body = payload.decode("utf-8")
            event = json.loads(body)
            event["type"] = event["event"]  # normalise key
            return {"event": event}
        except KirakException:
            raise
        except Exception as e:
            self.logger.error(f"[RAZORPAY] Webhook verification error: {e}", exc_info=True)
            raise KirakException(str(e), code="WEBHOOK_VERIFICATION_ERROR", status_code=400)

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event.get("event")
        entity = self._event_entity(str(event_type), event.get("payload", {}))
        self.logger.debug(f"[RAZORPAY] Dispatching event: {event_type}")

        handlers = {
            "payment.captured": self._on_payment_captured,
            "payment.authorized": self._on_payment_authorized,
            "payment.failed": self._on_payment_failed,
            "subscription.activated": self._on_subscription_activated,
            "subscription.charged": self._on_subscription_charged,
            "subscription.pending": self._on_subscription_status("pending"),
            "subscription.halted": self._on_subscription_status("halted"),
            "subscription.cancelled": self._on_subscription_status("cancelled"),
            "subscription.completed": self._on_subscription_status("completed"),
            "subscription.updated": self._on_subscription_updated,
            "subscription.paused": self._on_subscription_updated,
            "subscription.resumed": self._on_subscription_updated,
            "refund.created": self._on_refund_created,
            "token.confirmed": self._on_token_confirmed,
            "token.rejected": self._on_token_rejected,
            "token.cancelled": self._on_token_cancelled,
        }
        handler = handlers.get(event_type)
        if not handler:
            return {"success": True, "message": f"Unhandled event: {event_type}"}

        return await handler(entity)

    @staticmethod
    def _event_entity(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The entity an event's handler acts on, picked by the event's family: refund and
        subscription events carry the payment too, so taking the payment first handed a
        subscription.* handler the payment. subscription.charged is about one
        payment of the subscription: the payment, with the subscription's id on it."""
        def entity(name: str) -> dict[str, Any]:
            return (payload.get(name) or {}).get("entity") or {}

        family = event_type.split(".", 1)[0]
        if event_type == "subscription.charged":
            payment = entity("payment")
            return {**payment, "subscription_id": payment.get("subscription_id") or entity("subscription").get("id")}
        if family in ("refund", "subscription", "token"):
            return entity(family)
        return entity("payment")

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _db_tid_from_notes(self, entity: dict[str, Any]) -> Optional[str]:
        notes = entity.get("notes", {})
        return parse_uuid(notes.get("db_transaction_id")) if notes else None

    async def _notes_row(self, entity: dict[str, Any]) -> Tuple[Optional[dict[str, Any]], bool]:
        """(the row an entity's notes name, whether they name one of another database).

        Another Kirak database on the same Razorpay account receives the same webhooks;
        its notes name its own rows, which this database does not have, and only the
        random kirak_ref (see _matches_kirak_ref) proves the notes are
        Kirak's. Notes without one predate it and are matched by id alone."""
        db_tid = self._db_tid_from_notes(entity)
        sent_ref = (entity.get("notes") or {}).get(KIRAK_REF_KEY)
        rows = await self._kirak_fetch("transactions", {"id": db_tid}, 1) if db_tid else []
        row = rows[0] if rows else None
        owner = (row or {}).get("payment_service")
        if row is None or (owner and owner != self.instance_name) or not self._matches_kirak_ref(row, sent_ref):
            return None, bool(sent_ref)
        return row, False

    async def _subscription_transaction(self, sub_id: Optional[str]) -> list[dict[str, Any]]:
        """The initiate_payment row of a subscription this instance started ([] if none)."""
        if not sub_id:
            return []
        return await self._kirak_fetch("transactions", {
            "transaction_id": sub_id,
            "payment_service": self.instance_name,
        }, 1)

    async def _update_own_subscription(self, sub_id: Optional[str], data: dict[str, Any]) -> bool:
        """Update this instance's subscriptions row; False when there is none. Looked up
        first: an UPDATE that changes nothing reports 0 rows on MySQL."""
        if not sub_id:
            return False
        where = {"subscription_id": sub_id, "payment_service": self.instance_name}
        if not await self._kirak_fetch("subscriptions", {**where}, 1):
            return False
        await self._kirak_update("subscriptions", where=where, data=data)
        return True

    async def _on_payment_authorized(self, payment: dict[str, Any]) -> dict[str, Any]:
        """Only a registration link's authorization payment is handled here; every other
        payment.authorized (a subscription charge, an off-session charge, an unrelated
        payment, or one Kirak cannot place at all) is not a failure -- it is either
        unrelated or settled later by payment.captured."""
        match = await self._find_registration_link(payment)
        if match:
            return await self._on_registration_payment(payment, *match)
        return {"success": True, "message": "Unhandled event: payment.authorized"}

    async def _on_payment_captured(self, payment: dict[str, Any]) -> dict[str, Any]:
        match = await self._find_registration_link(payment)
        if match:
            return await self._on_registration_payment(payment, *match)
        if payment.get("subscription_id"):
            # A subscription charge: subscription.charged records it.
            return dict(FOREIGN_RESULT)
        try:
            row, _ = await self._notes_row(payment)
            if row is None:
                # Another database's payment, a subscription charge (subscription.charged
                # settles it), a registration-link payment of an unknown customer or
                # invoice, or a payment Kirak did not create (a dashboard link): not ours,
                # acknowledged without an event.
                return dict(FOREIGN_RESULT)
            db_tid = row["id"]
            email = payment.get("email", "")
            currency = (payment.get("currency") or "").upper() or None
            ipn_dump = {
                "payment_id": payment.get("id"), "status": payment.get("status"),
                "buyer_email": email, "amount": payment.get("amount"),
                "currency": payment.get("currency"), "method": payment.get("method"),
                "fee": payment.get("fee"), "tax": payment.get("tax"),
            }
            mismatch = await self._amount_mismatch(
                row, self._from_gateway_amount_lenient(payment.get("amount"), currency), currency,
                {"transaction_id": payment.get("id"), "ipn_dump": ipn_dump},
            )
            if mismatch:
                return mismatch
            # Store payment.id in transaction_id column so _on_refund_created can look it up
            recorded = await self._update_transaction_complete(db_tid, {
                "payment_status": "completed", "ipn_dump": ipn_dump,
            }, payment_id=payment.get("id", ""), email=email, once=True)
            if not recorded["success"]:
                return recorded
            result: dict[str, Any] = {
                "success": True, "message": "Payment captured", "transaction_id": db_tid,
                "payment_status": "completed", "user_id": row.get("user_id"),
            }
            if payment.get("currency"):
                result["currency"] = payment["currency"].upper()
            if recorded["first"] is False:
                # A redelivery: the payment was already processed, so the completed hook must not run again.
                result["already_processed"] = True
            return result
        except Exception as e:
            self.logger.error(f"[RAZORPAY] payment.captured error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_payment_failed(self, payment: dict[str, Any]) -> dict[str, Any]:
        try:
            row, _ = await self._notes_row(payment)
            if row is None:
                # Not a Kirak transaction to fail (see _on_payment_captured).
                return dict(FOREIGN_RESULT)
            # Razorpay sends payment.failed for every failed attempt on an order, in no
            # guaranteed order: a failed attempt must never un-pay a completed order, and
            # the row keeps its transaction_id.
            written = await self.update_unless_settled(row["id"], {
                "payment_status": "failed",
                "ipn_dump": {
                    "payment_id": payment.get("id"), "error_code": payment.get("error_code"),
                    "error_description": payment.get("error_description"),
                },
            })
            if not written:
                return {"success": True, "message": "Payment already settled, failed attempt ignored", "already_processed": True}
            return {
                "success": True, "message": "Payment failure recorded", "transaction_id": row["id"],
                "payment_status": "failed", "user_id": row.get("user_id"),
            }
        except Exception as e:
            self.logger.error(f"[RAZORPAY] payment.failed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_subscription_activated(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription.get("id")
            rows = await self._subscription_transaction(sub_id)
            if not rows:
                # A subscription Kirak did not start.
                return dict(FOREIGN_RESULT)
            db_tid = rows[0]["id"]
            user_id = rows[0]["user_id"]

            current_end = subscription.get("current_end")
            expires_on = datetime.fromtimestamp(current_end, tz=timezone.utc) if current_end else datetime.now(timezone.utc) + timedelta(days=30)

            # Not a payment status: the first charge completes this row (see _on_subscription_charged).
            await self._kirak_update("transactions", where={"id": db_tid}, data={
                "transaction_id": sub_id,
                "ipn_dump": {"subscription_id": sub_id, "status": subscription.get("status")},
            })
            # The subscription entity carries no currency of its own (that lives on the
            # plan); fall back to the pending transaction's currency (set from the
            # caller's initiate_payment params, see _create_subscription).
            currency = (subscription.get("currency") or "").upper() or (rows[0].get("currency") or "").upper() or None
            await self._save_subscription({
                "user_id": user_id, "subscription_id": sub_id,
                "payment_email": "", "status": "active",
                "plan_id": subscription.get("plan_id", ""),
                "currency": currency,
                "expires_on": expires_on, "duration": subscription.get("total_count", 1),
            })
            return {"success": True, "message": "Subscription activated"}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] subscription.activated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_subscription_charged(self, payment: dict[str, Any]) -> dict[str, Any]:
        try:
            # For subscription.charged events the entity is the payment object.
            # payment.subscription_id links back to the Razorpay subscription ID.
            sub_id = payment.get("subscription_id")
            rows = await self._kirak_fetch("subscriptions", {
                "subscription_id": sub_id,
                "payment_service": self.instance_name,
            }, 1) if sub_id else []
            if not rows:
                if sub_id and await self._subscription_transaction(sub_id):
                    # Kirak's subscription, charged before subscription.activated arrived
                    # (Razorpay does not order its events): fail so Razorpay retries it.
                    return {"success": False, "error": f"Subscription {sub_id} not activated yet"}
                return dict(FOREIGN_RESULT)
            user_id = rows[0]["user_id"]

            # Razorpay retries webhooks that don't return 2xx -- guard against
            # a redelivered subscription.charged creating a duplicate transaction.
            payment_id = payment.get("id")
            if payment_id:
                existing = await self._kirak_fetch("transactions", {"transaction_id": payment_id}, 1)
                if existing:
                    # A redelivery: the renewal was already recorded, so the hook must not run again.
                    return {"success": True, "message": "Already processed", "user_id": user_id, "already_processed": True}

            try:
                details = await asyncio.to_thread(self.client.subscription.fetch, sub_id)
            except Exception as _sf_err:
                self.logger.warning("[RAZORPAY] subscription.fetch failed, expiry will not be updated: %s", _sf_err)
                details = {}

            # Extend the subscription first and save the transaction last: the transaction is what
            # marks the renewal as done, so a failure before it lets the retry do everything again.
            current_end = details.get("current_end")
            if current_end:
                await self._kirak_update("subscriptions",
                    where={"subscription_id": sub_id},
                    data={
                        "status":     "active",
                        "expires_on": datetime.fromtimestamp(current_end, tz=timezone.utc),
                    },
                )

            currency = (payment.get("currency") or "").upper() or None
            raw_amount = payment.get("amount", 0)
            amount = self._from_gateway_amount_lenient(raw_amount, currency)
            initiated = await self._subscription_transaction(sub_id)
            if initiated and initiated[0].get("payment_status") not in SETTLED_STATUSES:
                # The first charge completes the initiate_payment row, as Stripe's checkout does;
                # recording it as a renewal too would count it twice.
                return await self._complete_first_charge(initiated[0], payment, amount, currency)
            saved = await self._save_transaction({
                "user_id": user_id,
                "payment_email": payment.get("email", ""),
                "payment_status": "completed",
                "transaction_id": payment.get("id", f"{sub_id}_{int(datetime.now(timezone.utc).timestamp())}"),
                "transaction_type": "subscription_renewal",
                "quantity": 1,
                "amount": amount,
                "net_amount": amount,
                "currency": currency,
                "payment_meta": {},
                "ipn_dump": {"subscription_id": sub_id, "payment_id": payment.get("id")},
            })
            if not saved["success"]:
                raise Exception(saved.get("error"))

            result = {"success": True, "message": "Subscription renewal recorded"}
            if currency:
                result["currency"] = currency
            return result
        except Exception as e:
            self.logger.error(f"[RAZORPAY] subscription.charged error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _complete_first_charge(self, row: dict[str, Any], payment: dict[str, Any], amount: Any, currency: Optional[str]) -> dict[str, Any]:
        """The first charge of a subscription Kirak started: it completes the initiate_payment row.
        Reported as payment.captured, so the hook is payment_completed, not subscription_renewed."""
        ipn_dump = {"subscription_id": payment.get("subscription_id"), "payment_id": payment.get("id"), "status": payment.get("status")}
        mismatch = await self._amount_mismatch(row, amount, currency, {"transaction_id": payment.get("id"), "ipn_dump": ipn_dump})
        if mismatch:
            return mismatch
        recorded = await self._update_transaction_complete(
            row["id"], {"payment_status": "completed", "ipn_dump": ipn_dump},
            payment_id=payment.get("id", ""), email=payment.get("email", ""), once=True,
        )
        if not recorded["success"]:
            return recorded
        result: dict[str, Any] = {
            "success": True, "message": "Subscription first payment captured", "event_type": "payment.captured",
            "transaction_id": row["id"], "payment_status": "completed", "user_id": row.get("user_id"),
        }
        if currency:
            result["currency"] = currency
        if recorded["first"] is False:
            result["already_processed"] = True
        return result

    def _on_subscription_status(self, status: str):
        """Factory for simple subscription-status-update handlers."""
        async def handler(subscription: dict[str, Any]) -> dict[str, Any]:
            try:
                sub_id = subscription.get("id")
                if not await self._update_own_subscription(sub_id, {"status": status.upper()}):
                    # Not a subscription Kirak started: no event.
                    return dict(FOREIGN_RESULT)
                return {"success": True, "message": f"Subscription {status}"}
            except Exception as e:
                self.logger.error(f"[RAZORPAY] subscription status update error: {e}", exc_info=True)
                return {"success": False, "error": str(e)}
        return handler

    async def _on_subscription_updated(self, subscription: dict[str, Any]) -> dict[str, Any]:
        try:
            sub_id = subscription.get("id")
            current_end = subscription.get("current_end")
            update_data: dict[str, Any] = {"status": (subscription.get("status") or "").upper()}
            if current_end:
                update_data["expires_on"] = datetime.fromtimestamp(current_end, tz=timezone.utc)
            if subscription.get("plan_id"):
                update_data["plan_id"] = subscription["plan_id"]
            if not await self._update_own_subscription(sub_id, update_data):
                return dict(FOREIGN_RESULT)
            return {"success": True, "message": "Subscription updated"}
        except Exception as e:
            self.logger.error(f"[RAZORPAY] subscription.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_refund_created(self, refund: dict[str, Any]) -> dict[str, Any]:
        try:
            payment_id = refund.get("payment_id")
            if not payment_id:
                # Never look up transaction_id=None: it would match rows without one.
                return {"success": True, "message": "Refund without a payment, skipping", "already_processed": True}
            # payment_id was stored in transaction_id column by _on_payment_captured
            rows = await self._kirak_fetch("transactions", {
                "transaction_id": payment_id,
                "payment_service": self.instance_name,
            }, 1)
            if not rows:
                # A refund of a payment Kirak did not take: no event.
                return dict(FOREIGN_RESULT)
            db_tid = rows[0]["id"]

            refund_id = refund.get("id")
            currency = (refund.get("currency") or "").upper() or None
            raw_amount = refund.get("amount")
            amount = self._from_gateway_amount_lenient(raw_amount, currency)
            recorded = await self._record_refund(
                db_tid, refund_id, amount,
                {"refund_id": refund_id, "refund_amount": raw_amount, "refund_status": refund.get("status")},
            )
            if not recorded:
                return {"success": True, "message": "Refund already processed", "refund_id": refund_id, "already_processed": True}
            return {
                "success": True, "message": "Refund recorded", "refund_id": refund_id, "transaction_id": db_tid,
                "user_id": rows[0].get("user_id"),
            }
        except Exception as e:
            self.logger.error(f"[RAZORPAY] refund.created error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
