# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paystack payment provider.

Every gateway call goes through one seam, _paystack_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK: Paystack's
own paystack-sdk has had no release since 2022-09.

One-time payment (webhooks find the row by the reference stored on it, within this
instance; the reference is Kirak's own and is stored before Paystack is called):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex>
                     -- POST /transaction/initialize --> url = authorization_url
    buyer pays on Paystack's checkout, is sent back to callback_url?reference=...
    verify_payment -- GET /transaction/verify/{ref} --> PROCESSING (or FAILED)
    charge.success webhook -- GET /transaction/verify/{ref} (status, amount, currency)
                           --> claim_completion --> COMPLETED

Refund (Paystack queues it; the refund.* webhooks report it):

    refund_payment -- POST /refund {transaction: ref} --> nothing recorded
    refund.pending / refund.processing --> refund_pending
    refund.processed --> _record_refund --> refund_completed

Subscription (a plan code through the same initialize call; Paystack creates the
subscription when the first charge succeeds, and no event links the two, so the
subscription is found by customer + plan and bound only when that is unambiguous):

    initiate_payment(type subscription) -- initialize with plan --> PENDING row
    charge.success -- verify --> GET /subscription?customer=&plan= --> exactly one
                      active subscription no row of this instance holds? bind it
                      (subscriptions row + row.subscription_id) --> COMPLETED
    subscription.create -- same lookup, for a COMPLETED row not bound yet
    invoice.update (paid) -- verify its reference --> new subscription_renewal row
    invoice.payment_failed / subscription.not_renew / subscription.disable
                      --> subscriptions.status PAST_DUE / ACTIVE + cancel_at_period_end / CANCELED

Saved cards (a reusable authorization of a paid one-time checkout) and off-session
charges (the off-session row holds its reference, so charge.success finds it the same
way):

    initiate_payment(save_payment_method) -- flag + consent on the row
    charge.success -- verify --> authorization reusable? save it (method_store) --> claim
    detach_payment_method -- POST /customer/authorization/deactivate
    charge_off_session -- row PENDING, transaction_id = kirak-<32 random hex>
                       -- POST /transaction/charge_authorization
                       --> PROCESSING / REQUIRES_ACTION (paused) / FAILED
    charge.success -- verify --> claim_completion --> COMPLETED

Paystack events have no id, so a delivery is deduplicated on the sha256 of its raw
body; every handler is idempotent on the row as well.
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..utils.constants import SUBSCRIPTION_ACTIVE, SUBSCRIPTION_CANCELED, SUBSCRIPTION_PAST_DUE
from ..utils.constants import DISPUTE_CLOSED, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import (
    SupportsCancelSubscription, SupportsDisputeRead, SupportsOffSessionCharge, SupportsPaymentMethods,
)
from ..utils import method_store
from ..utils.constants import GATEWAY_RETRY, REQUIRES_ACTION
from ..utils.currency import exponent

PAYSTACK_CODE = "PAYSTACK"
BASE_URL = "https://api.paystack.co"
# One host for both modes: the secret key's prefix decides test or live.
ENVIRONMENTS = {"test": "sk_test_", "live": "sk_live_"}
INITIALIZE_PATH = "/transaction/initialize"
VERIFY_PATH = "/transaction/verify"
REFUND_PATH = "/refund"
# Paystack allows only "-", ".", "=" and alphanumerics in a reference.
REFERENCE_PREFIX = "kirak-"
ABSOLUTE_URL_PREFIXES = ("https://", "http://")
CHARGE_SUCCESS = "success"
# Paid, then refunded: completed like a success, so its refund can then be recorded.
CHARGE_REVERSED = "reversed"
PAID_STATUSES = (CHARGE_SUCCESS, CHARGE_REVERSED)
# The only verify status Kirak treats as a final failure. "abandoned" is most likely an
# initialized transaction not paid yet, which the buyer can still pay.
CHARGE_FAILED = "failed"
AMOUNT_NOT_REPRESENTABLE = "AMOUNT_NOT_REPRESENTABLE"
# Not a Paystack event: the result event_type of a charge.success whose verified amount,
# currency or reference does not match the row, so no neutral event is reported for it.
UNCONFIRMED_EVENT = "charge.success.unconfirmed"
SUBSCRIPTION_TYPE = "subscription"
RENEWAL_TYPE = "subscription_renewal"
SUBSCRIPTION_PATH = "/subscription"
SUBSCRIPTION_DISABLE_PATH = "/subscription/disable"
DISPUTE_PATH = "/dispute"
# The status of a subscription Paystack has just created on a first charge.
GATEWAY_ACTIVE_STATUS = "active"
INVOICE_PAID = "success"
ACTIVE_STATUS = SUBSCRIPTION_ACTIVE
PAST_DUE_STATUS = SUBSCRIPTION_PAST_DUE
CANCELLED_STATUS = SUBSCRIPTION_CANCELED
# Stored subscriptions.status values Paystack never moves on from.
FINAL_SUBSCRIPTION_STATUSES = (CANCELLED_STATUS,)
# Statuses a paid renewal moves back to ACTIVE (and clears a scheduled cancel: the subscription was re-enabled).
RENEWABLE_STATUSES = (PAST_DUE_STATUS, ACTIVE_STATUS)
# A first-charge row not settled yet, which a subscription.create waits for.
AWAITING_STATUSES = ("pending", "processing")
# How long a subscription.create waits for a first charge not settled yet. The row's
# created_at is naive in the database's time zone, so the window is wide enough for any
# offset; an older row is an abandoned checkout.
AWAITING_WINDOW = timedelta(hours=48)
# Rows read at most per lookup: the transactions model's max_limit (fetch returns 10 when
# no limit is given).
FETCH_LIMIT = 1000
# Not Paystack events: the result event_type of an invoice.update that records no
# renewal (unpaid, or its reference not confirmed by verify), so no event is reported.
UNPAID_INVOICE_EVENT = "invoice.update.unpaid"
UNCONFIRMED_RENEWAL_EVENT = "invoice.update.unconfirmed"
CHARGE_AUTHORIZATION_PATH = "/transaction/charge_authorization"
DEACTIVATE_AUTHORIZATION_PATH = "/customer/authorization/deactivate"
SAVE_METADATA_KEY = "save_payment_method"
CARD_METHOD_TYPE = "card"
# A 400 on charge_authorization is Paystack refusing the charge. Defensive: references
# are random, so this one can only come from our own request reaching Paystack twice
# (a retry below Kirak), whose first delivery may have charged; outcome unknown.
DUPLICATE_REFERENCE = "duplicate_reference"
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404


class PaystackProvider(
    PaymentProvider, SupportsCancelSubscription, SupportsDisputeRead, SupportsPaymentMethods,
    SupportsOffSessionCharge,
):
    """
    Paystack implementation of PaymentProvider.

    Config keys: secret_key (secret, from env; also the webhook HMAC key);
    environment ("test" default, or "live", checked against the key's prefix),
    success_url (sent as callback_url when absolute; the dashboard's callback URL
    otherwise).

    Subscriptions can be cancelled (immediately) but not changed or paused; the
    billing portal is Paystack's manage link. Disputes are read-only: merchants answer
    them in the Paystack dashboard.

    Saved cards are reusable authorizations of a paid one-time checkout; Paystack has
    no way to save a card without a charge, and a subscription's card is not offered
    (detaching it would stop the subscription's renewals).
    """

    TYPE_NAME = "paystack"
    # The refund API takes no idempotency key: refund_payment replays a retry locally
    # and refuses one whose first call's outcome is unknown.
    REFUND_IDEMPOTENT_AT_GATEWAY = False
    SECRET_FIELDS = _specs.PAYSTACK.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "x-paystack-signature"
    # Paystack amounts are integer subunits = base amount x 100 for every currency,
    # including XOF and RWF, whose ISO 4217 exponent is 0.
    MAJOR_UNITS = False
    CURRENCY_EXPONENTS = {"XOF": 2, "RWF": 2}
    # One-time checkouts only; a subscription with save_payment_method is a 501.
    SAVES_DURING_PAYMENT = True
    # non-renewing is ACTIVE with cancel_at_period_end (_on_subscription_status)
    SUBSCRIPTION_STATUS_MAP = {
        "NON_RENEWING": SUBSCRIPTION_ACTIVE, "ATTENTION": SUBSCRIPTION_PAST_DUE,
        "CANCELLED": SUBSCRIPTION_CANCELED, "COMPLETE": SUBSCRIPTION_CANCELED, "COMPLETED": SUBSCRIPTION_CANCELED,
    }
    REFUND_STATUS_MAP = {"PROCESSED": REFUND_SUCCEEDED}
    DISPUTE_STATUS_MAP = {
        "AWAITING_MERCHANT_FEEDBACK": DISPUTE_NEEDS_RESPONSE,
        "AWAITING_BANK_FEEDBACK": DISPUTE_UNDER_REVIEW,
        "PENDING": DISPUTE_UNDER_REVIEW,
        "RESOLVED": DISPUTE_CLOSED,
        "ARCHIVED": DISPUTE_CLOSED,
    }
    EVENT_MAP = {
        "charge.success": "payment_completed",
        "refund.pending": "refund_pending",
        "refund.processing": "refund_pending",
        "refund.processed": "refund_completed",
        "invoice.update": "subscription_renewed",
        "invoice.payment_failed": "subscription_past_due",
        "subscription.create": "subscription_updated",
        "subscription.not_renew": "subscription_updated",
        "subscription.disable": "subscription_cancelled",
        "charge.dispute.create": "dispute_created",
        "charge.dispute.remind": "dispute_updated",
        "charge.dispute.resolve": "dispute_updated",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("secret_key")
        environment = config.get("environment", "test")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        if not config["secret_key"].startswith(ENVIRONMENTS[environment]):
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment '{environment}' needs a secret key "
                f"starting with {ENVIRONMENTS[environment]}",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self.environment: str = environment
        self.base_url: str = BASE_URL
        self._secret_key: str = config["secret_key"]
        self.success_url: str = config.get("success_url", "")
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[PAYSTACK] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "test", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/balance", timeout=timeout,
                                  headers={"Authorization": f"Bearer {self._secret_key}"})
        if not response.is_success:
            return http_failure(response, "Paystack", resource=False)
        return CheckResult.ok("Paystack accepted the secret key (read the balance)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Initialize a Paystack transaction for amount x quantity and return its
        authorization_url as url. For type "subscription" the transaction carries the
        plan code (subscription_plan_id), whose price Paystack charges instead."""
        if params.get("save_payment_method") and params.get("type") == SUBSCRIPTION_TYPE:
            raise KirakException(
                "Paystack cannot save a card from a subscription", code="NOT_SUPPORTED", status_code=501,
            )
        email = params.get("payment_email")
        if not email:
            raise KirakException(
                "payment_email is required for Paystack", code="MISSING_PAYMENT_EMAIL", status_code=400,
            )
        plan = params.get("subscription_plan_id")
        if params.get("type") == SUBSCRIPTION_TYPE:
            if not plan:
                raise KirakException(
                    "subscription_plan_id is required", code="MISSING_SUBSCRIPTION_PLAN_ID", status_code=400,
                )
            # Kept on the row: the first charge completes only when verify reports this plan.
            params = dict(params, payment_meta={**(params.get("payment_meta") or {}), "subscription_plan_id": plan})
        if params.get("save_payment_method"):
            # Read back by charge.success, which saves the card.
            params = dict(params, payment_meta={
                **(params.get("payment_meta") or {}), SAVE_METADATA_KEY: True, "consent": params["consent"],
            })
        currency = params["currency"].upper()
        amount = int(params["amount"])
        # Converted before the row is saved, so an amount Paystack cannot take saves nothing.
        subunits = int(self._to_gateway_amount(amount * int(params.get("quantity", 1)), currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        # Random, not derived from idempotency_key: Paystack rejects a reused reference,
        # so a retry after an unknown outcome could never get a checkout link.
        reference = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        # Stored before the call, so a transaction Paystack creates always has its row.
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": reference})
        body: dict[str, Any] = {
            "email": email, "amount": subunits, "currency": currency, "reference": reference,
            "metadata": {"kirak_transaction_id": str(db_tid), "kirak_instance": self.instance_name},
        }
        # The module default is a relative path, which Paystack cannot redirect to; the
        # dashboard's callback URL applies then.
        if self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            body["callback_url"] = self.success_url
        if params.get("type") == SUBSCRIPTION_TYPE:
            body["plan"] = plan
        try:
            initialized = await self._paystack_http("POST", INITIALIZE_PATH, json=body)
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the authorization_url (and the
            # reference is never reused), so nothing can be paid on this row.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed",
                "ipn_dump": {"error_status": e.details.get("status"), "error": self._error_message(e)},
            })
            raise
        url = (initialized or {}).get("authorization_url")
        if not url:
            raise GatewayUnavailable(PAYSTACK_CODE, "PAYSTACK returned no authorization_url")
        return create_success_response(data={
            "url": url, "reference": reference, "access_code": initialized.get("access_code"),
            "transaction_id": db_tid,
        })

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a transaction by its reference (payment_id). Never completes the row:
        only charge.success does. data["status"] is the row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        verified = await self._paystack_http("GET", f"{VERIFY_PATH}/{reference}")
        status = verified.get("status")
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference, "paystack_status": status}
        ipn_dump = {"reference": reference, "paystack_transaction_id": verified.get("id"), "status": status}
        if status == CHARGE_SUCCESS and self._confirms(verified, row, reference):
            await self.update_unless_settled(row["id"], {"payment_status": "processing", "ipn_dump": ipn_dump})
        elif status == CHARGE_SUCCESS:
            data["outcome"] = "not_confirmed"
        elif status == CHARGE_FAILED and row.get("payment_status") != "failed":
            await self.update_unless_settled(row["id"], {"payment_status": "failed", "ipn_dump": ipn_dump})
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Queue a refund of a transaction (payment_id = its reference): in full, or amount
        (minor units of the transaction's currency). Recorded by the refund.processed webhook, not here. Paystack takes
        no idempotency key."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        body: dict[str, Any] = {"transaction": reference}
        if params.get("amount"):
            # A refund is in the charge's currency; another would convert to the wrong
            # subunits (XOF is x100).
            currency = (row.get("currency") or params.get("currency") or "").upper()
            body["amount"] = int(self._to_gateway_amount(int(params["amount"]), currency))
            body["currency"] = currency
        refund = await self._paystack_http("POST", REFUND_PATH, json=body)
        return create_success_response(data={
            "refund_id": refund.get("id"), "status": refund.get("status"), "transaction_id": row["id"],
        })

    # ------------------------------------------------------------------
    # SupportsCancelSubscription / billing portal / SupportsDisputeRead
    # No local writes: the subscription.* webhooks keep subscriptions in sync.
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Disable a subscription now. Paystack's API has no cancel at the end of the
        billing period (only its manage page does that), so at_period_end=True is
        NOT_SUPPORTED (501)."""
        code = self._required_param(params, "subscription_id")
        if params.get("at_period_end"):
            raise KirakException(
                "Paystack cannot cancel a subscription at the end of the billing period",
                code="NOT_SUPPORTED", status_code=501,
            )
        subscription = await self._paystack_http("GET", f"{SUBSCRIPTION_PATH}/{code}")
        token = subscription.get("email_token")
        if not token:
            raise GatewayUnavailable(PAYSTACK_CODE, f"PAYSTACK returned no email_token for {code}")
        await self._paystack_http(
            "POST", SUBSCRIPTION_DISABLE_PATH, json={"code": code, "token": token}, allow_no_data=True,
        )
        return create_success_response(data={"subscription_id": code, "status": CANCELLED_STATUS})

    async def get_billing_portal(self, params: dict[str, Any]) -> dict[str, Any]:
        """Paystack's manage link for the user's newest subscription of this instance
        that has not ended: a hosted page to change the card or cancel. It signs the
        customer in, so it is not stored."""
        user_id = self._required_param(params, "user_id")
        rows = await self._kirak_fetch("subscriptions", {
            "user_id": user_id,
            "payment_service": self.instance_name,
            "status__not_in": list(FINAL_SUBSCRIPTION_STATUSES),
        }, 1, order_by="-created_at")
        if not rows:
            raise KirakException("No active subscription found", code="NO_ACTIVE_SUBSCRIPTION", status_code=404)
        code = rows[0]["subscription_id"]
        manage = await self._paystack_http("GET", f"{SUBSCRIPTION_PATH}/{code}/manage/link")
        link = manage.get("link") if isinstance(manage, dict) else None
        if not link:
            raise GatewayUnavailable(PAYSTACK_CODE, "PAYSTACK returned no manage link")
        return create_success_response(data={"portal_url": link, "subscription_id": code})

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a dispute by its Paystack dispute id."""
        dispute_id = self._required_param(params, "dispute_id")
        dispute = await self._paystack_http("GET", f"{DISPUTE_PATH}/{dispute_id}")
        return create_success_response(data={
            "dispute_id": dispute.get("id"), "status": dispute.get("status"), "dispute": dispute,
        })

    # ------------------------------------------------------------------
    # SupportsPaymentMethods / SupportsOffSessionCharge
    # ------------------------------------------------------------------

    async def detach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Deactivate the authorization. One Paystack does not know (404) can no longer
        be charged either, so the local row is still revoked. One that a running
        subscription of the user was started on is removed only locally: Paystack may
        renew that subscription on the same authorization_code."""
        method = params["method"]
        code = method["gateway_method_id"]
        if await self._renews_on(method["user_id"], code):
            self.logger.info(f"[PAYSTACK] Authorization {code} renews a subscription; removed locally only")
            return create_success_response(data={})
        try:
            await self._paystack_http(
                "POST", DEACTIVATE_AUTHORIZATION_PATH, json={"authorization_code": code}, allow_no_data=True,
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if e.details.get("status") != HTTP_NOT_FOUND:
                raise
            self.logger.info(f"[PAYSTACK] Authorization {code} not found at Paystack; removed locally")
        return create_success_response(data={})

    async def _renews_on(self, user_id: Any, code: str) -> bool:
        """Whether a subscription of the user on this instance that has not ended (any
        status but a final one, so an unknown status keeps the card) was started by a
        charge on this authorization_code."""
        subscriptions = await self._kirak_fetch("subscriptions", {
            "user_id": user_id,
            "payment_service": self.instance_name,
            "status__not_in": list(FINAL_SUBSCRIPTION_STATUSES),
        }, FETCH_LIMIT)
        codes = [s["subscription_id"] for s in subscriptions if s.get("subscription_id")]
        if not codes:
            return False
        rows = await self._kirak_fetch("transactions", {
            "subscription_id__in": codes,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, len(codes))
        return any((row.get("ipn_dump") or {}).get("authorization_code") == code for row in rows)

    async def set_default_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Paystack has no default authorization; the choice is kept only in payment_methods."""
        return create_success_response(data={})

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """Charge a saved card with the email it was saved with (only that email can
        charge it). A new random reference is stored on the PENDING row before the
        call; charge.success (re-verified) completes the row, so a success here leaves
        it PROCESSING."""
        method = params["method"]
        email = (method.get("meta") or {}).get("email")
        if not email:
            raise KirakException(
                "The saved card has no email to charge it with", code="MISSING_PAYMENT_EMAIL", status_code=400,
            )
        currency = params["currency"].upper()
        subunits = int(self._to_gateway_amount(int(params["amount"]), currency))
        tid = await self._save_off_session_transaction(params)
        # Random, not derived from idempotency_key: another Kirak database on the same
        # account with the same user id and key would get the same reference and could
        # then complete or refund this charge. A retry is replayed from the row, so the
        # gateway is called at most once per row anyway.
        reference = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        # Stored before the call, so charge.success finds the row whatever the outcome.
        await self._kirak_update("transactions", where={"id": tid}, data={"transaction_id": reference})
        body = {
            "authorization_code": method["gateway_method_id"], "email": email, "amount": subunits,
            "currency": currency, "reference": reference,
            # Paystack documents this call's metadata as stringified JSON.
            "metadata": json.dumps({"kirak_transaction_id": str(tid), "kirak_instance": self.instance_name}),
        }
        try:
            charge = await self._paystack_http("POST", CHARGE_AUTHORIZATION_PATH, json=body)
        except GatewayUnavailable as e:
            return await self._off_session_unknown_charge(tid, reference, e)
        except KirakException as e:
            return await self._off_session_refused(tid, reference, e)
        return await self._off_session_outcome(tid, reference, charge)

    async def _off_session_unknown_charge(self, tid: str, reference: str, error: KirakException) -> dict[str, Any]:
        """PROCESSING with outcome unknown, reporting the reference like a replay does."""
        result = await self._off_session_unknown(tid, error)
        result["data"]["gateway_payment_id"] = reference
        return result

    async def _off_session_outcome(self, tid: str, reference: str, charge: dict[str, Any]) -> dict[str, Any]:
        """A charge_authorization answer: paused (the customer must authorize it at
        authorization_url) -> REQUIRES_ACTION, failed -> FAILED, anything else ->
        PROCESSING, success included, until the re-verified charge.success completes the
        row. The row's own status is reported (COMPLETED only when charge.success came
        first), never COMPLETED for a charge not verified yet."""
        status = charge.get("status")
        if charge.get("reference") not in (None, reference):
            self.logger.warning(
                f"[PAYSTACK] charge_authorization answered for reference {charge.get('reference')}, sent {reference}"
            )
        ipn_dump = {
            "reference": reference, "paystack_transaction_id": charge.get("id"), "status": status,
            "gateway_response": charge.get("gateway_response"),
        }
        if charge.get("paused") is True and charge.get("authorization_url"):
            await self.update_unless_settled(tid, {"payment_status": REQUIRES_ACTION, "ipn_dump": ipn_dump})
            result = self._off_session_result(tid, REQUIRES_ACTION, reference)
            result["data"]["action_url"] = charge["authorization_url"]
            return result
        if status == CHARGE_FAILED:
            decline_code = charge.get("gateway_response") or CHARGE_FAILED
            await self.update_unless_settled(tid, {
                "payment_status": "failed", "ipn_dump": {**ipn_dump, "decline_code": decline_code},
            })
            return self._off_session_result(tid, "failed", reference, decline_code)
        await self.update_unless_settled(tid, {"payment_status": "processing", "ipn_dump": ipn_dump})
        row = (await self._kirak_fetch("transactions", {"id": tid}, 1))[0]
        return self._off_session_result(tid, row["payment_status"], reference)

    async def _off_session_refused(self, tid: str, reference: str, error: KirakException) -> dict[str, Any]:
        """A definite 4xx. A 400 is Paystack declining the charge and is returned FAILED
        with its message, except duplicate_reference: a transaction with this reference
        exists, so the outcome is unknown. Any other 4xx is a bad request and raises."""
        body = error.details.get("body")
        if isinstance(body, dict) and body.get("code") == DUPLICATE_REFERENCE:
            return await self._off_session_unknown_charge(tid, reference, error)
        status = error.details.get("status")
        message = self._error_message(error)
        decline_code = message or (body.get("code") if isinstance(body, dict) else None)
        await self.update_unless_settled(tid, {
            "payment_status": "failed",
            "ipn_dump": {"reference": reference, "error_status": status, "error": message, "decline_code": decline_code},
        })
        if status != HTTP_BAD_REQUEST:
            raise error
        return self._off_session_result(tid, "failed", reference, decline_code)

    async def _save_card(self, row: dict[str, Any], verified: dict[str, Any]) -> None:
        """Save the card of a verified checkout whose buyer asked for it, with the
        customer's email (only that email can charge it). Paystack says to reuse an
        authorization only when it is reusable. A card the user already has saved on
        this instance under an older authorization_code (same card signature) is
        replaced by the newest one, which takes over its default; the older code is
        revoked only locally (Paystack may still use it elsewhere)."""
        authorization = verified.get("authorization") or {}
        code = authorization.get("authorization_code")
        if authorization.get("reusable") is not True or not code:
            self.logger.info(f"[PAYSTACK] Card of {verified.get('reference')} is not reusable; not saved")
            return
        signature = authorization.get("signature")
        customer = verified.get("customer") or {}
        try:
            saved, _ = await method_store.save_method(
                self._crud, self.instance_name, row["user_id"], code,
                gateway_customer_id=customer.get("customer_code") or "", method_type=CARD_METHOD_TYPE,
                brand=(authorization.get("brand") or "").strip(), last4=authorization.get("last4") or "",
                exp_month=self._card_number(authorization.get("exp_month")),
                exp_year=self._card_number(authorization.get("exp_year")),
                consent=(row.get("payment_meta") or {}).get("consent") or {},
                meta={"signature": signature, "email": customer.get("email") or row.get("payment_email")},
            )
        except method_store.MethodOwnedByAnotherUser as e:
            self.logger.warning(f"[PAYSTACK] Card of {verified.get('reference')}: {e.message}; not saved")
            return
        if signature:
            await self._replace_older_codes(saved, signature)

    async def _replace_older_codes(self, saved: dict[str, Any], signature: str) -> None:
        """Revoke the user's other active methods of this instance for the same card
        (Paystack can issue a new authorization_code per charge on one card); the saved
        one becomes the default if one of them was. The default moves first, so revoking
        never promotes another card in between."""
        older = [
            method for method in await method_store.list_methods(self._crud, saved["user_id"])
            if method.get("payment_service") == self.instance_name and method.get("id") != saved.get("id")
            and (method.get("meta") or {}).get("signature") == signature
        ]
        if any(method.get("is_default") for method in older):
            await method_store.set_default(self._crud, saved)
        for method in older:
            await method_store.revoke_method(self._crud, self.instance_name, method["gateway_method_id"])

    @staticmethod
    def _card_number(value: Any) -> Optional[int]:
        """An expiry month or year (Paystack sends strings) as an int, or None."""
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify x-paystack-signature, skip a repeat delivery, then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = self._verify_webhook(payload, params)
        event_type = event.get("event", "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        # Events carry no id; a byte-identical retry has the same hash.
        event_id = hashlib.sha256(payload).hexdigest()

        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[PAYSTACK] Duplicate webhook delivery skipped: {event_type}")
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

    def _verify_webhook(self, payload: bytes, params: dict[str, Any]) -> dict[str, Any]:
        """Check x-paystack-signature: hex HMAC-SHA512 of the raw body with the secret key.

        Paystack signs no timestamp, so there is no freshness window; replays are
        covered by the body-hash dedup and by re-verifying before completion.
        """
        received = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        signature = received.get(self.WEBHOOK_SIGNATURE_HEADER) or params.get("signature") or ""
        if not signature:
            self.logger.warning("[PAYSTACK] Missing x-paystack-signature header")
            raise KirakException(
                "Missing x-paystack-signature header", code="MISSING_WEBHOOK_SIGNATURE", status_code=400,
            )
        expected = hmac.new(self._secret_key.encode("utf-8"), payload, hashlib.sha512).hexdigest()
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8")):
            self.logger.warning("[PAYSTACK] Webhook signature verification failed")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event.get("event", "")
        handlers = {
            "charge.success": self._on_charge_success,
            "refund.pending": self._on_refund_pending,
            "refund.processing": self._on_refund_pending,
            "refund.processed": self._on_refund_processed,
            "refund.failed": self._on_refund_issue,
            "refund.needs-attention": self._on_refund_issue,
            "subscription.create": self._on_subscription_create,
            "invoice.update": self._on_invoice_update,
            "invoice.payment_failed": self._on_invoice_payment_failed,
            "subscription.not_renew": self._on_subscription_status,
            "subscription.disable": self._on_subscription_disable,
            "charge.dispute.create": self._on_dispute,
            "charge.dispute.remind": self._on_dispute,
            "charge.dispute.resolve": self._on_dispute,
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[PAYSTACK] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        data = event.get("data")
        try:
            return await handler(data if isinstance(data, dict) else {})
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Paystack redelivers.
            self.logger.error(f"[PAYSTACK] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_charge_success(self, charge: dict[str, Any]) -> dict[str, Any]:
        """Complete the row once, after the verify endpoint confirms status, amount and
        currency (a signed webhook is authentic but thin)."""
        reference = charge.get("reference")
        row = await self._own_transaction(reference)
        if row is None:
            self._note_renewal_charge(charge)
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            return {**result, "message": "Transaction already settled", "already_processed": True}
        verified = await self._paystack_http("GET", f"{VERIFY_PATH}/{reference}")
        status = verified.get("status")
        if status not in PAID_STATUSES:
            # Not paid at the API (failed, abandoned or in progress): write nothing and fail,
            # so Paystack redelivers and a later delivery re-verifies.
            raise RuntimeError(f"Transaction {reference} is {status} at Paystack, not paid")
        if not self._confirms(verified, row, reference):
            if (
                status == CHARGE_SUCCESS and self._same_charge(verified, row, reference)
                and row.get("transaction_type") != SUBSCRIPTION_TYPE
            ):
                # The row's own charge, paid for another amount or currency: the shared
                # mismatch handling (AMOUNT_MISMATCH, payment_amount_mismatch).
                currency = (verified.get("currency") or "").upper() or None
                # amount includes fees passed to the customer (then above requested_amount);
                # below it, it is what was short.
                charged = [a for a in (verified.get("amount"), verified.get("requested_amount")) if isinstance(a, int)]
                paid = min(charged) if charged else None
                mismatch = await self._amount_mismatch(
                    row, self._from_gateway_amount_lenient(paid, currency), currency,
                    {"ipn_dump": {"reference": reference, "paystack_transaction_id": verified.get("id"), "status": status}},
                )
                if mismatch:
                    return mismatch
            self.logger.warning(
                f"[PAYSTACK] charge.success for {reference} not confirmed by verify "
                f"(status {status}, amount {verified.get('amount')} {verified.get('currency')})"
            )
            return {**result, "message": "Charge not confirmed by Paystack", "event_type": UNCONFIRMED_EVENT}
        currency = verified["currency"].upper()
        amount = self._charged_amount(verified, row, currency)
        data: dict[str, Any] = {
            "payment_status": "completed", "currency": currency,
            "ipn_dump": {
                "reference": reference, "paystack_transaction_id": verified.get("id"), "status": status,
                "amount": amount, "gateway_amount": verified.get("amount"), "channel": verified.get("channel"),
                "gateway_response": verified.get("gateway_response"),
            },
        }
        if row.get("transaction_type") == SUBSCRIPTION_TYPE:
            await self._start_subscription(row, verified, data, amount)
        # Before the claim, so a failed save fails the webhook and the redelivery retries
        # it; never for a settled row (returned above), so a late redelivery cannot bring
        # back a card removed since.
        if (row.get("payment_meta") or {}).get(SAVE_METADATA_KEY):
            await self._save_card(row, verified)
        first = await self.claim_completion(row["id"], data)
        result.update({"message": "Payment completed", "payment_status": "completed", "amount": amount, "currency": currency})
        if data.get("subscription_id") and not first:
            # Another delivery settled the row first (rule 3.2.5): bind it only if it still
            # holds this charge and no subscription yet, so no binding is overwritten.
            await self._kirak_update("transactions", where={
                "id": row["id"], "transaction_id": reference, "subscription_id__is_null": True,
            }, data={"subscription_id": data["subscription_id"]})
        if data.get("subscription_id"):
            result["subscription_id"] = data["subscription_id"]
        if not first:
            result["already_processed"] = True
        return result

    async def _start_subscription(
        self, row: dict[str, Any], verified: dict[str, Any], data: dict[str, Any], amount: int,
    ) -> None:
        """Add a subscription's first charge to its completion data, and bind the
        subscription Paystack created for it when that is unambiguous.

        Before the claim, so a lookup with an unknown outcome fails the webhook and the
        redelivery repeats it. The plan sets the price: the row records the plan's amount
        when requested_amount equals it (fees passed to the customer excluded, as for a
        one-time payment), else what was charged; ipn_dump keeps what was charged.
        """
        customer = verified.get("customer") or {}
        plan = verified.get("plan_object") or {}
        authorization = verified.get("authorization") or {}
        data["ipn_dump"].update({
            "customer_id": customer.get("id"), "customer_code": customer.get("customer_code"),
            "plan_id": plan.get("id"), "plan": self._plan_code(verified),
            "authorization_code": authorization.get("authorization_code"),
            "authorization_signature": authorization.get("signature"),
            # Paystack's own clock, the only one a subscription's createdAt is compared with.
            "paystack_created_at": verified.get("createdAt") or verified.get("created_at"),
        })
        amount = self._plan_amount(verified, row, data["currency"], amount)
        data.update({"amount": amount, "net_amount": amount, "quantity": 1})
        subscription = await self._unbound_subscription(data["ipn_dump"], row["user_id"])
        if subscription is None:
            return
        await self._save_subscription(dict(row, amount=amount, currency=data["currency"]), subscription)
        data["subscription_id"] = subscription["subscription_code"]

    def _plan_amount(self, verified: dict[str, Any], row: dict[str, Any], currency: str, charged: int) -> int:
        """A plan charge's amount in minor units: the verified requested_amount when it
        equals the plan's amount (fees passed to the customer excluded), else charged."""
        requested = verified.get("requested_amount")
        if requested is None or requested != (verified.get("plan_object") or {}).get("amount"):
            return charged
        return self._charged_amount({"amount": requested}, row, currency)

    def _note_renewal_charge(self, charge: dict[str, Any]) -> None:
        """Log a foreign charge.success on a plan (a renewal: its reference is
        Paystack's). invoice.update records renewals; this charge alone is not recorded,
        so a renewal whose invoice.update never arrives is lost. Info, not warning: this
        is what every healthy renewal looks like, of this instance or another database
        on the account."""
        plan_code = (charge.get("plan") or {}).get("plan_code") if isinstance(charge.get("plan"), dict) else None
        if not plan_code:
            return
        self.logger.info(
            f"[PAYSTACK] Renewal charge {charge.get('reference')} on plan {plan_code} is recorded only "
            "by its invoice.update"
        )

    async def _on_refund_pending(self, refund: dict[str, Any]) -> dict[str, Any]:
        """Reported as refund_pending; the row is settled by refund.processed later."""
        row = await self._own_transaction(refund.get("transaction_reference"))
        if row is None:
            return dict(FOREIGN_RESULT)
        return {
            "success": True, "message": f"Refund {refund.get('status')}", "transaction_id": row["id"],
            "user_id": row.get("user_id"),
        }

    async def _on_refund_processed(self, refund: dict[str, Any]) -> dict[str, Any]:
        row = await self._own_transaction(refund.get("transaction_reference"))
        if row is None:
            return dict(FOREIGN_RESULT)
        if row.get("payment_status") not in SETTLED_STATUSES:
            # Recording it now would settle the row and turn the later charge.success into
            # a repeat. Fail so Paystack redelivers after completion.
            raise RuntimeError(f"Refund of {refund.get('transaction_reference')} arrived before completion")
        raw_amount = refund.get("amount")
        if raw_amount is None:
            raise ValueError(f"refund.processed for {refund.get('transaction_reference')} has no amount")
        currency = (refund.get("currency") or row.get("currency") or "").upper()
        amount = self._refund_amount(raw_amount, currency)
        # The refund's own id (data.id) tells a repeat from a second partial refund;
        # refund_reference is the processor's and is usually null.
        refund_id = str(refund["id"]) if refund.get("id") is not None else refund.get("refund_reference")
        # Paystack sends no cumulative refunded total.
        recorded, status = await self._record_refund_total(row, refund_id, amount, {
            "refund_reference": refund_id, "refund_status": refund.get("status"), "refund_gateway_amount": raw_amount,
        })
        if not recorded:
            return {
                "success": True, "message": "Refund already processed", "refund_id": refund_id,
                "already_processed": True,
            }
        return {
            "success": True, "message": "Refund recorded", "refund_id": refund_id, "transaction_id": row["id"],
            "payment_status": status, "user_id": row.get("user_id"), "amount": amount, "currency": currency,
        }

    async def _on_refund_issue(self, refund: dict[str, Any]) -> dict[str, Any]:
        """refund.failed (money back in the merchant balance) or refund.needs-attention
        (retry with the customer's bank details): no status change and no neutral event,
        only logged and noted on the row."""
        row = await self._own_transaction(refund.get("transaction_reference"))
        if row is None:
            return dict(FOREIGN_RESULT)
        issue = {
            "status": refund.get("status"), "amount": refund.get("amount"),
            "refund_reference": refund.get("refund_reference"),
        }
        self.logger.warning(f"[PAYSTACK] Refund of {refund.get('transaction_reference')} is {issue['status']}")
        await self._kirak_update("transactions", where={"id": row["id"]}, data={
            "ipn_dump": {**(row.get("ipn_dump") or {}), "refund_issue": issue},
        })
        return {"success": True, "message": f"Refund {issue['status']}", "transaction_id": row["id"]}

    async def _on_subscription_create(self, subscription: dict[str, Any]) -> dict[str, Any]:
        """Bind the subscription to a first charge completed before Paystack had created
        it. The event names no transaction, so the candidate is this instance's one
        completed, unbound subscription row with the event's email (any case), customer,
        plan and card, created before the subscription, and the customer + plan lookup
        must return this subscription as the only one that fits. Anything else is left
        unbound (logged) and acknowledged, except that a matching first charge not
        completed yet fails the event so Paystack redelivers it after completion."""
        code = subscription.get("subscription_code")
        if not code:
            return dict(FOREIGN_RESULT)
        if await self._subscription_transaction(code) is not None or await self._subscription_row(code) is not None:
            return {**FOREIGN_RESULT, "message": "Subscription already bound", "subscription_id": code}
        customer = subscription.get("customer") or {}
        email = (customer.get("email") or "").lower()
        plan_code = (subscription.get("plan") or {}).get("plan_code")
        if not email or not plan_code:
            return dict(FOREIGN_RESULT)
        rows = await self._kirak_fetch("transactions", {
            "payment_service": self.instance_name,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_email__ilike": email,
            "subscription_id__is_null": True,
        }, FETCH_LIMIT, order_by="-created_at")
        rows = [
            row for row in rows
            if (row.get("payment_email") or "").lower() == email and not row.get("subscription_id")
            and self._row_plan(row) == plan_code
        ]
        candidates = [
            row for row in rows
            if row.get("payment_status") == "completed"
            and (row.get("ipn_dump") or {}).get("customer_code") == customer.get("customer_code")
            and self._same_card(subscription.get("authorization"), row.get("ipn_dump") or {})
            and self._created_in_time(subscription, row.get("ipn_dump") or {})
        ]
        # An unsettled row has no card or Paystack time yet to compare, so only a recent
        # one is waited for.
        if not candidates and any(
            row.get("payment_status") in AWAITING_STATUSES and self._recent(row.get("created_at")) for row in rows
        ):
            raise RuntimeError(f"Subscription {code} may belong to a first charge not completed yet")
        if len(candidates) != 1:
            if candidates:
                self.logger.warning(f"[PAYSTACK] subscription.create {code}: ambiguous, {len(candidates)} rows match")
            return dict(FOREIGN_RESULT)
        row = candidates[0]
        found = await self._unbound_subscription(row.get("ipn_dump") or {}, row["user_id"])
        if found is None or found.get("subscription_code") != code:
            return dict(FOREIGN_RESULT)
        await self._save_subscription(row, found)
        await self._kirak_update(
            "transactions", where={"id": row["id"], "subscription_id__is_null": True}, data={"subscription_id": code},
        )
        return {
            "success": True, "message": "Subscription bound", "subscription_id": code,
            "subscription_status": self._stored_status(found.get("status")), "transaction_id": row["id"],
            "user_id": row.get("user_id"),
        }

    async def _on_invoice_update(self, invoice: dict[str, Any]) -> dict[str, Any]:
        """A paid renewal invoice: a new subscription_renewal row per charge reference,
        written only after the verify endpoint confirms that charge.

        This event owns renewals because it names both the subscription and the charge;
        the renewal's charge.success names no subscription, so it is foreign until this
        row holds its reference, and a repeat afterwards.
        """
        code = (invoice.get("subscription") or {}).get("subscription_code")
        # The subscriptions row, as for the status events: it is saved before the first
        # charge's row takes the code, so a half-bound subscription still renews.
        subscription = await self._subscription_row(code)
        if subscription is None:
            return dict(FOREIGN_RESULT)
        reference = (invoice.get("transaction") or {}).get("reference")
        result: dict[str, Any] = {"success": True, "subscription_id": code, "user_id": subscription.get("user_id")}
        if invoice.get("paid") is not True or invoice.get("status") != INVOICE_PAID or not reference:
            return {**result, "message": f"Invoice {invoice.get('status')}", "event_type": UNPAID_INVOICE_EVENT}
        recorded = await self._own_transaction(reference)
        if recorded is not None:
            return {
                **result, "message": "Payment already recorded", "transaction_id": recorded["id"],
                "already_processed": True,
            }
        verified = await self._paystack_http("GET", f"{VERIFY_PATH}/{reference}")
        status = verified.get("status")
        if status not in PAID_STATUSES:
            raise RuntimeError(f"Renewal {reference} is {status} at Paystack, not paid")
        if verified.get("reference") != reference or not verified.get("currency"):
            self.logger.warning(f"[PAYSTACK] invoice.update renewal {reference} not confirmed by verify")
            return {**result, "message": "Renewal not confirmed by Paystack", "event_type": UNCONFIRMED_RENEWAL_EVENT}
        currency = verified["currency"].upper()
        amount = self._charged_amount(verified, subscription, currency)
        # Before the row that marks the renewal done, so a failure here is retried.
        price = self._plan_amount(verified, subscription, currency, amount)
        period: dict[str, Any] = {"amount": price, "net_amount": price}
        expires_on = self._payment_date((invoice.get("subscription") or {}).get("next_payment_date"))
        current_end = self._as_utc(subscription.get("expires_on"))
        # Invoices can arrive out of order: an older one never moves the period back.
        if expires_on and (current_end is None or expires_on > current_end):
            period["expires_on"] = expires_on
        where = {"subscription_id": code, "payment_service": self.instance_name}
        await self._kirak_update("subscriptions", where=where, data=period)
        # A charge means the subscription is running again (a non-renewing one was
        # re-enabled). Conditional, so a disable handled meanwhile is never revived.
        await self._kirak_update(
            "subscriptions", where={**where, "status__in": list(RENEWABLE_STATUSES)}, data={"status": ACTIVE_STATUS, "cancel_at_period_end": False},
        )
        created_id = await self._create_renewal(reference, {
            "user_id":          subscription["user_id"],
            "payment_email":    subscription.get("payment_email", ""),
            "payment_status":   "completed",
            "transaction_id":   reference,
            "transaction_type": RENEWAL_TYPE,
            "subscription_id":  code,
            "quantity":         1,
            "amount":           amount,
            "net_amount":       amount,
            "currency":         currency,
            "payment_service":  self.instance_name,
            "payment_meta":     {},
            "ipn_dump":         {
                "reference": reference, "paystack_transaction_id": verified.get("id"), "status": status,
                "invoice_code": invoice.get("invoice_code"), "subscription_id": code, "amount": amount,
                "gateway_amount": verified.get("amount"),
            },
        })
        if created_id is None:
            return {**result, "message": "Payment already recorded", "already_processed": True}
        return {
            **result, "message": "Subscription renewed", "transaction_id": created_id,
            "payment_status": "completed", "amount": amount, "currency": currency,
        }

    async def _on_invoice_payment_failed(self, invoice: dict[str, Any]) -> dict[str, Any]:
        """Paystack does not retry a failed subscription charge; the next cycle does."""
        code = (invoice.get("subscription") or {}).get("subscription_code")
        return await self._record_subscription_status(code, PAST_DUE_STATUS)

    async def _on_subscription_status(self, subscription: dict[str, Any]) -> dict[str, Any]:
        """subscription.not_renew: Paystack's non-renewing (cancelled at the period end). Stored as on
        every provider: ACTIVE until it ends, with cancel_at_period_end."""
        status = self._stored_status(subscription.get("status")) or ACTIVE_STATUS
        return await self._record_subscription_status(subscription.get("subscription_code"), status, True)

    async def _on_subscription_disable(self, subscription: dict[str, Any]) -> dict[str, Any]:
        """Ended: status complete (all invoices billed) or cancelled."""
        status = self._stored_status(subscription.get("status")) or CANCELLED_STATUS
        return await self._record_subscription_status(subscription.get("subscription_code"), status)

    async def _record_subscription_status(
        self, code: Optional[str], status: str, cancel_at_period_end: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Set the bound subscriptions row's status. A repeat, or any event after the
        subscription ended, changes nothing and reports no event."""
        row = await self._subscription_row(code)
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "subscription_id": code, "subscription_status": status, "user_id": row.get("user_id"),
        }
        data: dict[str, Any] = {"status": status}
        if cancel_at_period_end is not None:
            data["cancel_at_period_end"] = cancel_at_period_end
        unchanged = all(row.get(key) == value for key, value in data.items())
        if unchanged or row.get("status") in FINAL_SUBSCRIPTION_STATUSES:
            return {**result, "message": "Subscription unchanged", "already_processed": True}
        where = {"subscription_id": code, "payment_service": self.instance_name}
        await self._kirak_update("subscriptions", where=where, data=data)
        return {**result, "message": "Subscription updated"}

    async def _on_dispute(self, dispute: dict[str, Any]) -> dict[str, Any]:
        """Reported as a notification, found by the disputed transaction's reference; the
        row is not changed (a non-settled DISPUTED status would let a late completion
        event rewrite it). Disputes are answered in the Paystack dashboard."""
        row = await self._own_transaction((dispute.get("transaction") or {}).get("reference"))
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "message": "Dispute reported", "dispute_id": dispute.get("id"),
            "dispute_status": dispute.get("status"), "resolution": dispute.get("resolution"),
            "transaction_id": row["id"], "user_id": row.get("user_id"),
        }
        if dispute.get("refund_amount") is not None and dispute.get("currency"):
            currency = dispute["currency"].upper()
            result["amount"] = self._refund_amount(dispute["refund_amount"], currency)
            result["currency"] = currency
        return result

    # ------------------------------------------------------------------
    # Subscription helpers
    # ------------------------------------------------------------------

    async def _unbound_subscription(self, charge: dict[str, Any], user_id: Any) -> Optional[dict[str, Any]]:
        """The one subscription Paystack created for a first charge of user_id (charge:
        its ipn_dump fields customer_id, plan_id, authorization_code,
        authorization_signature, paystack_created_at), or None when there is none or
        more than one.

        Nothing Paystack sends names both, so a subscription qualifies only when it is
        the customer's, on the plan, active, held by no row of this instance (nor saved
        in subscriptions for another user by a checkout not claimed yet), on the
        charge's card, and not created before the charge (both Paystack times). That
        keeps an older subscription of the customer (from outside Kirak, another
        database on the same account, or one left unbound) from being taken for this
        one. Two that still qualify (two checkouts on one card) are ambiguous: nothing
        is bound rather than a guess. Raises on an unknown outcome.
        """
        customer_id, plan_id = charge.get("customer_id"), charge.get("plan_id")
        if not customer_id or not plan_id:
            return None
        if self._as_utc(charge.get("paystack_created_at")) is None:
            self.logger.info(
                f"[PAYSTACK] Charge {charge.get('reference')} has no transaction time; only its card is matched"
            )
        listed = await self._paystack_http(
            "GET", f"{SUBSCRIPTION_PATH}?{urlencode({'customer': customer_id, 'plan': plan_id})}",
        )
        candidates = []
        for subscription in listed if isinstance(listed, list) else []:
            code = subscription.get("subscription_code")
            if not code or subscription.get("status") != GATEWAY_ACTIVE_STATUS:
                continue
            if not self._same_card(subscription.get("authorization"), charge):
                continue
            if not self._created_in_time(subscription, charge):
                continue
            if await self._subscription_transaction(code) is not None:
                continue
            saved = await self._subscription_row(code)
            if saved is None or str(saved.get("user_id")) == str(user_id):
                candidates.append(subscription)
        if len(candidates) > 1:
            self.logger.warning(
                f"[PAYSTACK] Subscription of customer {customer_id} to plan {plan_id} is ambiguous: "
                f"{len(candidates)} unbound active subscriptions; not bound"
            )
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _same_card(authorization: Any, charge: dict[str, Any]) -> bool:
        """Whether a subscription's authorization is the first charge's: the same
        authorization_code, or, when the charge has none, the same card signature."""
        authorization = authorization if isinstance(authorization, dict) else {}
        if charge.get("authorization_code"):
            return authorization.get("authorization_code") == charge["authorization_code"]
        signature = charge.get("authorization_signature")
        return bool(signature) and authorization.get("signature") == signature

    def _created_in_time(self, subscription: dict[str, Any], charge: dict[str, Any]) -> bool:
        """False only when the subscription was created before the first charge's
        transaction (both Paystack times, UTC, known), so it cannot come from it. The
        Kirak row's created_at is not used: the database writes it in its own zone."""
        created = self._as_utc(subscription.get("createdAt"))
        charged = self._as_utc(charge.get("paystack_created_at"))
        if created is None or charged is None:
            return True
        return created >= charged

    def _recent(self, db_time: Any) -> bool:
        """Whether a row's created_at (naive, in the database's zone) is within
        AWAITING_WINDOW of now; unknown counts as recent. The naive value is read as
        UTC: the 48 hour window deliberately absorbs the database's time-zone offset."""
        created = self._as_utc(db_time)
        if created is None:
            return True
        return datetime.now(timezone.utc) - created <= AWAITING_WINDOW

    def _as_utc(self, value: Any) -> Optional[datetime]:
        """A stored datetime or an RFC 3339 / ISO string, as an aware datetime. A naive
        value is UTC: the CRUD fetch returns datetime columns as naive ISO strings."""
        parsed = value if isinstance(value, datetime) else self._parse_rfc3339(value, "subscription time")
        if parsed is None or parsed.tzinfo:
            return parsed
        return parsed.replace(tzinfo=timezone.utc)

    async def _save_subscription(self, row: dict[str, Any], subscription: dict[str, Any]) -> None:
        """Create the subscriptions row for a bound subscription, unless a redelivery
        already did. Two deliveries doing this at once rely on the unique
        subscriptions.subscription_id: the second create fails and its webhook is
        redelivered, which then finds the row."""
        code = subscription["subscription_code"]
        if await self._subscription_row(code) is not None:
            return
        await self._kirak_create("subscriptions", {
            "user_id":         row["user_id"],
            "payment_service": self.instance_name,
            "subscription_id": code,
            "payment_email":   row.get("payment_email", ""),
            "plan_id":         self._row_plan(row) or "",
            "amount":          row.get("amount") or 0,
            "net_amount":      row.get("amount") or 0,
            "currency":        row.get("currency"),
            "status":          self._stored_status(subscription.get("status")),
            "expires_on":      self._payment_date(subscription.get("next_payment_date")),
        })

    async def _subscription_row(self, code: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's subscriptions row, or None."""
        if not code:
            return None
        rows = await self._kirak_fetch("subscriptions", {
            "subscription_id": code,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _subscription_transaction(self, code: Optional[str]) -> Optional[dict[str, Any]]:
        """The first-charge row of this instance bound to a subscription code, or None."""
        if not code:
            return None
        rows = await self._kirak_fetch("transactions", {
            "subscription_id": code,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    def _payment_date(self, value: Any) -> Optional[datetime]:
        return self._parse_rfc3339(value, "next_payment_date")

    def _stored_status(self, status: Optional[str]) -> Optional[str]:
        """Paystack's subscription status as Kirak's: "attention" (a renewal failed) -> PAST_DUE."""
        return self._subscription_status(status)

    @staticmethod
    def _row_plan(row: dict[str, Any]) -> Optional[str]:
        """The plan code initiate_payment kept on a subscription row."""
        meta = row.get("payment_meta")
        return meta.get("subscription_plan_id") if isinstance(meta, dict) else None

    @staticmethod
    def _plan_code(verified: dict[str, Any]) -> Optional[str]:
        """A verified transaction's plan code: plan_object ({} without a plan), else plan."""
        plan = verified.get("plan")
        return (verified.get("plan_object") or {}).get("plan_code") or (plan if isinstance(plan, str) else None)

    # ------------------------------------------------------------------
    # Transaction helpers
    # ------------------------------------------------------------------

    async def _own_transaction(self, reference: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a Paystack reference, or None.

        The reference is stored before Paystack is called, so no row needs the metadata
        tag as a fallback, and a bare Kirak row id is never used to bind one.
        """
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": reference,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    def _same_charge(self, verified: dict[str, Any], row: dict[str, Any], reference: str) -> bool:
        """Whether a verified transaction is the row's own charge: same reference, and
        Kirak ids in the metadata, where present, naming this row and instance."""
        if verified.get("reference") != reference:
            return False
        metadata = self._metadata(verified)
        tagged_tid = metadata.get("kirak_transaction_id")
        if tagged_tid is not None and str(tagged_tid) != str(row.get("id")):
            return False
        tagged_instance = metadata.get("kirak_instance")
        return tagged_instance is None or tagged_instance == self.instance_name

    def _confirms(self, verified: dict[str, Any], row: dict[str, Any], reference: str) -> bool:
        """Whether a verified transaction is the row's charge (_same_charge), in the row's
        currency, for the amount asked for. amount includes fees when the account passes
        them to the customer; requested_amount is then what was asked. A subscription's
        plan sets its price, so its first charge is confirmed by the plan instead."""
        if not self._same_charge(verified, row, reference):
            return False
        if row.get("transaction_type") == SUBSCRIPTION_TYPE:
            plan = self._row_plan(row)
            return bool(plan) and self._plan_code(verified) == plan and bool(verified.get("currency"))
        currency = (row.get("currency") or "").upper()
        if (verified.get("currency") or "").upper() != currency:
            return False
        expected = int(self._to_gateway_amount(self._charged_total(row), currency))
        amount = verified.get("amount")
        if amount == expected:
            return True
        return verified.get("requested_amount") == expected and isinstance(amount, int) and amount >= expected

    @staticmethod
    def _metadata(verified: dict[str, Any]) -> dict[str, Any]:
        """A transaction's metadata as a dict: Paystack returns an object, a JSON
        string (charge_authorization), "" or 0."""
        metadata = verified.get("metadata")
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                return {}
        return metadata if isinstance(metadata, dict) else {}

    def _charged_amount(self, verified: dict[str, Any], row: dict[str, Any], currency: str) -> int:
        """What Paystack charged, in minor units. A fee-inclusive XOF/RWF amount can be
        off the x100 grid; completion must not fail on it (every redelivery would), so
        the row's total is reported then and the raw amount is kept in ipn_dump."""
        try:
            return self._from_gateway_amount_lenient(verified["amount"], currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[PAYSTACK] Charged {verified['amount']} {currency} is off the minor-unit grid")
        return self._charged_total(row)

    def _refund_amount(self, value: Any, currency: str) -> int:
        """A refund amount (a JSON string or number, never read as float) in minor units.
        One off the XOF/RWF x100 grid is rounded half up rather than failing the webhook
        on every redelivery; the raw amount is kept in ipn_dump."""
        try:
            return self._from_gateway_amount_lenient(str(value), currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[PAYSTACK] Refund {value} {currency} is off the minor-unit grid; rounded")
        gateway_exponent = self.CURRENCY_EXPONENTS.get(currency, exponent(currency))
        exact = Decimal(str(value)).scaleb(exponent(currency) - gateway_exponent)
        return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))

    @staticmethod
    def _error_message(error: KirakException) -> Optional[str]:
        """The message of a Paystack error body ({"status": false, "message": ...})."""
        body = error.details.get("body")
        if not isinstance(body, dict):
            return None
        return body.get("message")

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _paystack_http(self, method: str, path: str, *, json: Any = None, allow_no_data: bool = False) -> Any:
        """Call a Paystack endpoint and return the envelope's "data". Raises like
        http.request_json; a 2xx whose envelope is not {"status": true, "data": ...} is an
        unknown outcome (GatewayUnavailable). allow_no_data is for endpoints that answer
        only {"status": true, "message"} (subscription disable): data, if any, is
        returned then."""
        body = await http.request_json(
            self._http, method, self.base_url + path, error_code=PAYSTACK_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json,
            headers={"Authorization": f"Bearer {self._secret_key}"},
        )
        if not isinstance(body, dict) or body.get("status") is not True:
            raise GatewayUnavailable(PAYSTACK_CODE, "PAYSTACK returned a response without data")
        if allow_no_data:
            return body.get("data")
        if not isinstance(body.get("data"), (dict, list)):
            raise GatewayUnavailable(PAYSTACK_CODE, "PAYSTACK returned a response without data")
        return body["data"]
