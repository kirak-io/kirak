# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Flutterwave payment provider (API v3).

Every gateway call goes through one seam, _flutterwave_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK: rave_python
needs Python >= 3.10 and targets Flutterwave's v2 APIs.

One-time payment (webhooks find the row by the tx_ref stored on it, within this
instance; the tx_ref is Kirak's own and is stored before Flutterwave is called):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex>
                     -- POST /v3/payments --> url = data.link
    buyer pays on Flutterwave's page; a failed attempt keeps the page open, so one
    tx_ref can have several transactions (failed ones first)
    charge.completed -- GET /v3/transactions/{data.id}/verify (tx_ref, status,
                        currency, amount, meta)
                     successful --> claim_completion --> COMPLETED
                     failed     --> row stays PENDING (the buyer may retry)
    verify_payment -- verify by id (or by tx_ref) --> PROCESSING; a checkout is never
                      FAILED (only a PROCESSING off-session charge, see below)

Refund (no refund webhook unless Flutterwave support enables it, so one rule for both
paths: a refund is recorded when Flutterwave accepts it; a payout that fails later is
only noted):

    refund_payment -- POST /v3/transactions/{id}/refund --> _record_refund
    refund webhook (a bare refund object, no "event") -- GET /v3/transactions/{id}/verify
                   + GET /v3/refunds/{id} --> _record_refund (or refund_issue noted)

Subscription (a payment plan through the same payment link; Flutterwave subscribes the
customer on the first charge, and lists the subscription by that charge's id):

    initiate_payment(type subscription) -- GET /v3/payment-plans/{id} (currency, price)
                     -- POST /v3/payments with payment_plan --> PENDING row
    charge.completed -- verify (as above) --> GET /v3/subscriptions?transaction_id=
                        --> exactly one on the row's plan and email? bind it
                        (subscriptions row + row.subscription_id) --> COMPLETED
    verify_payment (or another attempt's charge.completed)
                     -- a COMPLETED row still unbound? the same lookup binds it
    subscription.cancelled (no subscription id) -- GET /v3/subscriptions?email=&plan=
                        &status=cancelled --> listed rows of this instance CANCELLED

Renewals are not recorded: a renewal's charge.completed names no subscription.

Disputes are read-only (GET /v3/chargebacks); a chargeback.* webhook carries only the
charge's flw_ref, so the chargeback is re-read to find the tx_ref of the row.

Saved cards (the card token of a paid one-time checkout, read from verify: the webhook
has none) and off-session charges (the off-session row holds its tx_ref, so
charge.completed finds it the same way):

    initiate_payment(save_payment_method) -- flag + consent on the row
    charge.completed -- verify --> card.token? save it (method_store) --> claim
    detach_payment_method -- local only (Flutterwave has no token delete API)
    charge_off_session -- row PENDING, transaction_id = kirak-<32 random hex>
                       -- POST /v3/tokenized-charges
                       --> PROCESSING / REQUIRES_ACTION (3DS redirect) / FAILED
    charge.completed -- verify --> successful: claim_completion --> COMPLETED
                                   failed: FAILED only while PROCESSING (no customer)

The webhook's verif-hash header is a static shared secret, not a signature, so every
state change is re-verified with the API first. Events carry no id: a delivery is
deduplicated on the sha256 of its raw body, and every handler is idempotent on the row.
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..utils.constants import SUBSCRIPTION_CANCELED
from ..utils.constants import DISPUTE_LOST, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import (
    SupportsCancelSubscription, SupportsDisputeRead, SupportsOffSessionCharge, SupportsPaymentMethods,
)
from ..utils import method_store
from ..utils.constants import GATEWAY_RETRY, OFF_SESSION_TYPE, REQUIRES_ACTION
from ..utils.currency import exponent, format_major

FLUTTERWAVE_CODE = "FLUTTERWAVE"
BASE_URL = "https://api.flutterwave.com/v3"
# One host for both modes: the secret key decides test or live. Only the test prefix is
# documented, so a mismatch is logged, not rejected.
ENVIRONMENTS = {"test": "FLWSECK_TEST-", "live": "FLWSECK-"}
PAYMENTS_PATH = "/payments"
TRANSACTIONS_PATH = "/transactions"
VERIFY_BY_REFERENCE_PATH = "/transactions/verify_by_reference"
REFUNDS_PATH = "/refunds"
REFERENCE_PREFIX = "kirak-"
ABSOLUTE_URL_PREFIXES = ("https://", "http://")
ENVELOPE_SUCCESS = "success"
ENVELOPE_ERROR = "error"
CHARGE_SUCCESSFUL = "successful"
CHARGE_FAILED = "failed"
CHARGE_COMPLETED = "charge.completed"
# The key naming a legacy-format webhook's type ({"id", "txRef", "status", "event.type"}).
LEGACY_EVENT_TYPE_KEY = "event.type"
AMOUNT_NOT_REPRESENTABLE = "AMOUNT_NOT_REPRESENTABLE"
# Not Flutterwave events: result event_types that report no neutral event.
UNCONFIRMED_EVENT = "charge.completed.unconfirmed"
FAILED_ATTEMPT_EVENT = "charge.completed.failed_attempt"
# Flutterwave sends a refund webhook without an event name; Kirak names it by what the
# verified refund did to the row.
REFUND_EVENT = "refund"
REFUND_COMPLETED_EVENT = "refund.completed"
REFUND_UNCONFIRMED_EVENT = "refund.unconfirmed"
REFUND_ISSUE_EVENT = "refund.issue"
# "completed" means initiated and pending disbursement; "completed-<channel>" is done.
REFUND_STARTED_STATUSES = ("completed", "processing", "pending-momo")
REFUND_DONE_PREFIX = "completed-"
# A refund status, or its meta.disburse_status, when the refund or its payout failed.
REFUND_FAILED = "failed"
# Flutterwave's documented not-found answer is {"status": "error", "message": "No
# transaction was found for this id", "data": null}, seen as a 2xx or a 400/404 (never
# 401: a bad key has the same body). verify_by_reference is assumed to answer with the
# same prefix; its wording is not documented.
NOT_FOUND_STATUSES = (400, 404)
NOT_FOUND_MESSAGE_PREFIX = "No transaction was found"
HTTP_CONFLICT = 409
SUBSCRIPTION_TYPE = "subscription"
PAYMENT_PLANS_PATH = "/payment-plans"
SUBSCRIPTIONS_PATH = "/subscriptions"
CHARGEBACKS_PATH = "/chargebacks"
SUBSCRIPTION_CANCELLED = "subscription.cancelled"
# Events whose body has no id or time, so a second genuine event (a resubscribe then a
# cancel on the same plan) is byte-identical to the first: not deduplicated on the body
# hash. Their handlers write only on API evidence, conditionally, and never revive a
# final state, so a repeat reports nothing.
BODY_REPEATING_EVENTS = (SUBSCRIPTION_CANCELLED,)
# A subscription's status in GET /v3/subscriptions (a filter value too).
GATEWAY_CANCELLED = "cancelled"
# A subscription's or payment plan's status while it runs.
GATEWAY_ACTIVE = "active"
CANCELLED_STATUS = SUBSCRIPTION_CANCELED
# Stored subscriptions.status values no Flutterwave event moves on from.
FINAL_SUBSCRIPTION_STATUSES = (CANCELLED_STATUS,)
CHARGEBACK_INITIATED = "chargeback.initiated"
# docs/chargebacks names accepted, declined and lost; won and reversed are chargeback
# statuses whose events are not documented, handled the same way if they are sent.
CHARGEBACK_UPDATES = (
    "chargeback.accepted", "chargeback.declined", "chargeback.lost", "chargeback.won", "chargeback.reversed",
)
# Rows read at most per lookup: the models' max_limit (fetch returns 10 when no limit is
# given).
FETCH_LIMIT = 1000
# Pages of GET /v3/subscriptions read at most for one subscription.cancelled.
MAX_LIST_PAGES = 50
TOKENIZED_CHARGES_PATH = "/tokenized-charges"
SAVE_METADATA_KEY = "save_payment_method"
CARD_METHOD_TYPE = "card"
# docs/tokenization: a card token is "valid for one year only", from the charge that made it.
TOKEN_LIFETIME = timedelta(days=365)
# A card's expiry on verify is "MM/YY".
EXPIRY_SEPARATOR = "/"
CENTURY = 2000
HTTP_BAD_REQUEST = 400
# ISO 3166-1 alpha-2, as Flutterwave's country field takes.
COUNTRY_CODE_LENGTH = 2
# Not a Flutterwave event: the result event_type of a verified failed charge that fails
# an off-session row.
OFF_SESSION_FAILED_EVENT = "charge.completed.off_session_failed"
# Marks an ipn_dump written from a verified success (verify_payment), as opposed to a
# success only the tokenized-charges call reported.
VERIFIED_SUCCESS_KEY = "verified_success"


class FlutterwaveProvider(
    PaymentProvider, SupportsCancelSubscription, SupportsDisputeRead, SupportsPaymentMethods,
    SupportsOffSessionCharge,
):
    """
    Flutterwave (API v3) implementation of PaymentProvider.

    Config keys: secret_key and secret_hash (secrets, from env; secret_hash is the
    webhook secret hash set in the dashboard, which Flutterwave sends as verif-hash);
    environment ("test" default, or "live", checked against the key's prefix: only
    logged), success_url (sent as redirect_url when absolute; an absolute one is
    required for off-session charges), country (the merchant's ISO country code, which
    Flutterwave requires on off-session charges).

    Subscriptions on a Flutterwave payment plan can be cancelled (immediately) but not
    changed or paused, and have no billing portal; their renewals are not recorded.
    Disputes are read-only: merchants answer chargebacks in the Flutterwave dashboard.

    Saved cards are the card tokens of paid one-time checkouts; Flutterwave has no way
    to save a card without a charge, and none to delete a token.
    """

    TYPE_NAME = "flutterwave"
    # The refund API takes no idempotency key: refund_payment replays a retry locally
    # and refuses one whose first call's outcome is unknown.
    REFUND_IDEMPOTENT_AT_GATEWAY = False
    SECRET_FIELDS = _specs.FLUTTERWAVE.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "verif-hash"
    # Major-unit decimals, ISO 4217 exponents (no documented deviation).
    MAJOR_UNITS = True
    # One-time checkouts only; a subscription with save_payment_method is a 501.
    SAVES_DURING_PAYMENT = True
    SUBSCRIPTION_STATUS_MAP = {"CANCELLED": SUBSCRIPTION_CANCELED}
    # initiated: the chargeback is open; declined: Kirak's merchant contested it; accepted: conceded
    REFUND_STATUS_MAP = {"COMPLETED": REFUND_SUCCEEDED}
    DISPUTE_STATUS_MAP = {
        "INITIATED": DISPUTE_NEEDS_RESPONSE,
        "DECLINED": DISPUTE_UNDER_REVIEW,
        "ACCEPTED": DISPUTE_LOST,
    }
    EVENT_MAP = {
        CHARGE_COMPLETED: "payment_completed",
        OFF_SESSION_FAILED_EVENT: "payment_failed",
        REFUND_COMPLETED_EVENT: "refund_completed",
        SUBSCRIPTION_CANCELLED: "subscription_cancelled",
        CHARGEBACK_INITIATED: "dispute_created",
        **{event: "dispute_updated" for event in CHARGEBACK_UPDATES},
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("secret_key", "secret_hash")
        environment = config.get("environment", "test")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        if not config["secret_key"].startswith(ENVIRONMENTS[environment]):
            self.logger.warning(
                f"[FLUTTERWAVE] Instance '{self.instance_name}': environment '{environment}' expects a "
                f"secret key starting with {ENVIRONMENTS[environment]}"
            )
        self.environment: str = environment
        self.base_url: str = BASE_URL
        self._secret_key: str = config["secret_key"]
        self._secret_hash: str = config["secret_hash"]
        self.success_url: str = config.get("success_url", "")
        self.country: str = (config.get("country") or "").upper()
        valid_country = len(self.country) == COUNTRY_CODE_LENGTH and self.country.isascii() and self.country.isalpha()
        if self.country and not valid_country:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': country must be a 2-letter ISO country code, "
                f"got '{config.get('country')}'",
                config_key=f"payments.providers.{self.instance_name}.country",
            )
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[FLUTTERWAVE] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "test", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/balances", timeout=timeout,
                                  headers={"Authorization": f"Bearer {self._secret_key}"})
        if not response.is_success:
            return http_failure(response, "Flutterwave", resource=False)
        return CheckResult.ok("Flutterwave accepted the secret key (read the balances)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Flutterwave Standard payment link for amount x quantity and return
        it as url. No link expiry is sent: a failed attempt keeps the page open, and the
        row stays PENDING until a verified successful transaction completes it. For type
        "subscription" the link carries the payment plan (subscription_plan_id), whose
        price is charged instead (see _plan_price)."""
        if params.get("save_payment_method") and params.get("type") == SUBSCRIPTION_TYPE:
            raise KirakException(
                "Flutterwave cannot save a card from a subscription", code="NOT_SUPPORTED", status_code=501,
            )
        email = params.get("payment_email")
        if not email:
            raise KirakException(
                "payment_email is required for Flutterwave", code="MISSING_PAYMENT_EMAIL", status_code=400,
            )
        plan = params.get("subscription_plan_id")
        is_subscription = params.get("type") == SUBSCRIPTION_TYPE
        if is_subscription and not plan:
            raise KirakException(
                "subscription_plan_id is required", code="MISSING_SUBSCRIPTION_PLAN_ID", status_code=400,
            )
        if is_subscription and not self._is_id(plan):
            raise KirakException(
                "subscription_plan_id must be a Flutterwave payment plan id (a number)",
                code="INVALID_SUBSCRIPTION_PLAN_ID", status_code=400,
            )
        currency = params["currency"].upper()
        amount = int(params["amount"])
        if is_subscription:
            amount = await self._plan_price(plan, currency, amount * int(params.get("quantity", 1)))
            # Kept on the row: the subscription found for the first charge must be on it.
            params = dict(params, quantity=1, payment_meta={
                **(params.get("payment_meta") or {}), "subscription_plan_id": str(plan),
            })
        if params.get("save_payment_method"):
            # Read back by charge.completed, which saves the card.
            params = dict(params, payment_meta={
                **(params.get("payment_meta") or {}), SAVE_METADATA_KEY: True, "consent": params["consent"],
            })
        # Converted before the row is saved, so an amount Flutterwave cannot take saves nothing.
        major = format_major(self._to_gateway_amount(amount * int(params.get("quantity", 1)), currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        # Random, not derived from idempotency_key: tx_ref must be unique per transaction
        # on the account, which another Kirak database could otherwise repeat.
        tx_ref = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        # Stored before the call, so a payment Flutterwave creates always has its row.
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": tx_ref})
        body: dict[str, Any] = {
            "tx_ref": tx_ref, "amount": major, "currency": currency, "customer": {"email": email},
            "meta": {"kirak_transaction_id": str(db_tid), "kirak_instance": self.instance_name},
        }
        # The module default is a relative path, which Flutterwave cannot redirect to.
        if self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            body["redirect_url"] = self.success_url
        if is_subscription:
            body["payment_plan"] = int(plan)
        try:
            created = await self._flutterwave_http("POST", PAYMENTS_PATH, json=body)
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the link (and tx_ref is never
            # reused), so nothing can be paid on this row.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed",
                "ipn_dump": {"error_status": e.details.get("status"), "error": self._error_message(e)},
            })
            raise
        url = created.get("link") if isinstance(created, dict) else None
        if not url:
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned no payment link")
        return create_success_response(data={"url": url, "reference": tx_ref, "transaction_id": db_tid})

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a payment by its tx_ref (payment_id), or by the Flutterwave transaction
        id of the redirect (flutterwave_transaction_id), which must carry that tx_ref.
        Never completes the row (only charge.completed does) and never fails a checkout: a
        failed attempt leaves it open for another (only a PROCESSING off-session charge is
        failed, see _fail_off_session), and one of a settled row reports no outcome.
        data["status"] is the row's status
        after this call. A subscription's completed first charge still unbound is bound
        here (no Flutterwave event can bind it later)."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        verified = await self._verify_charge(params.get("flutterwave_transaction_id"), reference) or {}
        status = verified.get("status")
        data: dict[str, Any] = {
            "transaction_id": row["id"], "reference": reference, "flutterwave_status": status,
            "flutterwave_transaction_id": verified.get("id"),
        }
        if not verified:
            data["outcome"] = "not_found"
        elif status == CHARGE_SUCCESSFUL and self._confirms(verified, row, reference):
            await self.update_unless_settled(row["id"], {
                "payment_status": "processing",
                "ipn_dump": {**self._charge_dump(verified, reference), VERIFIED_SUCCESS_KEY: True},
            })
        elif status == CHARGE_SUCCESSFUL or verified.get("tx_ref") != reference:
            data["outcome"] = "not_confirmed"
        elif status == CHARGE_FAILED and row.get("payment_status") not in SETTLED_STATUSES:
            data["outcome"] = "failed" if await self._fail_off_session(row, verified) else "attempt_failed"
        subscription_id = row.get("subscription_id") or await self._bind_late(row)
        if subscription_id:
            data["subscription_id"] = subscription_id
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a completed payment (payment_id = its tx_ref): in full, or amount
        (minor units of the transaction's currency). Flutterwave sends no refund webhook
        by default, so an accepted refund is recorded now. Flutterwave v3 takes no
        idempotency key."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        gateway_id = (row.get("ipn_dump") or {}).get("flutterwave_transaction_id")
        if row.get("payment_status") not in SETTLED_STATUSES or not gateway_id:
            raise KirakException(
                f"Transaction {reference} is not completed", code="TRANSACTION_NOT_COMPLETED",
                status_code=HTTP_CONFLICT,
            )
        # A refund is in the charge's currency; another would convert with the wrong exponent.
        currency = (row.get("currency") or params.get("currency") or "").upper()
        body: dict[str, Any] = {}
        if params.get("amount"):
            body["amount"] = format_major(self._to_gateway_amount(int(params["amount"]), currency))
        refund = await self._flutterwave_http("POST", f"{TRANSACTIONS_PATH}/{gateway_id}/refund", json=body)
        if not isinstance(refund, dict):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned a refund that is not an object")
        status = refund.get("status") or ""
        data: dict[str, Any] = {"refund_id": refund.get("id"), "status": status, "transaction_id": row["id"]}
        if refund.get("id") is not None and self._refund_failed(refund):
            await self._note_refund_issue(row, refund)
            return create_success_response(data=data)
        if refund.get("id") is None or refund.get("amount_refunded") is None or not self._refund_accepted(status):
            self.logger.warning(f"[FLUTTERWAVE] Refund of {reference} answered {status!r}; not recorded")
            return create_success_response(data=data)
        _, payment_status = await self._apply_refund(row, refund, currency)
        data["payment_status"] = payment_status
        return create_success_response(data=data)

    # ------------------------------------------------------------------
    # SupportsCancelSubscription / SupportsDisputeRead
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel a subscription now. Flutterwave's API has no cancel at the end of the
        billing period, so at_period_end=True is NOT_SUPPORTED (501). When Flutterwave
        answers the subscription as cancelled, this instance's row is marked CANCELLED
        at once (subscription.cancelled is matched only through a list that may lag), so
        the later webhook finds it ended and reports nothing."""
        subscription_id = self._required_param(params, "subscription_id")
        if params.get("at_period_end"):
            raise KirakException(
                "Flutterwave cannot cancel a subscription at the end of the billing period",
                code="NOT_SUPPORTED", status_code=501,
            )
        if not self._is_id(subscription_id):
            raise KirakException(
                "subscription_id must be a Flutterwave subscription id (a number)",
                code="INVALID_SUBSCRIPTION_ID", status_code=400,
            )
        cancelled = await self._flutterwave_http("PUT", f"{SUBSCRIPTIONS_PATH}/{subscription_id}/cancel")
        if isinstance(cancelled, dict) and str(cancelled.get("status") or "").lower() == GATEWAY_CANCELLED:
            await self._kirak_update("subscriptions", where={
                "subscription_id": str(subscription_id), "payment_service": self.instance_name,
                "status__not_in": list(FINAL_SUBSCRIPTION_STATUSES),
            }, data={"status": CANCELLED_STATUS})
        return create_success_response(data={"subscription_id": str(subscription_id), "status": CANCELLED_STATUS})

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a chargeback by its Flutterwave chargeback id (the id chargeback webhooks
        carry); v3 has no single-chargeback endpoint, so it is the list filtered by id."""
        dispute_id = self._required_param(params, "dispute_id")
        if not self._is_id(dispute_id):
            raise KirakException(
                "dispute_id must be a Flutterwave chargeback id (a number)", code="INVALID_DISPUTE_ID", status_code=400,
            )
        found = [c for c in await self._chargebacks({"id": str(dispute_id)}) if str(c.get("id")) == str(dispute_id)]
        if not found:
            raise KirakException(f"No chargeback {dispute_id}", code="DISPUTE_NOT_FOUND", status_code=404)
        return create_success_response(data={
            "dispute_id": found[0]["id"], "status": found[0].get("status"), "dispute": found[0],
        })

    # ------------------------------------------------------------------
    # SupportsPaymentMethods / SupportsOffSessionCharge
    # ------------------------------------------------------------------

    async def detach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Flutterwave has no API to delete a card token, so the method is removed only in
        Kirak (the operation marks the row REVOKED)."""
        self.logger.info(
            f"[FLUTTERWAVE] Payment method {params['method'].get('id')} removed locally; its token stays usable "
            "at Flutterwave until it expires"
        )
        return create_success_response(data={})

    async def set_default_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Flutterwave has no default card; the choice is kept only in payment_methods."""
        return create_success_response(data={})

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """Charge a saved card token with the email it was saved with (only that email
        can charge it). A new random tx_ref is stored on the PENDING row before the call;
        charge.completed (re-verified) completes the row, so a success here leaves it
        PROCESSING. Flutterwave v3 takes no idempotency key: a retry is replayed from the
        row, so the gateway is called at most once per row."""
        self._require_off_session_config()
        method = params["method"]
        email = (method.get("meta") or {}).get("email")
        if not email:
            raise KirakException(
                "The saved card has no email to charge it with", code="MISSING_PAYMENT_EMAIL", status_code=400,
            )
        self._require_unexpired(method)
        currency = params["currency"].upper()
        # Converted before the row is saved, so an amount Flutterwave cannot take saves nothing.
        major = format_major(self._to_gateway_amount(int(params["amount"]), currency))
        tid = await self._save_off_session_transaction(params)
        # Random, not derived from idempotency_key: another Kirak database on the same
        # account with the same user id and key would get the same tx_ref and could then
        # complete or refund this charge.
        tx_ref = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        # Stored before the call, so charge.completed finds the row whatever the outcome.
        await self._kirak_update("transactions", where={"id": tid}, data={"transaction_id": tx_ref})
        body = {
            "token": method["gateway_method_id"], "email": email, "amount": major, "currency": currency,
            "country": self.country, "tx_ref": tx_ref, "redirect_url": self.success_url,
            "meta": {"kirak_transaction_id": str(tid), "kirak_instance": self.instance_name},
        }
        try:
            charge = await self._flutterwave_http("POST", TOKENIZED_CHARGES_PATH, json=body)
        except GatewayUnavailable as e:
            return await self._off_session_unknown_charge(tid, tx_ref, e)
        except KirakException as e:
            return await self._off_session_refused(tid, tx_ref, e)
        if not isinstance(charge, dict):
            unreadable = GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned a charge that is not an object")
            return await self._off_session_unknown_charge(tid, tx_ref, unreadable)
        return await self._off_session_outcome(tid, tx_ref, charge)

    def _require_off_session_config(self) -> None:
        """Flutterwave requires country and redirect_url on a tokenized charge; without
        them no charge is attempted and nothing is saved."""
        if not self.country:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': country (the merchant's ISO country code) is required "
                "for off-session charges",
                config_key=f"payments.providers.{self.instance_name}.country",
            )
        if not self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': an absolute success_url is required for off-session "
                "charges (Flutterwave's redirect_url)",
                config_key=f"payments.providers.{self.instance_name}.success_url",
            )

    def _require_unexpired(self, method: dict[str, Any]) -> None:
        """Refuse a card past its expiry month, or a token past its one year, when known."""
        now = datetime.now(timezone.utc)
        month, year = method.get("exp_month"), method.get("exp_year")
        card_expired = bool(month and year) and (int(year), int(month)) < (now.year, now.month)
        token_expires = self._token_expiry(method)
        if card_expired or (token_expires is not None and token_expires <= now):
            raise KirakException(
                "The saved card or its Flutterwave token has expired", code="PAYMENT_METHOD_EXPIRED", status_code=400,
            )

    async def _off_session_unknown_charge(self, tid: str, tx_ref: str, error: KirakException) -> dict[str, Any]:
        """PROCESSING with outcome unknown, reporting the tx_ref like a replay does."""
        result = await self._off_session_unknown(tid, error)
        result["data"]["gateway_payment_id"] = tx_ref
        return result

    async def _off_session_outcome(self, tid: str, tx_ref: str, charge: dict[str, Any]) -> dict[str, Any]:
        """A tokenized-charges answer: failed -> FAILED, successful (NOAUTH) -> PROCESSING
        until the re-verified charge.completed completes the row (the row's own status is
        reported), a 3DS redirect (the default) -> REQUIRES_ACTION at that URL, anything
        else -> PROCESSING."""
        status = charge.get("status")
        if charge.get("tx_ref") not in (None, tx_ref):
            self.logger.warning(f"[FLUTTERWAVE] Tokenized charge answered for tx_ref {charge.get('tx_ref')}, sent {tx_ref}")
        ipn_dump = {
            "tx_ref": tx_ref, "flutterwave_transaction_id": charge.get("id"), "status": status,
            "auth_model": charge.get("auth_model"), "processor_response": charge.get("processor_response"),
        }
        if status == CHARGE_FAILED:
            decline_code = self._decline_code(charge)
            await self.update_unless_settled(tid, {
                "payment_status": "failed", "ipn_dump": {**ipn_dump, "decline_code": decline_code},
            })
            return self._off_session_result(tid, "failed", tx_ref, decline_code)
        if status == CHARGE_SUCCESSFUL:
            await self.update_unless_settled(tid, {"payment_status": "processing", "ipn_dump": ipn_dump})
            row = (await self._kirak_fetch("transactions", {"id": tid}, 1))[0]
            return self._off_session_result(tid, row["payment_status"], tx_ref)
        redirect = self._authorization_redirect(charge)
        if redirect:
            await self.update_unless_settled(tid, {"payment_status": REQUIRES_ACTION, "ipn_dump": ipn_dump})
            result = self._off_session_result(tid, REQUIRES_ACTION, tx_ref)
            result["data"]["action_url"] = redirect
            return result
        await self.update_unless_settled(tid, {"payment_status": "processing", "ipn_dump": ipn_dump})
        return self._off_session_result(tid, "processing", tx_ref)

    async def _off_session_refused(self, tid: str, tx_ref: str, error: KirakException) -> dict[str, Any]:
        """A definite 4xx. A 400 is Flutterwave declining the charge (e.g. "Wrong token or
        email passed") and is returned FAILED with its message; any other 4xx is a bad
        request (a wrong key) and raises."""
        status = error.details.get("status")
        message = self._error_message(error)
        decline_code = message or CHARGE_FAILED
        await self.update_unless_settled(tid, {
            "payment_status": "failed",
            "ipn_dump": {"tx_ref": tx_ref, "error_status": status, "error": message, "decline_code": decline_code},
        })
        if status != HTTP_BAD_REQUEST:
            raise error
        return self._off_session_result(tid, "failed", tx_ref, decline_code)

    async def _fail_off_session(self, row: dict[str, Any], verified: dict[str, Any]) -> bool:
        """Fail an off-session row still PROCESSING (a NOAUTH or pending charge, or one
        whose outcome was unknown) on a verified failed charge confirmed as its own: no
        customer is there to try again. A REQUIRES_ACTION row is left to the customer,
        like a checkout. A row whose stored charge is a verified success, or another
        charge than this one, is not failed: a late failed attempt of the same tx_ref
        must not fail a charge that went through. Whether the row was written."""
        if row.get("transaction_type") != OFF_SESSION_TYPE or row.get("payment_status") != "processing":
            return False
        if verified.get("status") != CHARGE_FAILED or not self._confirms(verified, row, row["transaction_id"]):
            return False
        # Re-read just before the write: another request may have verified a success
        # meanwhile. ipn_dump is JSON, so this cannot go into the update's where; the
        # window left is the one between this read and the write.
        current = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1) or [{}])[0]
        if current.get("payment_status") != "processing" or self._holds_other_outcome(current, verified):
            return False
        ipn_dump = {**self._charge_dump(verified, row["transaction_id"]), "decline_code": self._decline_code(verified)}
        updated = await self._kirak_update(
            "transactions", where={"id": row["id"], "payment_status": "processing"},
            data={"payment_status": "failed", "ipn_dump": ipn_dump},
        )
        return bool(((updated or {}).get("data") or {}).get("updated_count", 0))

    @staticmethod
    def _holds_other_outcome(row: dict[str, Any], verified: dict[str, Any]) -> bool:
        """Whether the row's stored charge is a success verify confirmed, or another
        charge than the verified one (an unknown outcome stores no charge id). A success
        only the tokenized-charges call reported does not block: verify saying that
        charge failed is the outcome."""
        dump = row.get("ipn_dump") or {}
        stored_id = dump.get("flutterwave_transaction_id")
        if dump.get(VERIFIED_SUCCESS_KEY) is True:
            return True
        return stored_id is not None and str(stored_id) != str(verified.get("id"))

    def _authorization_redirect(self, charge: dict[str, Any]) -> Optional[str]:
        """data.meta.authorization.redirect: the page where the customer authorizes a
        3DS charge, or None."""
        authorization = self._meta(charge).get("authorization")
        if not isinstance(authorization, dict):
            return None
        return authorization.get("redirect") or None

    @staticmethod
    def _decline_code(charge: dict[str, Any]) -> str:
        return charge.get("processor_response") or CHARGE_FAILED

    async def _save_card(self, row: dict[str, Any], verified: dict[str, Any]) -> None:
        """Save the card token of a verified checkout whose buyer asked for it. The token
        is on verify only (not in the webhook), charges only with the email of this
        charge, and lives a year from it (meta.token_expires_at). A card the user already
        has saved on this instance under another token (the same card_identity: first 6
        and last 4 digits and expiry) keeps only the token that expires last (see
        _keep_longest_token); the others are revoked only locally (they cannot be
        deleted)."""
        card = verified.get("card") if isinstance(verified.get("card"), dict) else {}
        token = card.get("token")
        if not token:
            self.logger.info(f"[FLUTTERWAVE] Payment {verified.get('tx_ref')} has no card token; not saved")
            return
        exp_month, exp_year = self._card_expiry(card.get("expiry"))
        customer = verified.get("customer") or {}
        meta: dict[str, Any] = {"email": customer.get("email") or row.get("payment_email")}
        identity = self._card_identity(card, exp_month, exp_year)
        if identity:
            meta["card_identity"] = identity
        charged_at = self._utc_time(verified.get("created_at"), "created_at")
        if charged_at is not None:
            meta["token_expires_at"] = (charged_at + TOKEN_LIFETIME).isoformat()
        try:
            saved, _ = await method_store.save_method(
                self._crud, self.instance_name, row["user_id"], token,
                gateway_customer_id=str(customer.get("id") or ""), method_type=CARD_METHOD_TYPE,
                brand=(card.get("type") or "").strip(), last4=card.get("last_4digits") or "",
                exp_month=exp_month, exp_year=exp_year,
                consent=(row.get("payment_meta") or {}).get("consent") or {}, meta=meta,
            )
        except method_store.MethodOwnedByAnotherUser as e:
            self.logger.warning(
                f"[FLUTTERWAVE] Card token of {row['transaction_id']}: {e.message}; not saved for user {row['user_id']}"
            )
            return
        if identity:
            await self._keep_longest_token(saved, identity)

    async def _keep_longest_token(self, saved: dict[str, Any], identity: str) -> None:
        """Of the user's active methods of this instance for the same card, keep the
        token that expires last (the saved one when no other is known to outlive it: an
        older checkout's webhook can be handled after a newer one's) and revoke the
        others. The kept one becomes the default if a revoked one was; the default moves
        first, so revoking never promotes another card in between."""
        same_card = [
            method for method in await method_store.list_methods(self._crud, saved["user_id"])
            if method.get("payment_service") == self.instance_name and method.get("id") != saved.get("id")
            and (method.get("meta") or {}).get("card_identity") == identity
        ]
        kept = saved
        saved_expiry = self._token_expiry(saved)
        for method in same_card:
            expiry = self._token_expiry(method)
            kept_expiry = self._token_expiry(kept)
            if saved_expiry is not None and expiry is not None and kept_expiry is not None and expiry > kept_expiry:
                kept = method
        revoked = [method for method in [saved, *same_card] if method.get("id") != kept.get("id")]
        if any(method.get("is_default") for method in revoked):
            await method_store.set_default(self._crud, kept)
        for method in revoked:
            await method_store.revoke_method(self._crud, self.instance_name, method["gateway_method_id"])

    def _token_expiry(self, method: dict[str, Any]) -> Optional[datetime]:
        return self._utc_time((method.get("meta") or {}).get("token_expires_at"), "token_expires_at")

    def _utc_time(self, value: Any, label: str) -> Optional[datetime]:
        """An RFC 3339 time as an aware datetime; one without a zone is read as UTC."""
        parsed = self._parse_rfc3339(value, label)
        if parsed is None or parsed.tzinfo:
            return parsed
        return parsed.replace(tzinfo=timezone.utc)

    @staticmethod
    def _card_expiry(value: Any) -> tuple[Optional[int], Optional[int]]:
        """A verify card expiry "MM/YY" as (month, four-digit year), or (None, None)."""
        parts = str(value or "").split(EXPIRY_SEPARATOR)
        if len(parts) != 2 or not all(part.strip().isdigit() for part in parts):
            return None, None
        month, year = int(parts[0]), int(parts[1])
        if not 1 <= month <= 12:
            return None, None
        return month, CENTURY + year if year < 100 else year

    @staticmethod
    def _card_identity(card: dict[str, Any], exp_month: Optional[int], exp_year: Optional[int]) -> Optional[str]:
        """first 6 digits, last 4 and expiry ("553188-2950-09/32"): Flutterwave gives no
        card fingerprint, so this names the card across its tokens. None when a part is
        missing."""
        first6, last4 = card.get("first_6digits"), card.get("last_4digits")
        if not first6 or not last4 or exp_month is None or exp_year is None:
            return None
        return f"{first6}-{last4}-{exp_month:02d}/{exp_year % 100:02d}"

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Check verif-hash, skip a repeat delivery, then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = self._verify_webhook(payload, params)
        event_type = self._event_type(event)
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        # Events carry no id; a byte-identical retry has the same hash. An event whose
        # body can genuinely repeat is not deduplicated (its handler is idempotent).
        event_id = "" if event_type in BODY_REPEATING_EVENTS else hashlib.sha256(payload).hexdigest()

        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[FLUTTERWAVE] Duplicate webhook delivery skipped: {event_type}")
            return create_success_response(data={
                "message": "Duplicate event, already processed",
                "event_type": event_type,
                "already_processed": True,
            })

        result = await self._dispatch_event(event_type, event)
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
        """Check verif-hash against the configured secret hash.

        It is a static secret, not a signature over the body: a captured delivery can be
        replayed or its body changed, so the body is only a hint and every state change
        is re-verified with the API.
        """
        received = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        supplied = received.get(self.WEBHOOK_SIGNATURE_HEADER) or params.get("signature") or ""
        if not supplied:
            self.logger.warning("[FLUTTERWAVE] Missing verif-hash header")
            raise KirakException("Missing verif-hash header", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(self._secret_hash.encode("utf-8"), supplied.encode("utf-8")):
            self.logger.warning("[FLUTTERWAVE] Webhook verif-hash mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    @staticmethod
    def _event_type(event: dict[str, Any]) -> str:
        """The event name; a bare refund object (no "event", with TransactionId and
        AmountRefunded) is REFUND_EVENT."""
        if "event" in event:
            return str(event.get("event") or "")
        if "TransactionId" in event and "AmountRefunded" in event:
            return REFUND_EVENT
        if LEGACY_EVENT_TYPE_KEY in event and "txRef" in event:
            # An account whose webhook is still on the legacy format (no event/data):
            # handled as charge.completed, re-read by id like a v3 event.
            return CHARGE_COMPLETED
        return ""

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            CHARGE_COMPLETED: self._on_charge_completed, REFUND_EVENT: self._on_refund,
            SUBSCRIPTION_CANCELLED: self._on_subscription_cancelled, CHARGEBACK_INITIATED: self._on_chargeback,
            **{event: self._on_chargeback for event in CHARGEBACK_UPDATES},
        }
        handler = handlers.get(event_type)
        if not handler and not event_type:
            # A body of no known shape: say so loudly, it may be a format setting.
            self.logger.warning(
                f"[FLUTTERWAVE] Webhook body of unknown shape (keys: {sorted(event)}); check the dashboard's "
                "webhook format setting"
            )
            return {"success": True, "message": "Unrecognized webhook body"}
        if not handler:
            self.logger.info(f"[FLUTTERWAVE] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        if LEGACY_EVENT_TYPE_KEY in event and "event" not in event:
            data = {"id": event.get("id"), "tx_ref": event.get("txRef"), "status": event.get("status")}
        else:
            data = event if event_type == REFUND_EVENT else event.get("data")
        try:
            return await handler(data if isinstance(data, dict) else {})
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Flutterwave redelivers
            # (when webhook retries are enabled on the dashboard).
            self.logger.error(f"[FLUTTERWAVE] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_charge_completed(self, charge: dict[str, Any]) -> dict[str, Any]:
        """One attempt of a checkout or off-session charge. The row completes once, after
        the verify endpoint confirms a successful transaction for its tx_ref, currency,
        amount and meta. A failed attempt is only noted, since the buyer can retry on the
        same page, except that it fails a PROCESSING off-session charge (see
        _note_failed_attempt) and is redelivered while the off-session call is in flight."""
        tx_ref = charge.get("tx_ref")
        row = await self._own_transaction(tx_ref)
        if row is None:
            self._note_renewal_charge(charge)
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            self._note_late_success(row, charge)
            # In practice another attempt's event (a repeat is deduplicated earlier): a
            # subscription not listed yet at completion gets another bind attempt.
            subscription_id = row.get("subscription_id") or await self._bind_late(row)
            if subscription_id:
                result["subscription_id"] = subscription_id
            return {**result, "message": "Transaction already settled", "already_processed": True}
        verified = await self._verify_charge(charge.get("id"), tx_ref)
        if verified is None:
            raise RuntimeError(f"Flutterwave has no transaction {charge.get('id')} for {tx_ref}")
        status = verified.get("status")
        if verified.get("tx_ref") != tx_ref:
            self.logger.warning(f"[FLUTTERWAVE] charge.completed for {tx_ref} verified as {verified.get('tx_ref')}")
            return {**result, "message": "Charge not confirmed by Flutterwave", "event_type": UNCONFIRMED_EVENT}
        if status == CHARGE_FAILED:
            if row.get("transaction_type") == OFF_SESSION_TYPE and row.get("payment_status") == "pending":
                # The tokenized call has not answered yet: fail so a redelivery sees its outcome.
                raise RuntimeError(f"Off-session charge {tx_ref} failed before its call answered")
            return await self._note_failed_attempt(row, verified, result)
        if status != CHARGE_SUCCESSFUL:
            # In progress or unknown: write nothing and fail, so a redelivery re-verifies.
            raise RuntimeError(f"Transaction {verified.get('id')} for {tx_ref} is {status} at Flutterwave")
        if not self._confirms(verified, row, tx_ref):
            if self._same_charge(verified, row, tx_ref) and row.get("transaction_type") != SUBSCRIPTION_TYPE:
                # The row's own payment, for less or in another currency: the shared
                # mismatch handling (AMOUNT_MISMATCH, payment_amount_mismatch).
                currency = (verified.get("currency") or "").upper() or None
                mismatch = await self._amount_mismatch(
                    row, self._paid_amount(verified, currency) if currency else None, currency,
                    {"ipn_dump": self._charge_dump(verified, tx_ref)},
                )
                if mismatch:
                    return mismatch
            self.logger.warning(
                f"[FLUTTERWAVE] charge.completed for {tx_ref} not confirmed by verify "
                f"(amount {verified.get('amount')} {verified.get('currency')})"
            )
            return {**result, "message": "Charge not confirmed by Flutterwave", "event_type": UNCONFIRMED_EVENT}
        currency = verified["currency"].upper()
        amount = self._paid_amount(verified, currency)
        data: dict[str, Any] = {
            "payment_status": "completed", "currency": currency, "ipn_dump": self._charge_dump(verified, tx_ref),
        }
        if row.get("transaction_type") == SUBSCRIPTION_TYPE:
            # Before the claim, so a lookup with an unknown outcome fails the webhook and
            # the redelivery repeats it.
            subscription = await self._charge_subscription(row, verified.get("id"))
            if subscription is not None:
                await self._save_subscription(row, subscription)
                data["subscription_id"] = str(subscription["id"])
        # Before the claim, so a failed save fails the webhook and the redelivery retries
        # it; never for a settled row (returned above), so a late delivery cannot bring
        # back a card removed since.
        if (row.get("payment_meta") or {}).get(SAVE_METADATA_KEY):
            await self._save_card(row, verified)
        first = await self.claim_completion(row["id"], data)
        result.update({"message": "Payment completed", "payment_status": "completed", "amount": amount, "currency": currency})
        if first and data.get("subscription_id"):
            result["subscription_id"] = data["subscription_id"]
        if not first:
            # Another delivery settled the row meanwhile, possibly with another attempt.
            settled = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]
            self._note_late_success(settled, verified)
            if data.get("subscription_id") and await self._bind_after_lost_claim(settled, verified, data["subscription_id"]):
                result["subscription_id"] = data["subscription_id"]
            result["already_processed"] = True
        return result

    async def _bind_after_lost_claim(self, settled: dict[str, Any], verified: dict[str, Any], subscription_id: str) -> bool:
        """Bind the subscription found for this attempt to a row another delivery
        settled first, only when that row was completed by this same attempt and holds no
        subscription yet (rule 3.2.5: no binding is overwritten). Whether it was bound."""
        completed_by = (settled.get("ipn_dump") or {}).get("flutterwave_transaction_id")
        if str(completed_by) != str(verified.get("id")):
            self.logger.warning(
                f"[FLUTTERWAVE] Subscription {subscription_id} of attempt {verified.get('id')} not bound: "
                f"{settled.get('transaction_id')} was completed by {completed_by}"
            )
            return False
        return await self._bind_row(settled["id"], subscription_id)

    def _note_renewal_charge(self, charge: dict[str, Any]) -> None:
        """Log a foreign successful charge on a payment plan, most likely a renewal (its
        tx_ref is Flutterwave's). Nothing Flutterwave documents links a renewal to its
        subscription, so it is not recorded. Info, not warning: every healthy renewal
        looks like this, of this instance or another database on the account."""
        plan = charge.get("payment_plan") or charge.get("plan")
        if not plan or charge.get("status") != CHARGE_SUCCESSFUL:
            return
        self.logger.info(
            f"[FLUTTERWAVE] Charge {charge.get('id')} ({charge.get('tx_ref')}) on payment plan {plan} is not "
            "recorded: Flutterwave does not link a renewal to its subscription"
        )

    async def _note_failed_attempt(
        self, row: dict[str, Any], verified: dict[str, Any], result: dict[str, Any],
    ) -> dict[str, Any]:
        """A verified failed attempt: the row keeps its status (Flutterwave keeps the page,
        or the 3DS challenge of an off-session charge, open for another attempt), the
        attempt is noted in ipn_dump, no event. Only a PROCESSING off-session row, which
        no customer is there to retry, is failed (payment_failed)."""
        if await self._fail_off_session(row, verified):
            return {
                **result, "message": "Off-session charge failed", "event_type": OFF_SESSION_FAILED_EVENT,
                "payment_status": "failed", "decline_code": self._decline_code(verified),
            }
        attempt = {
            "flutterwave_transaction_id": verified.get("id"), "status": verified.get("status"),
            "processor_response": verified.get("processor_response"),
        }
        self.logger.info(f"[FLUTTERWAVE] Attempt {attempt['flutterwave_transaction_id']} of {row['transaction_id']} failed")
        await self.update_unless_settled(row["id"], {
            "ipn_dump": {**(row.get("ipn_dump") or {}), "last_failed_attempt": attempt},
        })
        return {**result, "message": "Payment attempt failed", "event_type": FAILED_ATTEMPT_EVENT}

    def _note_late_success(self, row: dict[str, Any], charge: dict[str, Any]) -> None:
        """Warn when a successful attempt other than the one that completed the row
        arrives: the buyer may have paid twice for one checkout."""
        known = (row.get("ipn_dump") or {}).get("flutterwave_transaction_id")
        if charge.get("status") != CHARGE_SUCCESSFUL or known is None or str(charge.get("id")) == str(known):
            return
        self.logger.warning(
            f"[FLUTTERWAVE] Transaction {charge.get('id')} for {row.get('transaction_id')} succeeded after "
            f"{known} completed it; check for a double payment"
        )

    async def _on_refund(self, refund: dict[str, Any]) -> dict[str, Any]:
        """A refund webhook (a bare refund object). Its transaction is re-read to find
        the row by tx_ref, and the refund itself is re-read for its status and amount;
        nothing in the body is trusted. Recorded on acceptance, like refund_payment."""
        refund_id, gateway_id = refund.get("id"), refund.get("TransactionId")
        if not self._is_id(refund_id) or not self._is_id(gateway_id):
            return dict(FOREIGN_RESULT)
        verified = await self._flutterwave_http("GET", f"{TRANSACTIONS_PATH}/{gateway_id}/verify", allow_no_data=True)
        row = await self._own_transaction((verified or {}).get("tx_ref"))
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "refund_id": str(refund_id), "transaction_id": row["id"], "user_id": row.get("user_id"),
        }
        unconfirmed = {**result, "message": "Refund not confirmed by Flutterwave", "event_type": REFUND_UNCONFIRMED_EVENT}
        current = await self._flutterwave_http("GET", f"{REFUNDS_PATH}/{refund_id}", allow_bare=True)
        if not isinstance(current, dict):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned a refund that is not an object")
        if str(current.get("transaction_id")) != str(gateway_id) or current.get("amount_refunded") is None:
            self.logger.warning(f"[FLUTTERWAVE] Refund {refund_id} not confirmed for transaction {gateway_id}")
            return unconfirmed
        if row.get("payment_status") not in SETTLED_STATUSES:
            # Recording it now would settle the row before its charge.completed. Fail so
            # Flutterwave redelivers after completion.
            raise RuntimeError(f"Refund {refund_id} of {row['transaction_id']} arrived before completion")
        completed_by = (row.get("ipn_dump") or {}).get("flutterwave_transaction_id")
        if str(gateway_id) != str(completed_by):
            # Another attempt of the same tx_ref (a double payment) was refunded; the row
            # records only the attempt that completed it.
            self.logger.warning(
                f"[FLUTTERWAVE] Refund {refund_id} is of transaction {gateway_id}, not {completed_by} that completed "
                f"{row['transaction_id']}; not recorded"
            )
            return unconfirmed
        status = current.get("status") or ""
        if self._refund_failed(current) or not self._refund_accepted(status):
            await self._note_refund_issue(row, current)
            return {**result, "message": f"Refund {status}", "event_type": REFUND_ISSUE_EVENT}
        currency = ((verified or {}).get("currency") or row.get("currency") or "").upper()
        recorded, payment_status = await self._apply_refund(row, current, currency)
        if not recorded:
            return {**result, "message": "Refund already recorded", "already_processed": True}
        return {
            **result, "message": "Refund recorded", "event_type": REFUND_COMPLETED_EVENT,
            "payment_status": payment_status, "amount": self._refund_amount(current, currency), "currency": currency,
        }

    async def _note_refund_issue(self, row: dict[str, Any], refund: dict[str, Any]) -> None:
        """A refund that failed (status or payout) or is in a status Kirak does not know:
        no status change and no neutral event, only logged and noted on the row. A refund
        already recorded stays recorded (and the row refunded)."""
        issue = {
            "refund_id": str(refund.get("id")), "status": refund.get("status"),
            "disburse_status": self._meta(refund).get("disburse_status"), "amount": refund.get("amount_refunded"),
        }
        self.logger.warning(
            f"[FLUTTERWAVE] Refund {issue['refund_id']} of {row['transaction_id']} is {issue['status']} "
            f"(payout {issue['disburse_status']})"
        )
        if await self._refund_recorded(row, issue["refund_id"]):
            self.logger.warning(
                f"[FLUTTERWAVE] Refund {issue['refund_id']} was already recorded; {row['transaction_id']} stays "
                f"{row.get('payment_status')}"
            )
        await self._kirak_update("transactions", where={"id": row["id"]}, data={
            "ipn_dump": {**(row.get("ipn_dump") or {}), "refund_issue": issue},
        })

    @staticmethod
    def _refund_failed(refund: dict[str, Any]) -> bool:
        """Whether the refund, or its payout (meta.disburse_status), failed."""
        return (
            refund.get("status") == REFUND_FAILED
            or FlutterwaveProvider._meta(refund).get("disburse_status") == REFUND_FAILED
        )

    async def _on_subscription_cancelled(self, cancelled: dict[str, Any]) -> dict[str, Any]:
        """A cancelled subscription, named only by its customer's email and plan (no
        subscription id). The body is not trusted: Flutterwave's list of that customer's
        cancelled subscriptions on the plan decides, and only this instance's rows whose
        subscription_id it lists are marked CANCELLED. Reported only when a row was
        written; an ended subscription is never changed again. An empty list fails the
        webhook, so a list that lags behind the event is read again on redelivery."""
        email = (cancelled.get("customer") or {}).get("email") or ""
        plan = (cancelled.get("plan") or {}).get("id")
        if not email or not self._is_id(plan):
            return dict(FOREIGN_RESULT)
        rows = await self._kirak_fetch("subscriptions", {
            "payment_service": self.instance_name,
            "plan_id": str(plan),
            "payment_email__ilike": email.lower(),
        }, FETCH_LIMIT, order_by="-created_at")
        rows = [row for row in rows if (row.get("payment_email") or "").lower() == email.lower()]
        if not rows:
            return dict(FOREIGN_RESULT)
        live = {str(row["subscription_id"]): row for row in rows if row.get("status") not in FINAL_SUBSCRIPTION_STATUSES}
        unchanged = {"success": True, "message": "Subscription unchanged", "already_processed": True}
        if not live:
            return unchanged
        listed = await self._cancelled_subscription_ids(email, plan, set(live))
        if not listed:
            # Flutterwave announced a cancellation it does not list yet: fail, so the
            # redelivery checks the list again.
            raise RuntimeError(f"No cancelled subscription listed yet for plan {plan} and the event's customer")
        written = []
        for subscription_id, row in live.items():
            if subscription_id not in listed:
                continue
            updated = await self._kirak_update("subscriptions", where={
                "subscription_id": subscription_id, "payment_service": self.instance_name,
                "status__not_in": list(FINAL_SUBSCRIPTION_STATUSES),
            }, data={"status": CANCELLED_STATUS})
            if ((updated or {}).get("data") or {}).get("updated_count", 0):
                written.append(row)
        if not written:
            self.logger.info(f"[FLUTTERWAVE] subscription.cancelled on plan {plan}: no subscription of this instance changed")
            return unchanged
        return {
            "success": True, "message": "Subscription cancelled", "subscription_id": str(written[0]["subscription_id"]),
            "subscription_ids": [str(row["subscription_id"]) for row in written],
            "subscription_status": CANCELLED_STATUS, "user_id": written[0].get("user_id"),
        }

    async def _cancelled_subscription_ids(self, email: str, plan: Any, wanted: set) -> set:
        """The ids Flutterwave lists as cancelled for a customer's email and plan, read
        page by page until every wanted id is found or the list ends."""
        found: set = set()
        page = 1
        while True:
            items, pages = await self._subscriptions_page(
                {"email": email, "plan": int(plan), "status": GATEWAY_CANCELLED}, page,
            )
            found |= {
                str(item["id"]) for item in items
                if self._is_id(item.get("id")) and str(item.get("status") or "").lower() == GATEWAY_CANCELLED
            }
            if wanted <= found or page >= pages:
                return found
            if page >= MAX_LIST_PAGES:
                self.logger.warning(f"[FLUTTERWAVE] Cancelled subscriptions of plan {plan}: stopped after {page} pages")
                return found
            page += 1

    async def _on_chargeback(self, chargeback: dict[str, Any]) -> dict[str, Any]:
        """A chargeback.* event (opt-in at Flutterwave). Its body has only the charge's
        flw_ref, so the chargeback is re-read by it for the tx_ref and transaction id,
        which must be the row's completed charge. Reported as a notification; the row is
        not changed (a non-settled DISPUTED status would let a late completion event
        rewrite it). Chargebacks are answered in the Flutterwave dashboard."""
        flw_ref, event_id = chargeback.get("flw_ref"), chargeback.get("id")
        if not flw_ref:
            return dict(FOREIGN_RESULT)
        matches = [
            c for c in await self._chargebacks({"flw_ref": flw_ref})
            if c.get("flw_ref") == flw_ref and (event_id is None or str(c.get("id")) == str(event_id))
        ]
        if not matches:
            # The list lags behind the event (as the subscriptions list does for
            # subscription.cancelled): fail, so the redelivery reads it again.
            raise RuntimeError(f"Chargeback {event_id} ({flw_ref}) is not listed yet")
        if len(matches) > 1:
            self.logger.info(f"[FLUTTERWAVE] Chargeback {event_id} ({flw_ref}): {len(matches)} listed; not matched")
            return dict(FOREIGN_RESULT)
        current = matches[0]
        row = await self._own_transaction(current.get("tx_ref"))
        if row is None:
            return dict(FOREIGN_RESULT)
        dump = row.get("ipn_dump") or {}
        if str(current.get("transaction_id")) != str(dump.get("flutterwave_transaction_id")):
            self.logger.warning(
                f"[FLUTTERWAVE] Chargeback {current.get('id')} is of transaction {current.get('transaction_id')}, not "
                f"{dump.get('flutterwave_transaction_id')} that completed {row['transaction_id']}; not reported"
            )
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "message": "Dispute reported", "dispute_id": current.get("id"),
            "dispute_status": current.get("status"), "stage": current.get("stage"),
            "transaction_id": row["id"], "user_id": row.get("user_id"), "gateway_amount": current.get("amount"),
        }
        # A chargeback has no currency of its own; it is in the charge's.
        currency = (row.get("currency") or "").upper()
        amount = self._paid_amount(current, currency) if currency else None
        if amount is not None:
            result.update({"amount": amount, "currency": currency})
        return result

    async def _chargebacks(self, params: dict[str, Any]) -> list:
        """GET /v3/chargebacks filtered by params: the chargeback objects listed."""
        listed = await self._flutterwave_http("GET", CHARGEBACKS_PATH, params=params)
        if not isinstance(listed, list):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned chargebacks that are not a list")
        return [item for item in listed if isinstance(item, dict)]

    # ------------------------------------------------------------------
    # Subscription helpers
    # ------------------------------------------------------------------

    async def _plan_price(self, plan: Any, currency: str, requested: int) -> int:
        """The first charge's amount (minor units) on a payment plan, read before
        anything is saved. Flutterwave requires the charge in the plan's currency, and
        charges a first-charge amount that differs from the plan's once, then the plan's,
        so a plan with an amount sets it (as the plan sets the price on other gateways);
        a plan without one takes requested for every charge."""
        found = await self._flutterwave_http("GET", f"{PAYMENT_PLANS_PATH}/{plan}")
        if not isinstance(found, dict) or not found.get("currency"):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, f"FLUTTERWAVE returned payment plan {plan} without currency")
        if str(found["currency"]).upper() != currency:
            raise KirakException(
                f"Payment plan {plan} is in {found['currency']}, not {currency}",
                code="PLAN_CURRENCY_MISMATCH", status_code=400,
            )
        # No status is documented for this reply, so a missing one is not rejected.
        if found.get("status") and str(found["status"]).lower() != GATEWAY_ACTIVE:
            raise KirakException(
                f"Payment plan {plan} is {found['status']}, not active", code="PLAN_NOT_ACTIVE", status_code=400,
            )
        if found.get("amount") in (None, ""):
            return requested
        try:
            amount = Decimal(str(found["amount"]))
        except InvalidOperation:
            amount = None
        if amount is None or not amount.is_finite():
            raise GatewayUnavailable(
                FLUTTERWAVE_CODE, f"FLUTTERWAVE returned payment plan {plan} with an unreadable amount",
            )
        if amount == 0:
            return requested
        return self._from_gateway_amount(str(found["amount"]), currency)

    async def _charge_subscription(self, row: dict[str, Any], gateway_id: Any) -> Optional[dict[str, Any]]:
        """The subscription Flutterwave made for a first charge (GET /v3/subscriptions?
        transaction_id=), or None when there is none yet or it is not unambiguous.

        The transaction_id filter is documented, so it is the evidence; the item must also
        be active, on the row's plan and email, held by no other row of this instance and
        not saved for another user, so an ignored filter never binds another
        subscription. A reply of more than one page is not filtered at all and binds
        nothing. Raises on an unknown outcome."""
        if not self._is_id(gateway_id):
            return None
        items, pages = await self._subscriptions_page({"transaction_id": gateway_id}, 1)
        if pages > 1:
            self.logger.warning(f"[FLUTTERWAVE] Subscriptions of transaction {gateway_id}: {pages} pages; not bound")
            return None
        email = (row.get("payment_email") or "").lower()
        candidates = []
        for item in items:
            if not self._is_id(item.get("id")) or str(item.get("plan")) != self._row_plan(row):
                continue
            if ((item.get("customer") or {}).get("customer_email") or "").lower() != email:
                continue
            if str(item.get("status") or "").lower() != GATEWAY_ACTIVE:
                continue
            holder = await self._subscription_transaction(str(item["id"]))
            if holder is not None and holder["id"] != row["id"]:
                continue
            saved = await self._subscription_row(str(item["id"]))
            if saved is not None and str(saved.get("user_id")) != str(row.get("user_id")):
                continue
            candidates.append(item)
        if len(candidates) > 1:
            self.logger.warning(
                f"[FLUTTERWAVE] Subscription of transaction {gateway_id} is ambiguous: {len(candidates)} listed; not bound"
            )
        return candidates[0] if len(candidates) == 1 else None

    async def _bind_late(self, row: dict[str, Any]) -> Optional[str]:
        """Bind a subscription's completed, unbound first charge (verify_payment, or a
        charge.completed of another attempt arriving after completion; a repeat of the
        same event is deduplicated before its handler): the same lookup as at
        completion, by the transaction that completed it. The row's subscription id
        afterwards, or None.

        Best effort: an unknown lookup outcome is logged and binds nothing (the next
        call retries), so the caller still answers."""
        if row.get("transaction_type") != SUBSCRIPTION_TYPE or row.get("payment_status") not in SETTLED_STATUSES:
            return None
        if row.get("subscription_id"):
            return row["subscription_id"]
        gateway_id = (row.get("ipn_dump") or {}).get("flutterwave_transaction_id")
        try:
            subscription = await self._charge_subscription(row, gateway_id)
        except GatewayUnavailable as e:
            self.logger.warning(f"[FLUTTERWAVE] Subscription of {row.get('transaction_id')} not bound yet: {e}")
            return None
        if subscription is None:
            return None
        await self._save_subscription(row, subscription)
        subscription_id = str(subscription["id"])
        if await self._bind_row(row["id"], subscription_id):
            return subscription_id
        # Another request bound the row meanwhile: report what it holds.
        current = await self._kirak_fetch("transactions", {"id": row["id"]}, 1)
        return current[0].get("subscription_id") if current else None

    async def _bind_row(self, tid: str, subscription_id: str) -> bool:
        """Set the row's subscription_id unless it already has one. Whether it was set."""
        updated = await self._kirak_update(
            "transactions", where={"id": tid, "subscription_id__is_null": True}, data={"subscription_id": subscription_id},
        )
        return bool(((updated or {}).get("data") or {}).get("updated_count", 0))

    async def _subscriptions_page(self, params: dict[str, Any], page: int) -> tuple[list, int]:
        """One page of GET /v3/subscriptions: its subscription objects and the number of
        pages (meta.page_info.total_pages, 1 when absent)."""
        body = await self._flutterwave_http("GET", SUBSCRIPTIONS_PATH, params={**params, "page": page}, envelope=True)
        items = body.get("data") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned subscriptions that are not a list")
        meta = body.get("meta") or {}
        page_info = (meta.get("page_info") or {}) if isinstance(meta, dict) else None
        if not isinstance(page_info, dict):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned subscriptions with unreadable paging")
        pages = page_info.get("total_pages")
        return [item for item in items if isinstance(item, dict)], int(pages) if self._is_id(pages) else 1

    async def _save_subscription(self, row: dict[str, Any], subscription: dict[str, Any]) -> None:
        """Create the subscriptions row for a bound subscription, unless a redelivery
        already did. Two requests doing this at once rely on the unique
        subscriptions.subscription_id: the second create fails, and the row the first
        one saved is then used (any other failure raises)."""
        subscription_id = str(subscription["id"])
        if await self._subscription_row(subscription_id) is not None:
            return
        try:
            await self._kirak_create("subscriptions", {
                "user_id":         row["user_id"],
                "payment_service": self.instance_name,
                "subscription_id": subscription_id,
                "payment_email":   row.get("payment_email", ""),
                "plan_id":         self._row_plan(row) or "",
                "amount":          row.get("amount") or 0,
                "net_amount":      row.get("amount") or 0,
                "currency":        row.get("currency"),
                "status":          str(subscription.get("status") or "").upper(),
            })
        except Exception as e:
            if await self._subscription_row(subscription_id) is None:
                raise
            self.logger.info(f"[FLUTTERWAVE] Subscription {subscription_id} was saved by another request: {e}")

    async def _subscription_row(self, subscription_id: str) -> Optional[dict[str, Any]]:
        """This instance's subscriptions row, or None."""
        rows = await self._kirak_fetch("subscriptions", {
            "subscription_id": subscription_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _subscription_transaction(self, subscription_id: str) -> Optional[dict[str, Any]]:
        """The first-charge row of this instance bound to a subscription, or None."""
        rows = await self._kirak_fetch("transactions", {
            "subscription_id": subscription_id,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    @staticmethod
    def _row_plan(row: dict[str, Any]) -> Optional[str]:
        """The payment plan id initiate_payment kept on a subscription row."""
        meta = row.get("payment_meta")
        return meta.get("subscription_plan_id") if isinstance(meta, dict) else None

    # ------------------------------------------------------------------
    # Refund helpers
    # ------------------------------------------------------------------

    async def _apply_refund(self, row: dict[str, Any], refund: dict[str, Any], currency: str) -> tuple[bool, str]:
        """Record a Flutterwave refund ({id, amount_refunded, status}) on the row, keyed
        by its refund id. The status is a running total over the refunds recorded so far
        (Flutterwave sends no cumulative total), and REFUNDED never moves back. Returns
        (recorded, the row's payment status)."""
        return await self._record_refund_total(row, str(refund["id"]), self._refund_amount(refund, currency), {
            "refund_status": refund.get("status"), "refund_gateway_amount": refund.get("amount_refunded"),
        })

    def _refund_amount(self, refund: dict[str, Any], currency: str) -> int:
        """amount_refunded (major units, a JSON number) in minor units, via str: never
        float. One finer than the currency's minor unit (Flutterwave can refund its fee
        too, e.g. 101.4 UGX) is rounded half up rather than failing on every
        redelivery; the raw value is kept in ipn_dump."""
        value = str(refund["amount_refunded"])
        try:
            return self._from_gateway_amount_lenient(value, currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[FLUTTERWAVE] Refund {value} {currency} is off the minor-unit grid; rounded")
        exact = Decimal(value).scaleb(exponent(currency))
        return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))

    @staticmethod
    def _refund_accepted(status: str) -> bool:
        return status in REFUND_STARTED_STATUSES or status.startswith(REFUND_DONE_PREFIX)

    # ------------------------------------------------------------------
    # Transaction helpers
    # ------------------------------------------------------------------

    async def _own_transaction(self, reference: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a tx_ref, or None.

        The tx_ref is stored before Flutterwave is called, so no row needs the meta tag
        as a fallback, and a bare Kirak row id is never used to bind one.
        """
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": reference,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _verify_charge(self, gateway_id: Any, tx_ref: str) -> Optional[dict[str, Any]]:
        """Re-read a transaction: by its Flutterwave id when there is one (one tx_ref can
        have several attempts, and which one verify_by_reference returns is not
        documented), else by tx_ref. None when Flutterwave has no such transaction."""
        if self._is_id(gateway_id):
            return await self._flutterwave_http("GET", f"{TRANSACTIONS_PATH}/{gateway_id}/verify", allow_no_data=True)
        return await self._flutterwave_http("GET", VERIFY_BY_REFERENCE_PATH, params={"tx_ref": tx_ref}, allow_no_data=True)

    def _confirms(self, verified: dict[str, Any], row: dict[str, Any], tx_ref: str) -> bool:
        """Whether a verified transaction is the row's payment: same tx_ref, the row's
        currency, and an amount (not charged_amount, which includes fees the customer
        bears) at least amount x quantity, as Flutterwave's docs say to check. Kirak ids
        in meta, where present, must name this row and instance."""
        if not self._same_charge(verified, row, tx_ref):
            return False
        currency = (row.get("currency") or "").upper()
        if (verified.get("currency") or "").upper() != currency:
            return False
        paid = self._paid_amount(verified, currency)
        return paid is not None and paid >= self._charged_total(row)

    def _same_charge(self, verified: dict[str, Any], row: dict[str, Any], tx_ref: str) -> bool:
        """Whether a verified transaction is the row's own: same tx_ref, and Kirak ids in
        meta, where present, naming this row and instance."""
        if verified.get("tx_ref") != tx_ref:
            return False
        meta = self._meta(verified)
        tagged_tid = meta.get("kirak_transaction_id")
        if tagged_tid is not None and str(tagged_tid) != str(row.get("id")):
            return False
        tagged_instance = meta.get("kirak_instance")
        return tagged_instance is None or tagged_instance == self.instance_name

    def _paid_amount(self, verified: dict[str, Any], currency: str) -> Optional[int]:
        """The verified amount (a JSON number in major units) in minor units, or None
        when missing or finer than the currency's minor unit."""
        if verified.get("amount") is None:
            return None
        try:
            return self._from_gateway_amount_lenient(str(verified["amount"]), currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[FLUTTERWAVE] Amount {verified['amount']} {currency} is off the minor-unit grid")
        return None

    @staticmethod
    def _meta(verified: dict[str, Any]) -> dict[str, Any]:
        """A transaction's meta as a dict: an object, null, or (defensively) a JSON string."""
        meta = verified.get("meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                return {}
        return meta if isinstance(meta, dict) else {}

    @staticmethod
    def _charge_dump(verified: dict[str, Any], tx_ref: str) -> dict[str, Any]:
        """The verified transaction fields kept in ipn_dump (flutterwave_transaction_id is
        what refund_payment refunds)."""
        return {
            "tx_ref": tx_ref, "flutterwave_transaction_id": verified.get("id"), "flw_ref": verified.get("flw_ref"),
            "status": verified.get("status"), "gateway_amount": verified.get("amount"),
            "charged_amount": verified.get("charged_amount"), "app_fee": verified.get("app_fee"),
            "payment_type": verified.get("payment_type"), "processor_response": verified.get("processor_response"),
        }

    @staticmethod
    def _is_id(value: Any) -> bool:
        """A Flutterwave numeric id, safe to put in a path."""
        return value is not None and not isinstance(value, bool) and str(value).isdigit()

    @staticmethod
    def _error_message(error: KirakException) -> Optional[str]:
        """The message of a Flutterwave error body ({"status": "error", "message": ...})."""
        body = error.details.get("body")
        if not isinstance(body, dict):
            return None
        return body.get("message")

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _flutterwave_http(
        self, method: str, path: str, *, json: Any = None, params: Optional[dict[str, Any]] = None,
        allow_no_data: bool = False, allow_bare: bool = False, envelope: bool = False,
    ) -> Any:
        """Call a Flutterwave v3 endpoint and return the envelope's "data". Raises like
        http.request_json; a 2xx that is not {"status": "success", "data": ...} is an
        unknown outcome (GatewayUnavailable).

        allow_no_data: Flutterwave's documented not-found answer (NOT_FOUND_MESSAGE_PREFIX,
        as a 2xx or a 400/404) returns None; any other 400/404 is then an unknown outcome
        (GatewayUnavailable), since a verify that cannot say "not found" says nothing.
        allow_bare: a 2xx object without the envelope (GET /v3/refunds/{id} is documented
        that way) is returned as it is.
        envelope: the whole checked envelope instead of its data (a list's paging is in
        meta.page_info).
        """
        try:
            body = await http.request_json(
                self._http, method, self.base_url + path, error_code=FLUTTERWAVE_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json, params=params,
                headers={"Authorization": f"Bearer {self._secret_key}"},
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if not allow_no_data or e.details.get("status") not in NOT_FOUND_STATUSES:
                raise
            if self._is_no_data(e.details.get("body")):
                return None
            raise GatewayUnavailable(
                FLUTTERWAVE_CODE, f"FLUTTERWAVE verify returned {e.details.get('status')}", details=e.details,
            ) from e
        if allow_no_data and self._is_no_data(body):
            return None
        if allow_bare and isinstance(body, dict) and "data" not in body and body.get("id") is not None:
            return body
        if not isinstance(body, dict) or body.get("status") != ENVELOPE_SUCCESS:
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned a response without data")
        if not isinstance(body.get("data"), (dict, list)):
            raise GatewayUnavailable(FLUTTERWAVE_CODE, "FLUTTERWAVE returned a response without data")
        if envelope:
            return body
        return body["data"]

    @staticmethod
    def _is_no_data(body: Any) -> bool:
        return (
            isinstance(body, dict) and body.get("status") == ENVELOPE_ERROR and body.get("data") is None
            and str(body.get("message") or "").startswith(NOT_FOUND_MESSAGE_PREFIX)
        )
