# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Mercado Pago payment provider (Checkout Pro and subscriptions).

Every gateway call goes through one seam, _mercadopago_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK: the official
`mercadopago` package needs Python >= 3.10 since 3.5.0.

One-time payment (webhooks find the row by the external_reference stored on it, within
this instance; it is Kirak's own and is stored before Mercado Pago is called):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex>
                     -- POST /checkout/preferences --> url = init_point
    buyer pays; a rejected attempt keeps the checkout open, so one reference can have
    several payments; Pix/boleto/OXXO stay pending for days
    payment webhook (thin: type + data.id) -- GET /v1/payments/{id} (external_reference,
                     status, currency, amount, metadata)
                     approved --> claim_completion --> COMPLETED
                     rejected --> row stays PENDING (the buyer may retry)
                     refunds[] approved --> _record_refund (running total)

Subscription (a preapproval without a plan, status pending, copied from a Mercado Pago
preapproval plan: a preapproval created with the plan id needs a card token, so it has
no hosted page):

    initiate_payment(type subscription) -- GET /preapproval_plan/{id}
                     -- POST /preapproval (external_reference, auto_recurring)
                     --> subscriptions row PENDING + row.subscription_id --> init_point
    subscription_preapproval -- GET /preapproval/{id} --> subscriptions.status
    subscription_authorized_payment -- GET /authorized_payments/{id} (its preapproval
                     and payment) -- GET /v1/payments/{id}
                     approved: first charge --> COMPLETED, else a subscription_renewal
                     row per payment id; recycling (retrying) --> PAST_DUE

Payments of a subscription are recorded only through subscription_authorized_payment;
their payment webhooks are acknowledged.

Disputes are read-only (GET /v1/chargebacks/{id}); topic_chargebacks_wh re-reads the
chargeback and reports it for a payment that completed a row of the instance.

Saved cards and off-session charges are not supported: charging a saved card needs the
card's security code again, so no customer-absent charge is possible.

Webhooks are signed (x-signature: HMAC-SHA256 of "id:<data.id>;request-id:<x-request-
id>;ts:<ts>;" with the webhook secret) but carry only an id, so every state change comes
from the re-read object. Deliveries are deduplicated on the sha256 of the raw body and
every handler is idempotent on its rows.
"""

import hashlib
import hmac
import json
import uuid
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..utils.constants import (
    SUBSCRIPTION_ACTIVE, SUBSCRIPTION_CANCELED, SUBSCRIPTION_INCOMPLETE, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_PAUSED,
)
from ..providers.base import REFUND_FAILED, REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import SupportsDisputeRead, SupportsPause, SupportsSubscriptionLifecycle
from ..utils.constants import GATEWAY_RETRY

MERCADOPAGO_CODE = "MERCADOPAGO"
BASE_URL = "https://api.mercadopago.com"
# Test and live use one host: the credentials (a test user's) decide. "sandbox" only picks
# the sandbox checkout link when Mercado Pago returns one.
ENVIRONMENTS = ("sandbox", "production")
# Test credentials from "Your integrations" start with this; a test user's are APP_USR- like live ones.
TEST_TOKEN_PREFIX = "TEST-"
PREFERENCES_PATH = "/checkout/preferences"
PAYMENTS_PATH = "/v1/payments"
PAYMENTS_SEARCH_PATH = "/v1/payments/search"
PREAPPROVAL_PATH = "/preapproval"
PREAPPROVAL_PLAN_PATH = "/preapproval_plan"
AUTHORIZED_PAYMENTS_PATH = "/authorized_payments"
CHARGEBACKS_PATH = "/v1/chargebacks"
REFERENCE_PREFIX = "kirak-"
ABSOLUTE_URL_PREFIXES = ("https://", "http://")
SIGNATURE_HEADER = "x-signature"
REQUEST_ID_HEADER = "x-request-id"
IDEMPOTENCY_HEADER = "X-Idempotency-Key"
# Notification types (the webhook body's "type").
PAYMENT_TYPE = "payment"
PREAPPROVAL_TYPE = "subscription_preapproval"
AUTHORIZED_PAYMENT_TYPE = "subscription_authorized_payment"
CHARGEBACK_TYPE = "topic_chargebacks_wh"
# Payment statuses.
APPROVED = "approved"
REJECTED = "rejected"
CANCELLED = "cancelled"
IN_PROGRESS_STATUSES = ("pending", "in_process", "authorized", "in_mediation")
# A refund recorded from the payment's refunds[] or the refund call.
REFUND_APPROVED = "approved"
# An authorized payment (subscription charge) Mercado Pago is retrying.
AUTHORIZED_RECYCLING = "recycling"
AMOUNT_NOT_REPRESENTABLE = "AMOUNT_NOT_REPRESENTABLE"
SUBSCRIPTION_TYPE = "subscription"
RENEWAL_TYPE = "subscription_renewal"
SAVE_METADATA_KEY = "save_payment_method"
# Preapproval status -> subscriptions.status.
SUBSCRIPTION_STATUSES = {
    "pending": SUBSCRIPTION_INCOMPLETE, "authorized": SUBSCRIPTION_ACTIVE, "paused": SUBSCRIPTION_PAUSED,
    "cancelled": SUBSCRIPTION_CANCELED,
}
ACTIVE_STATUS = SUBSCRIPTION_ACTIVE
PAST_DUE_STATUS = SUBSCRIPTION_PAST_DUE
CANCELLED_STATUS = SUBSCRIPTION_CANCELED
FINAL_SUBSCRIPTION_STATUSES = (CANCELLED_STATUS,)
PLAN_ACTIVE = "active"
# Not Mercado Pago events: result event_types that report no neutral event, or map to one.
PAYMENT_COMPLETED_EVENT = "payment.completed"
PAYMENT_REFUNDED_EVENT = "payment.refunded"
UNCONFIRMED_EVENT = "payment.unconfirmed"
FAILED_ATTEMPT_EVENT = "payment.failed_attempt"
SUBSCRIPTION_UPDATED_EVENT = "subscription.updated"
SUBSCRIPTION_CANCELLED_EVENT = "subscription.cancelled"
SUBSCRIPTION_RENEWED_EVENT = "subscription.renewed"
SUBSCRIPTION_PAST_DUE_EVENT = "subscription.past_due"
DISPUTE_CREATED_EVENT = "dispute.created"
DISPUTE_UPDATED_EVENT = "dispute.updated"
CHARGEBACK_CREATED_ACTIONS = ("created", "chargeback.created")
HTTP_CONFLICT = 409
HTTP_NOT_FOUND = 404
# Rows read at most per lookup: the models' max_limit (fetch returns 10 when no limit is given).
FETCH_LIMIT = 1000


class MercadoPagoProvider(PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsDisputeRead):
    """
    Mercado Pago (Checkout Pro + subscriptions) implementation of PaymentProvider.

    Config keys: access_token and webhook_secret (secrets, from env; webhook_secret is
    the "secret signature" of the application's Webhooks settings); environment
    ("sandbox" default, or "production": sandbox returns the sandbox checkout link when
    Mercado Pago gives one); success_url (sent as back_urls and a subscription's
    back_url when absolute; an absolute one is required for subscriptions).

    Subscriptions can be cancelled (immediately), paused and resumed, and moved to
    another plan's amount with the same frequency; there is no billing portal. Disputes
    are read-only. Saved cards and off-session charges are not supported.
    """

    TYPE_NAME = "mercadopago"
    SECRET_FIELDS = _specs.MERCADOPAGO.secret_fields
    WEBHOOK_SIGNATURE_HEADER = SIGNATURE_HEADER
    # Major-unit decimals. COP must be a whole number at Mercado Pago ("Prices in COP
    # currency must be expressed with integer values"); CLP already is in ISO 4217.
    MAJOR_UNITS = True
    CURRENCY_EXPONENTS = {"COP": 0}
    REFUND_STATUS_MAP = {"APPROVED": REFUND_SUCCEEDED, "REJECTED": REFUND_FAILED, "CANCELLED": REFUND_FAILED}
    EVENT_MAP = {
        PAYMENT_TYPE: "payment_completed",
        PAYMENT_COMPLETED_EVENT: "payment_completed",
        PAYMENT_REFUNDED_EVENT: "refund_completed",
        SUBSCRIPTION_UPDATED_EVENT: "subscription_updated",
        SUBSCRIPTION_CANCELLED_EVENT: "subscription_cancelled",
        SUBSCRIPTION_RENEWED_EVENT: "subscription_renewed",
        SUBSCRIPTION_PAST_DUE_EVENT: "subscription_past_due",
        DISPUTE_CREATED_EVENT: "dispute_created",
        DISPUTE_UPDATED_EVENT: "dispute_updated",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("access_token", "webhook_secret")
        environment = config.get("environment", "sandbox")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self.environment: str = environment
        self.base_url: str = BASE_URL
        self._access_token: str = config["access_token"]
        self._webhook_secret: str = config["webhook_secret"]
        self.success_url: str = config.get("success_url", "")
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[MERCADOPAGO] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "sandbox" or self._access_token.startswith(TEST_TOKEN_PREFIX), f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/users/me", timeout=timeout,
                                  headers={"Authorization": f"Bearer {self._access_token}"})
        if not response.is_success:
            return http_failure(response, "Mercado Pago", resource=False)
        return CheckResult.ok("Mercado Pago accepted the access token (read the account)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Checkout Pro preference for amount x quantity (or, for type
        "subscription", a preapproval on subscription_plan_id's terms) and return its
        link as url."""
        if params.get("type") == SUBSCRIPTION_TYPE:
            return await self._initiate_subscription(params)
        currency = params["currency"].upper()
        amount = int(params["amount"])
        quantity = int(params.get("quantity", 1))
        # Converted before the row is saved, so an amount Mercado Pago cannot take saves nothing.
        unit_price = self._json_number(self._to_gateway_amount(amount, currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        reference = await self._store_reference(db_tid)
        body: dict[str, Any] = {
            "items": [{
                "title": params.get("name") or "Payment", "quantity": quantity,
                "unit_price": unit_price, "currency_id": currency,
            }],
            "external_reference": reference,
            "metadata": self._metadata(db_tid),
        }
        if params.get("payment_email"):
            body["payer"] = {"email": params["payment_email"]}
        # The module default is a relative path, which Mercado Pago cannot redirect to.
        if self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            body["back_urls"] = {"success": self.success_url, "pending": self.success_url, "failure": self.success_url}
            body["auto_return"] = APPROVED
        created = await self._create_or_fail(db_tid, PREFERENCES_PATH, body)
        return create_success_response(data={
            "url": self._checkout_link(created), "reference": reference, "transaction_id": db_tid,
        })

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a payment by its reference (payment_id), or by the Mercado Pago payment id
        of the redirect (mercadopago_payment_id), which must carry that reference. Never
        completes the row (only the webhook does) and never fails it: a rejected attempt
        leaves the checkout open. data["status"] is the row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        payments = await self._reference_payments(params.get("mercadopago_payment_id"), reference)
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference}
        approved = [p for p in payments if p.get("status") == APPROVED and self._confirms(p, row, reference)]
        if approved:
            data.update({"mercadopago_payment_id": approved[0].get("id"), "mercadopago_status": APPROVED})
            await self.update_unless_settled(row["id"], {
                "payment_status": "processing", "ipn_dump": self._payment_dump(approved[0]),
            })
        elif payments:
            data.update({"mercadopago_payment_id": payments[0].get("id"), "mercadopago_status": payments[0].get("status")})
            if payments[0].get("status") == APPROVED or payments[0].get("external_reference") != reference:
                data["outcome"] = "not_confirmed"
        else:
            data["outcome"] = "not_found"
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a completed payment (payment_id = its reference, or a renewal's Mercado
        Pago payment id): in full, or amount (minor units of the payment's currency). An
        approved refund is recorded now; one still in process is recorded by the payment
        webhook once approved."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        gateway_id = (row.get("ipn_dump") or {}).get("mercadopago_payment_id")
        if row.get("payment_status") not in SETTLED_STATUSES or not gateway_id:
            raise KirakException(
                f"Transaction {reference} is not completed", code="TRANSACTION_NOT_COMPLETED",
                status_code=HTTP_CONFLICT,
            )
        currency = (row.get("currency") or params.get("currency") or "").upper()
        body: dict[str, Any] = {}
        if params.get("amount"):
            body["amount"] = self._json_number(self._to_gateway_amount(int(params["amount"]), currency))
        refund = await self._mercadopago_http(
            "POST", f"{PAYMENTS_PATH}/{gateway_id}/refunds", json=body,
            headers={IDEMPOTENCY_HEADER: self._refund_idempotency_key(row["transaction_id"], params)},
        )
        status = refund.get("status") or ""
        data: dict[str, Any] = {"refund_id": refund.get("id"), "status": status, "transaction_id": row["id"]}
        if status != REFUND_APPROVED or refund.get("id") is None or refund.get("amount") is None:
            self.logger.info(f"[MERCADOPAGO] Refund of {reference} is {status!r}; recorded when approved")
            return create_success_response(data=data)
        _, payment_status = await self._apply_refund(row, refund, currency)
        data["payment_status"] = payment_status
        return create_success_response(data=data)

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------

    async def _initiate_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """A preapproval on the terms of a Mercado Pago preapproval plan
        (subscription_plan_id): its amount, currency and frequency, with this row's
        reference. The payer authorizes it on its init_point; the first charge
        (subscription_authorized_payment) completes the row."""
        plan_id = self._required_param(params, "subscription_plan_id")
        email = params.get("payment_email")
        if not email:
            raise KirakException(
                "payment_email is required for a Mercado Pago subscription", code="MISSING_PAYMENT_EMAIL",
                status_code=400,
            )
        if not self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            raise KirakException(
                f"Payment provider '{self.instance_name}' needs an absolute success_url for subscriptions",
                code="CONFIGURATION_ERROR", status_code=500,
            )
        currency = params["currency"].upper()
        plan = await self._plan(plan_id, currency)
        recurring = plan["auto_recurring"]
        amount = self._from_gateway_amount(str(recurring["transaction_amount"]), currency)
        params = dict(params, quantity=1, payment_meta={
            **(params.get("payment_meta") or {}), "subscription_plan_id": str(plan_id),
        })
        db_tid = await self._save_pending_transaction(params, amount, currency)
        reference = await self._store_reference(db_tid)
        body = {
            "reason": plan.get("reason") or params.get("name") or "Subscription",
            "external_reference": reference,
            "payer_email": email,
            "auto_recurring": {
                "frequency": recurring["frequency"], "frequency_type": recurring["frequency_type"],
                "transaction_amount": self._json_number(self._to_gateway_amount(amount, currency)),
                "currency_id": currency,
            },
            "back_url": self.success_url,
            "status": "pending",
        }
        created = await self._create_or_fail(db_tid, PREAPPROVAL_PATH, body)
        subscription_id = str(created.get("id") or "")
        if not subscription_id:
            raise GatewayUnavailable(MERCADOPAGO_CODE, "MERCADOPAGO returned a subscription without an id")
        # Bound now: the preapproval is Kirak's, created for this row.
        await self._kirak_create("subscriptions", {
            "user_id": params["user_id"], "payment_service": self.instance_name, "subscription_id": subscription_id,
            "payment_email": email, "plan_id": str(plan_id), "amount": amount, "net_amount": amount,
            "currency": currency, "status": SUBSCRIPTION_STATUSES["pending"],
        })
        await self._kirak_update("transactions", where={"id": db_tid}, data={"subscription_id": subscription_id})
        return create_success_response(data={
            "url": self._checkout_link(created), "reference": reference, "transaction_id": db_tid,
            "subscription_id": subscription_id,
        })

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel now (a preapproval has no cancel at the period end, so at_period_end is
        NOT_SUPPORTED). The subscription_preapproval webhook records it."""
        subscription_id = self._required_param(params, "subscription_id")
        if params.get("at_period_end"):
            raise KirakException(
                "Mercado Pago cannot cancel a subscription at the end of the billing period",
                code="NOT_SUPPORTED", status_code=501,
            )
        return await self._set_preapproval_status(subscription_id, "cancelled")

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._set_preapproval_status(self._required_param(params, "subscription_id"), "paused")

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._set_preapproval_status(self._required_param(params, "subscription_id"), "authorized")

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Charge another preapproval plan's amount (new_plan_id) x quantity from the next
        cycle. A preapproval's frequency and currency cannot change, so the new plan must
        have the same; the subscription_preapproval webhook records the new amount."""
        subscription_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        current = await self._preapproval(subscription_id)
        current_recurring = current.get("auto_recurring") or {}
        currency = str(current_recurring.get("currency_id") or "").upper()
        plan = await self._plan(new_plan_id, currency)
        recurring = plan["auto_recurring"]
        same_cycle = (
            str(recurring.get("frequency")) == str(current_recurring.get("frequency"))
            and recurring.get("frequency_type") == current_recurring.get("frequency_type")
        )
        if not same_cycle:
            raise KirakException(
                f"Plan {new_plan_id} bills on another cycle; a Mercado Pago subscription keeps its frequency",
                code="PLAN_INTERVAL_MISMATCH", status_code=400,
            )
        unit = self._from_gateway_amount(str(recurring["transaction_amount"]), currency)
        amount = unit * int(params.get("quantity") or 1)
        updated = await self._mercadopago_http("PUT", f"{PREAPPROVAL_PATH}/{subscription_id}", json={
            "auto_recurring": {
                "transaction_amount": self._json_number(self._to_gateway_amount(amount, currency)),
                "currency_id": currency,
            },
        })
        await self._kirak_update("subscriptions", where={
            "subscription_id": subscription_id, "payment_service": self.instance_name,
        }, data={"plan_id": str(new_plan_id)})
        return create_success_response(data={
            "subscription_id": subscription_id, "plan_id": str(new_plan_id), "amount": amount, "currency": currency,
            "status": SUBSCRIPTION_STATUSES.get(str(updated.get("status") or "")),
        })

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a chargeback by its Mercado Pago id."""
        dispute_id = self._required_param(params, "dispute_id")
        if not self._is_id(dispute_id):
            raise KirakException(
                "dispute_id must be a Mercado Pago chargeback id", code="INVALID_DISPUTE_ID", status_code=400,
            )
        chargeback = await self._mercadopago_http("GET", f"{CHARGEBACKS_PATH}/{dispute_id}")
        return create_success_response(data={
            "dispute_id": chargeback.get("id"), "status": chargeback.get("status"), "dispute": chargeback,
        })

    async def _set_preapproval_status(self, subscription_id: str, status: str) -> dict[str, Any]:
        if not self._is_id(subscription_id):
            raise KirakException(
                "subscription_id must be a Mercado Pago subscription id", code="INVALID_SUBSCRIPTION_ID",
                status_code=400,
            )
        updated = await self._mercadopago_http("PUT", f"{PREAPPROVAL_PATH}/{subscription_id}", json={"status": status})
        return create_success_response(data={
            "subscription_id": subscription_id, "status": SUBSCRIPTION_STATUSES.get(str(updated.get("status") or "")),
        })

    async def _plan(self, plan_id: Any, currency: str) -> dict[str, Any]:
        """A preapproval plan, checked before anything is saved: active, in currency,
        with a readable amount and frequency."""
        if not self._is_id(plan_id):
            raise KirakException(
                "subscription_plan_id must be a Mercado Pago preapproval plan id", code="INVALID_SUBSCRIPTION_PLAN_ID",
                status_code=400,
            )
        plan = await self._mercadopago_http("GET", f"{PREAPPROVAL_PLAN_PATH}/{plan_id}")
        recurring = plan.get("auto_recurring")
        if not isinstance(recurring, dict) or not recurring.get("currency_id") or not recurring.get("frequency_type"):
            raise GatewayUnavailable(MERCADOPAGO_CODE, f"MERCADOPAGO returned plan {plan_id} without its terms")
        if not self._is_number(recurring.get("transaction_amount")) or not self._is_id(recurring.get("frequency")):
            raise GatewayUnavailable(MERCADOPAGO_CODE, f"MERCADOPAGO returned plan {plan_id} with unreadable terms")
        if str(recurring["currency_id"]).upper() != currency:
            raise KirakException(
                f"Plan {plan_id} is in {recurring['currency_id']}, not {currency}",
                code="PLAN_CURRENCY_MISMATCH", status_code=400,
            )
        if plan.get("status") and str(plan["status"]).lower() != PLAN_ACTIVE:
            raise KirakException(f"Plan {plan_id} is {plan['status']}, not active", code="PLAN_NOT_ACTIVE", status_code=400)
        return plan

    async def _preapproval(self, subscription_id: str) -> dict[str, Any]:
        if not self._is_id(subscription_id):
            raise KirakException(
                "subscription_id must be a Mercado Pago subscription id", code="INVALID_SUBSCRIPTION_ID",
                status_code=400,
            )
        return await self._mercadopago_http("GET", f"{PREAPPROVAL_PATH}/{subscription_id}")

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify x-signature, skip a repeat delivery, then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = self._verify_webhook(payload, params)
        event_type = str(event.get("type") or "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = hashlib.sha256(payload).hexdigest()
        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[MERCADOPAGO] Duplicate webhook delivery skipped: {event_type}")
            return create_success_response(data={
                "message": "Duplicate event, already processed", "event_type": event_type, "already_processed": True,
            })
        result = await self._dispatch_event(event_type, event)
        if result.get("success") is False:
            raise KirakException(
                result.get("error", "Webhook event processing failed"), code="WEBHOOK_EVENT_PROCESSING_FAILED",
                status_code=500, details={"event_type": event_type},
            )
        result.setdefault("event_type", event_type)
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, event_type)
        return create_success_response(data=result)

    def _verify_webhook(self, payload: bytes, params: dict[str, Any]) -> dict[str, Any]:
        """Check x-signature: v1 = hex HMAC-SHA256 of "id:<data.id>;request-id:<x-request-
        id>;ts:<ts>;" with the webhook secret, data.id taken from the query string and
        lower-cased; a part whose value is absent is left out, as Mercado Pago does. No
        time window on ts: Mercado Pago retries every 15 minutes until answered, and
        whether a retry is signed again is not documented; repeats are deduplicated."""
        headers = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        signature = headers.get(SIGNATURE_HEADER) or params.get("signature") or ""
        if not signature:
            self.logger.warning("[MERCADOPAGO] Missing x-signature header")
            raise KirakException("Missing x-signature header", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        parts = {}
        for part in signature.split(","):
            key, _, value = part.strip().partition("=")
            parts[key.strip()] = value.strip()
        ts, received = parts.get("ts"), parts.get("v1")
        if not ts or not received:
            raise KirakException("Malformed x-signature header", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        query = params.get("query") or {}
        data_id = str(query.get("data.id") or query.get("id") or "").lower()
        request_id = headers.get(REQUEST_ID_HEADER) or ""
        manifest = ""
        if data_id:
            manifest += f"id:{data_id};"
        if request_id:
            manifest += f"request-id:{request_id};"
        manifest += f"ts:{ts};"
        expected = hmac.new(self._webhook_secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(expected.encode("utf-8"), received.encode("utf-8")):
            self.logger.warning("[MERCADOPAGO] Webhook signature mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        # The signed id is the query's; a body naming another object, or an object with
        # no signed id at all, is not trusted.
        body_id = str((event.get("data") or {}).get("id") or "").lower() if isinstance(event.get("data"), dict) else ""
        if body_id and body_id != data_id:
            raise KirakException("Webhook body does not match its signed id", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        return event

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            PAYMENT_TYPE: self._on_payment, PREAPPROVAL_TYPE: self._on_preapproval,
            AUTHORIZED_PAYMENT_TYPE: self._on_authorized_payment, CHARGEBACK_TYPE: self._on_chargeback,
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[MERCADOPAGO] No handler for notification type: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        object_id = str(data.get("id") or "")
        if not self._is_id(object_id):
            return dict(FOREIGN_RESULT)
        try:
            return await handler(object_id, event)
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Mercado Pago retries.
            self.logger.error(f"[MERCADOPAGO] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_payment(self, payment_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """A payment was created or updated: re-read it. The row completes once, when the
        payment is approved for its reference, currency, amount and metadata; refunds in
        refunds[] are recorded once approved. A rejected attempt is only noted (the buyer
        can retry the same checkout)."""
        payment = await self._payment(payment_id)
        if payment is None:
            raise RuntimeError(f"Mercado Pago has no payment {payment_id} yet")
        reference = payment.get("external_reference")
        # A renewal row holds its own payment id; looked up first, since a renewal's
        # payment carries the subscription's external_reference too (its refunds are
        # recorded on the renewal row).
        row = await self._own_transaction(str(payment.get("id")))
        if row is None:
            row = await self._own_transaction(reference)
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("transaction_type") == SUBSCRIPTION_TYPE and row.get("transaction_id") == reference:
            if row.get("payment_status") not in SETTLED_STATUSES:
                # A subscription's charges are recorded from subscription_authorized_payment,
                # which names the subscription; this one only reports its payment.
                return {**result, "message": "Subscription payment handled by its authorized payment", "already_processed": True}
            if str(payment.get("id")) != str((row.get("ipn_dump") or {}).get("mercadopago_payment_id")):
                return {**result, "message": "Renewal payment handled by its authorized payment", "already_processed": True}
        if row.get("payment_status") in SETTLED_STATUSES:
            return await self._on_settled_payment(row, payment, result)
        status = payment.get("status")
        if status in (REJECTED, CANCELLED):
            return await self._note_failed_attempt(row, payment, result)
        if status != APPROVED:
            return {**result, "message": f"Payment {status}", "event_type": f"payment.{status}"}
        if not self._confirms(payment, row, reference):
            self.logger.warning(f"[MERCADOPAGO] Payment {payment.get('id')} not confirmed for {reference}")
            return {**result, "message": "Payment not confirmed by Mercado Pago", "event_type": UNCONFIRMED_EVENT}
        currency = str(payment["currency_id"]).upper()
        first = await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": currency, "ipn_dump": self._payment_dump(payment),
        })
        # The notification's own type ("payment") names the completion; every other
        # outcome above sets its own event_type.
        result.update({
            "message": "Payment completed", "payment_status": "completed",
            "amount": self._paid_amount(payment, currency), "currency": currency,
        })
        if not first:
            settled = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]
            self._note_late_success(settled, payment)
            return {**result, "already_processed": True}
        return result

    async def _on_settled_payment(self, row: dict[str, Any], payment: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        """A payment update for a settled row: records its approved refunds (running
        total) when it is the payment that completed the row; another approved payment
        of the same checkout is a possible double payment, only logged."""
        completed_by = (row.get("ipn_dump") or {}).get("mercadopago_payment_id")
        if str(payment.get("id")) != str(completed_by):
            self._note_late_success(row, payment)
            return {**result, "message": "Transaction already settled", "already_processed": True}
        currency = str(payment.get("currency_id") or row.get("currency") or "").upper()
        recorded = []
        for refund in payment.get("refunds") or []:
            if not isinstance(refund, dict) or refund.get("status") != REFUND_APPROVED or refund.get("id") is None:
                continue
            written, status = await self._apply_refund(row, refund, currency)
            if written:
                recorded.append((refund, status))
                row = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]
        if not recorded:
            return {**result, "message": "Transaction already settled", "already_processed": True}
        refund, status = recorded[-1]
        return {
            **result, "message": "Refund recorded", "event_type": PAYMENT_REFUNDED_EVENT, "payment_status": status,
            "refund_id": str(refund["id"]), "amount": sum(self._refund_amount(r, currency) for r, _ in recorded),
            "currency": currency,
        }

    async def _note_failed_attempt(self, row: dict[str, Any], payment: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        attempt = {
            "mercadopago_payment_id": payment.get("id"), "status": payment.get("status"),
            "status_detail": payment.get("status_detail"),
        }
        self.logger.info(f"[MERCADOPAGO] Payment {attempt['mercadopago_payment_id']} of {row['transaction_id']} {attempt['status']}")
        await self.update_unless_settled(row["id"], {"ipn_dump": {**(row.get("ipn_dump") or {}), "last_failed_attempt": attempt}})
        return {**result, "message": "Payment attempt failed", "event_type": FAILED_ATTEMPT_EVENT}

    def _note_late_success(self, row: dict[str, Any], payment: dict[str, Any]) -> None:
        known = (row.get("ipn_dump") or {}).get("mercadopago_payment_id")
        if payment.get("status") != APPROVED or known is None or str(payment.get("id")) == str(known):
            return
        self.logger.warning(
            f"[MERCADOPAGO] Payment {payment.get('id')} for {row.get('transaction_id')} was approved after "
            f"{known} completed it; check for a double payment"
        )

    async def _on_preapproval(self, subscription_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """A subscription changed: re-read it and store its status, amount and next
        payment date. Reported only when the status changed; an ended subscription is
        never changed again."""
        row = await self._subscription_row(subscription_id)
        if row is None:
            return dict(FOREIGN_RESULT)
        preapproval = await self._preapproval(subscription_id)
        status = SUBSCRIPTION_STATUSES.get(str(preapproval.get("status") or ""))
        result: dict[str, Any] = {
            "success": True, "subscription_id": subscription_id, "subscription_status": status,
            "user_id": row.get("user_id"),
        }
        unchanged = {**result, "message": "Subscription unchanged", "already_processed": True}
        if status is None or row.get("status") in FINAL_SUBSCRIPTION_STATUSES:
            return unchanged
        where = {"subscription_id": subscription_id, "payment_service": self.instance_name}
        details: dict[str, Any] = {}
        recurring = preapproval.get("auto_recurring") or {}
        currency = str(recurring.get("currency_id") or row.get("currency") or "").upper()
        if self._is_number(recurring.get("transaction_amount")) and currency:
            amount = self._from_gateway_amount_lenient(str(recurring["transaction_amount"]), currency)
            if isinstance(amount, int):
                details.update({"amount": amount, "net_amount": amount})
        next_date = self._parse_rfc3339(preapproval.get("next_payment_date"), "next_payment_date")
        if next_date is not None:
            details["expires_on"] = next_date
        if details:
            await self._kirak_update("subscriptions", where=where, data=details)
        if row.get("status") == status:
            return unchanged
        # Conditional, so a cancellation handled meanwhile is never revived.
        updated = await self._kirak_update("subscriptions", where={
            **where, "status__not_in": list(FINAL_SUBSCRIPTION_STATUSES),
        }, data={"status": status})
        if not ((updated or {}).get("data") or {}).get("updated_count", 0):
            return unchanged
        event_type = SUBSCRIPTION_CANCELLED_EVENT if status == CANCELLED_STATUS else SUBSCRIPTION_UPDATED_EVENT
        return {**result, "message": "Subscription updated", "event_type": event_type}

    async def _on_authorized_payment(self, authorized_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """A subscription charge (an "invoice"): its preapproval names the subscription,
        and its payment is re-read before anything is written. The first approved charge
        completes the subscription's row; later ones each save a subscription_renewal row
        keyed by the payment id. A charge Mercado Pago is retrying sets PAST_DUE."""
        authorized = await self._mercadopago_http("GET", f"{AUTHORIZED_PAYMENTS_PATH}/{authorized_id}")
        subscription_id = str(authorized.get("preapproval_id") or "")
        subscription = await self._subscription_row(subscription_id) if subscription_id else None
        if subscription is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "subscription_id": subscription_id, "user_id": subscription.get("user_id")}
        charge = authorized.get("payment") if isinstance(authorized.get("payment"), dict) else {}
        if authorized.get("status") == AUTHORIZED_RECYCLING and charge.get("status") != APPROVED:
            return await self._mark_past_due(subscription, result)
        if not self._is_id(charge.get("id")) or charge.get("status") != APPROVED:
            return {**result, "message": f"Subscription charge {authorized.get('status')}", "already_processed": True}
        payment = await self._payment(str(charge["id"]))
        if payment is None or payment.get("status") != APPROVED:
            raise RuntimeError(f"Subscription charge {charge['id']} is not approved at Mercado Pago yet")
        currency = str(payment.get("currency_id") or "").upper()
        if currency != (subscription.get("currency") or "").upper():
            self.logger.warning(f"[MERCADOPAGO] Subscription charge {payment.get('id')} is in {currency}; not recorded")
            return {**result, "message": "Charge not confirmed by Mercado Pago", "event_type": UNCONFIRMED_EVENT}
        amount = self._paid_amount(payment, currency)
        if amount is None:
            raise RuntimeError(f"Subscription charge {payment.get('id')} has an unreadable amount")
        first_row = await self._subscription_transaction(subscription_id)
        if first_row is not None and first_row.get("payment_status") not in SETTLED_STATUSES:
            return await self._complete_first_charge(first_row, payment, amount, currency, result)
        if first_row is not None and str((first_row.get("ipn_dump") or {}).get("mercadopago_payment_id")) == str(payment["id"]):
            return {**result, "message": "Payment already recorded", "transaction_id": first_row["id"], "already_processed": True}
        return await self._record_renewal(subscription, payment, amount, currency, result)

    async def _complete_first_charge(
        self, row: dict[str, Any], payment: dict[str, Any], amount: int, currency: str, result: dict[str, Any],
    ) -> dict[str, Any]:
        first = await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": currency, "amount": amount, "net_amount": amount, "quantity": 1,
            "ipn_dump": self._payment_dump(payment),
        })
        await self._kirak_update("subscriptions", where={
            "subscription_id": row["subscription_id"], "payment_service": self.instance_name,
            "status__in": [SUBSCRIPTION_STATUSES["pending"], PAST_DUE_STATUS],
        }, data={"status": ACTIVE_STATUS})
        result.update({
            "message": "Payment completed", "event_type": PAYMENT_COMPLETED_EVENT, "transaction_id": row["id"],
            "payment_status": "completed", "amount": amount, "currency": currency,
        })
        if not first:
            result["already_processed"] = True
        return result

    async def _record_renewal(
        self, subscription: dict[str, Any], payment: dict[str, Any], amount: int, currency: str, result: dict[str, Any],
    ) -> dict[str, Any]:
        payment_id = str(payment["id"])
        recorded = await self._own_transaction(payment_id)
        if recorded is not None:
            return {**result, "message": "Payment already recorded", "transaction_id": recorded["id"], "already_processed": True}
        where = {"subscription_id": subscription["subscription_id"], "payment_service": self.instance_name}
        # A charge means the subscription runs again; conditional, so a cancellation
        # handled meanwhile is never revived.
        await self._kirak_update("subscriptions", where={**where, "status__in": [PAST_DUE_STATUS]}, data={"status": ACTIVE_STATUS})
        created_id = await self._create_renewal(payment_id, {
            "user_id":          subscription["user_id"],
            "payment_email":    subscription.get("payment_email", ""),
            "payment_status":   "completed",
            "transaction_id":   payment_id,
            "transaction_type": RENEWAL_TYPE,
            "subscription_id":  subscription["subscription_id"],
            "quantity":         1,
            "amount":           amount,
            "net_amount":       amount,
            "currency":         currency,
            "payment_service":  self.instance_name,
            "payment_meta":     {},
            "ipn_dump":         self._payment_dump(payment),
        })
        if created_id is None:
            return {**result, "message": "Payment already recorded", "already_processed": True}
        return {
            **result, "message": "Subscription renewed", "event_type": SUBSCRIPTION_RENEWED_EVENT,
            "transaction_id": created_id, "payment_status": "completed",
            "amount": amount, "currency": currency,
        }

    async def _mark_past_due(self, subscription: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        updated = await self._kirak_update("subscriptions", where={
            "subscription_id": subscription["subscription_id"], "payment_service": self.instance_name,
            "status__in": [ACTIVE_STATUS],
        }, data={"status": PAST_DUE_STATUS})
        if not ((updated or {}).get("data") or {}).get("updated_count", 0):
            return {**result, "message": "Subscription unchanged", "already_processed": True}
        return {
            **result, "message": "Subscription charge failed", "event_type": SUBSCRIPTION_PAST_DUE_EVENT,
            "subscription_status": PAST_DUE_STATUS,
        }

    async def _on_chargeback(self, chargeback_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """A chargeback: re-read it and report it for a payment that completed a row of
        this instance (a checkout or first charge by its stored payment id, a renewal by
        its row). The row is not changed; chargebacks are answered in Mercado Pago."""
        chargeback = await self._mercadopago_http("GET", f"{CHARGEBACKS_PATH}/{chargeback_id}")
        for payment_id in chargeback.get("payments") or []:
            row = await self._payment_row(str(payment_id))
            if row is None:
                continue
            action = str(event.get("action") or "")
            event_type = DISPUTE_CREATED_EVENT if action in CHARGEBACK_CREATED_ACTIONS else DISPUTE_UPDATED_EVENT
            result: dict[str, Any] = {
                "success": True, "message": "Dispute reported", "event_type": event_type,
                "dispute_id": chargeback.get("id"), "dispute_status": chargeback.get("status"),
                "transaction_id": row["id"], "user_id": row.get("user_id"), "gateway_amount": chargeback.get("amount"),
            }
            currency = str(chargeback.get("currency") or row.get("currency") or "").upper()
            amount = self._paid_amount({"transaction_amount": chargeback.get("amount")}, currency) if currency else None
            if amount is not None:
                result.update({"amount": amount, "currency": currency})
            return result
        return dict(FOREIGN_RESULT)

    async def _payment_row(self, payment_id: str) -> Optional[dict[str, Any]]:
        """This instance's row completed by a Mercado Pago payment, or None: a renewal
        row holds the payment id; a checkout or first charge holds its reference, read
        from the payment, and the payment id in ipn_dump."""
        row = await self._own_transaction(payment_id)
        if row is not None:
            return row
        payment = await self._payment(payment_id)
        row = await self._own_transaction((payment or {}).get("external_reference"))
        if row is None or str((row.get("ipn_dump") or {}).get("mercadopago_payment_id")) != payment_id:
            return None
        return row

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _store_reference(self, db_tid: str) -> str:
        # Random, not derived from idempotency_key: external_reference would repeat in
        # another Kirak database on the account. Stored before the call, so a payment
        # Mercado Pago creates always has its row.
        reference = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": reference})
        return reference

    async def _create_or_fail(self, db_tid: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._mercadopago_http("POST", path, json=body)
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the checkout, so nothing can be paid
            # on this row: FAILED, not PENDING for good.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed", "ipn_dump": {"error_status": e.details.get("status"), "error": e.details.get("body")},
            })
            raise

    def _checkout_link(self, created: dict[str, Any]) -> str:
        url = created.get("init_point")
        if self.environment == "sandbox" and created.get("sandbox_init_point"):
            url = created["sandbox_init_point"]
        if not url:
            raise GatewayUnavailable(MERCADOPAGO_CODE, "MERCADOPAGO returned no checkout link")
        return url

    def _metadata(self, db_tid: str) -> dict[str, Any]:
        return {"kirak_transaction_id": str(db_tid), "kirak_instance": self.instance_name}

    async def _own_transaction(self, reference: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a reference (or a renewal's payment id), or None.
        A bare Kirak row id (metadata) is never used to find one."""
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": str(reference),
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _subscription_row(self, subscription_id: str) -> Optional[dict[str, Any]]:
        rows = await self._kirak_fetch("subscriptions", {
            "subscription_id": subscription_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _subscription_transaction(self, subscription_id: str) -> Optional[dict[str, Any]]:
        rows = await self._kirak_fetch("transactions", {
            "subscription_id": subscription_id,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _payment(self, payment_id: str) -> Optional[dict[str, Any]]:
        """GET /v1/payments/{id}, or None when Mercado Pago has no such payment (404)."""
        return await self._mercadopago_http("GET", f"{PAYMENTS_PATH}/{payment_id}", allow_not_found=True)

    async def _reference_payments(self, gateway_id: Any, reference: str) -> list:
        """The payments of a checkout: the redirect's payment when its id is given, else
        a search by external_reference (newest first)."""
        if self._is_id(gateway_id):
            payment = await self._payment(str(gateway_id))
            return [payment] if payment else []
        found = await self._mercadopago_http("GET", PAYMENTS_SEARCH_PATH, params={
            "external_reference": reference, "sort": "date_created", "criteria": "desc",
        })
        results = found.get("results") if isinstance(found, dict) else None
        if not isinstance(results, list):
            raise GatewayUnavailable(MERCADOPAGO_CODE, "MERCADOPAGO returned a payment search without results")
        return [p for p in results if isinstance(p, dict)]

    def _confirms(self, payment: dict[str, Any], row: dict[str, Any], reference: str) -> bool:
        """Whether a payment is the row's: same external_reference, the row's currency, a
        transaction_amount of at least amount x quantity, and Kirak ids in metadata,
        where present, naming this row and instance."""
        if payment.get("external_reference") != reference:
            return False
        metadata = payment.get("metadata") if isinstance(payment.get("metadata"), dict) else {}
        tagged_tid = metadata.get("kirak_transaction_id")
        if tagged_tid is not None and str(tagged_tid) != str(row.get("id")):
            return False
        tagged_instance = metadata.get("kirak_instance")
        if tagged_instance is not None and tagged_instance != self.instance_name:
            return False
        currency = (row.get("currency") or "").upper()
        if str(payment.get("currency_id") or "").upper() != currency:
            return False
        paid = self._paid_amount(payment, currency)
        return paid is not None and paid >= self._charged_total(row)

    def _paid_amount(self, payment: dict[str, Any], currency: str) -> Optional[int]:
        """transaction_amount (major units, a JSON number read via str: never float) in
        minor units, or None when missing or finer than the currency allows."""
        value = payment.get("transaction_amount")
        if not self._is_number(value):
            return None
        try:
            return self._from_gateway_amount(str(value), currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[MERCADOPAGO] Amount {value} {currency} is off the minor-unit grid")
        return None

    async def _apply_refund(self, row: dict[str, Any], refund: dict[str, Any], currency: str) -> tuple[bool, str]:
        """Record an approved refund ({id, amount}) keyed by its id; see
        _record_refund_total."""
        return await self._record_refund_total(
            row, str(refund["id"]), self._refund_amount(refund, currency),
            {"refund_gateway_amount": refund.get("amount")},
        )

    def _refund_amount(self, refund: dict[str, Any], currency: str) -> int:
        value = refund.get("amount")
        if not self._is_number(value):
            raise ValueError(f"Refund {refund.get('id')} has no readable amount")
        return self._from_gateway_amount_lenient(str(value), currency)

    @staticmethod
    def _payment_dump(payment: dict[str, Any]) -> dict[str, Any]:
        """The payment fields kept in ipn_dump (mercadopago_payment_id is what
        refund_payment refunds)."""
        return {
            "mercadopago_payment_id": payment.get("id"), "status": payment.get("status"),
            "status_detail": payment.get("status_detail"), "gateway_amount": payment.get("transaction_amount"),
            "payment_method_id": payment.get("payment_method_id"), "payment_type_id": payment.get("payment_type_id"),
            "external_reference": payment.get("external_reference"),
        }

    @staticmethod
    def _is_id(value: Any) -> bool:
        """A Mercado Pago numeric id, safe to put in a path."""
        return value is not None and not isinstance(value, bool) and str(value).isdigit()

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _mercadopago_http(
        self, method: str, path: str, *, json: Any = None, params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None, allow_not_found: bool = False,
    ) -> Any:
        """Call a Mercado Pago endpoint and return its JSON object. Raises like
        http.request_json; a 2xx that is not a JSON object is an unknown outcome
        (GatewayUnavailable). allow_not_found: a 404 returns None."""
        try:
            body = await http.request_json(
                self._http, method, self.base_url + path, error_code=MERCADOPAGO_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json, params=params,
                headers={"Authorization": f"Bearer {self._access_token}", **(headers or {})},
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if allow_not_found and e.details.get("status") == HTTP_NOT_FOUND:
                return None
            raise
        if not isinstance(body, dict):
            raise GatewayUnavailable(MERCADOPAGO_CODE, "MERCADOPAGO returned a response that is not an object")
        return body
