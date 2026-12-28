# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PayPal payment provider.

Every gateway call goes through one seam, _paypal_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK:
paypal-server-sdk is under PayPal's own non-open-source license.

    _paypal_http --> _access_token (cached per instance)
         |               `-- POST /v1/oauth2/token (Basic client_id:secret)
         `-- Bearer call; on 401 drop the token, fetch a new one, retry once

One-time payment (webhooks find the row by the stored order/capture id; custom_id =
the Kirak transaction id is only a fallback):

    initiate_payment -- POST /v2/checkout/orders --> PENDING, transaction_id = order id
    buyer approves at the payer-action link
    CHECKOUT.ORDER.APPROVED webhook --+
    verify_payment -------------------+--> _capture --> PROCESSING
    PAYMENT.CAPTURE.COMPLETED webhook --> claim_completion --> COMPLETED,
                                          transaction_id = capture id

Subscription (webhooks find the initial row by its subscription_id column; custom_id
is only a fallback):

    initiate_payment -- POST /v1/billing/subscriptions --> PENDING,
                        transaction_id = subscription_id = subscription id
    buyer approves at the approve link
    BILLING.SUBSCRIPTION.* webhooks --> subscriptions row (status, plan_id)
    first PAYMENT.SALE.COMPLETED --> initial row COMPLETED, transaction_id = sale id
    later PAYMENT.SALE.COMPLETED --> new subscription_renewal row per sale id

Saved PayPal accounts (Vault v3) and off-session charges:

    initiate_payment(save_payment_method) -- order with attributes.vault
    PAYMENT.CAPTURE.COMPLETED --> GET order --> save vault id (method_store) --> claim
    VAULT.PAYMENT-TOKEN.CREATED --> activate a PENDING method
    VAULT.PAYMENT-TOKEN.DELETED --> revoke
    charge_off_session -- row PENDING --> POST order {vault_id} (COMPLETED in one step)
                          --> PROCESSING; PAYMENT.CAPTURE.COMPLETED completes it
"""

import base64
import binascii
import hashlib
import json
import time
from datetime import datetime
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import KIND_UNAVAILABLE, GatewayError, GatewayUnavailable
from kirak.core.provider_check import RESOURCE_NOT_FOUND, CheckResult, http_failure, http_get, http_request

from ..utils.constants import (
    SUBSCRIPTION_ACTIVE, SUBSCRIPTION_CANCELED, SUBSCRIPTION_INCOMPLETE, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_PAUSED,
)
from ..utils.constants import DISPUTE_CLOSED, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_FAILED, REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import (
    SupportsDisputes, SupportsOffSessionCharge, SupportsPause, SupportsPaymentMethods,
    SupportsSubscriptionLifecycle,
)
from ..utils import method_store
from ..utils.constants import GATEWAY_RETRY, REQUIRES_ACTION
from ..utils.currency import format_major

PAYPAL_CODE = "PAYPAL"
SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"
LIVE_BASE_URL = "https://api-m.paypal.com"
ENVIRONMENTS = {"sandbox": SANDBOX_BASE_URL, "live": LIVE_BASE_URL}
OAUTH_TOKEN_PATH = "/v1/oauth2/token"
HTTP_UNAUTHORIZED = 401
VERIFY_WEBHOOK_PATH = "/v1/notifications/verify-webhook-signature"
WEBHOOKS_PATH = "/v1/notifications/webhooks"
VERIFICATION_SUCCESS = "SUCCESS"
# Webhook header -> verify-webhook-signature request field
# (developer.paypal.com/api/rest/webhooks/rest/).
TRANSMISSION_HEADERS = {
    "paypal-auth-algo": "auth_algo",
    "paypal-cert-url": "cert_url",
    "paypal-transmission-id": "transmission_id",
    "paypal-transmission-sig": "transmission_sig",
    "paypal-transmission-time": "transmission_time",
}
# Refresh the OAuth token this long before PayPal says it expires.
TOKEN_EXPIRY_MARGIN_SECONDS = 60
ORDERS_PATH = "/v2/checkout/orders"
CAPTURES_PATH = "/v2/payments/captures"
REQUEST_ID_HEADER = "PayPal-Request-Id"
# custom_id is "<row id>:<kirak_ref>"; a digit-only one predates references.
CUSTOM_ID_SEPARATOR = ":"
# The order's redirect link: payer-action when payment_source is sent, approve otherwise.
APPROVE_LINK_RELS = ("payer-action", "approve")
ORDER_APPROVED = "APPROVED"
# A capture repeated after PayPal's 6 h request-id window; the order was captured before.
ORDER_ALREADY_CAPTURED = "ORDER_ALREADY_CAPTURED"
CAPTURE_REQUEST_PREFIX = "kirak-capture-"
REQUEST_ID_PREFIX = "kirak-"
# Hashed into PayPal-Request-Id with the caller's key, one per Kirak operation.
INITIATE_REQUEST_SCOPE = "initiate"
REFUND_REQUEST_SCOPE = "refund"
OFF_SESSION_REQUEST_SCOPE = "off_session"
# Not a PayPal event: the result event_type of CHECKOUT.ORDER.APPROVED when Kirak's
# capture was refused, since no PAYMENT.CAPTURE.DECLINED follows a capture never made.
CAPTURE_REFUSED_EVENT = "CHECKOUT.ORDER.CAPTURE_REFUSED"
SUBSCRIPTIONS_PATH = "/v1/billing/subscriptions"
PLANS_PATH = "/v1/billing/plans"
# The billing cycle a subscription charges after any trial.
REGULAR_TENURE = "REGULAR"
DISPUTES_PATH = "/v1/customer/disputes"
# provide-evidence takes multipart: the evidence as the "input" JSON part, files optional.
EVIDENCE_INPUT_PART = "input"
EVIDENCE_FILE_PART = "evidence_file"
# PayPal requires a reason (<= 128 chars) to cancel or suspend a subscription.
DEFAULT_REASON = "Requested by merchant"
SUBSCRIPTION_TYPE = "subscription"
RENEWAL_TYPE = "subscription_renewal"
PAST_DUE_STATUS = SUBSCRIPTION_PAST_DUE
# pause_subscription suspends: PayPal's SUSPENDED (also set by PayPal after too many failed payments)
SUSPENDED_STATUS = SUBSCRIPTION_PAUSED
# PayPal never moves a cancelled or expired subscription back, so a late event must not.
FINAL_SUBSCRIPTION_STATUSES = (SUBSCRIPTION_CANCELED,)
# Not a PayPal event: the result event_type of the PAYMENT.SALE.COMPLETED that pays the
# subscription's initial transaction, reported as payment_completed, not as a renewal.
FIRST_SALE_EVENT = "PAYMENT.SALE.COMPLETED.FIRST"
PAYMENT_TOKENS_PATH = "/v3/vault/payment-tokens"
# Save the buyer's PayPal account for merchant-initiated charges once the payment succeeds.
VAULT_ON_SUCCESS = {"store_in_vault": "ON_SUCCESS", "usage_type": "MERCHANT"}
# A vault token PayPal has finished saving; any other status is saved PENDING.
VAULT_STATUS_VAULTED = "VAULTED"
# A later charge the merchant starts on a saved PayPal account.
MERCHANT_STORED_CREDENTIAL = {"payment_initiator": "MERCHANT", "usage": "SUBSEQUENT"}
PAYER_ACTION_REQUIRED = "PAYER_ACTION_REQUIRED"
HTTP_UNPROCESSABLE = 422
PAYPAL_METHOD_TYPE = "paypal"


class PayPalProvider(
    PaymentProvider, SupportsSubscriptionLifecycle, SupportsPause, SupportsDisputes,
    SupportsPaymentMethods, SupportsOffSessionCharge,
):
    """
    PayPal implementation of PaymentProvider.

    Config keys: client_id, client_secret and webhook_id (secrets, from env);
    environment ("sandbox" default, or "live"), success_url, cancel_url.

    Disputes (SupportsDisputes): read, and evidence submitted through PayPal's
    provide-evidence as multipart/form-data, the evidence JSON as the "input" part
    and optional base64 files as file parts (submit_dispute_evidence).

    Saved methods are PayPal accounts in PayPal's Vault, saved during a one-time
    payment. Saving without paying (setup tokens) is not offered: PayPal sends no
    webhook when a buyer approves a setup token, so nothing would create the
    payment token.
    """

    TYPE_NAME = "paypal"
    SECRET_FIELDS = _specs.PAYPAL.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "paypal-transmission-sig"
    # PayPal amounts are major-unit strings; HUF and TWD take no decimals at PayPal
    # although ISO 4217 gives them 2 (developer.paypal.com/api/rest/reference/currency-codes/).
    MAJOR_UNITS = True
    CURRENCY_EXPONENTS = {"HUF": 0, "TWD": 0}
    # One-time orders only; a subscription with save_payment_method is a 501.
    SAVES_DURING_PAYMENT = True
    SUBSCRIPTION_STATUS_MAP = {
        "APPROVAL_PENDING": SUBSCRIPTION_INCOMPLETE, "APPROVED": SUBSCRIPTION_INCOMPLETE,
        "SUSPENDED": SUBSCRIPTION_PAUSED, "CANCELLED": SUBSCRIPTION_CANCELED, "EXPIRED": SUBSCRIPTION_CANCELED,
    }
    # CHECKOUT.ORDER.APPROVED (capture) and PAYMENT.CAPTURE.PENDING are handled but
    # report no event. DECLINED is the Orders v2 name, DENIED the Payments v1 one.
    REFUND_STATUS_MAP = {"COMPLETED": REFUND_SUCCEEDED, "CANCELLED": REFUND_FAILED}
    DISPUTE_STATUS_MAP = {
        "OPEN": DISPUTE_NEEDS_RESPONSE,
        "WAITING_FOR_SELLER_RESPONSE": DISPUTE_NEEDS_RESPONSE,
        "WAITING_FOR_BUYER_RESPONSE": DISPUTE_UNDER_REVIEW,
        "OTHER": DISPUTE_UNDER_REVIEW,
        "RESOLVED": DISPUTE_CLOSED,
    }
    EVENT_MAP = {
        "PAYMENT.CAPTURE.COMPLETED": "payment_completed",
        "PAYMENT.CAPTURE.DECLINED": "payment_failed",
        "PAYMENT.CAPTURE.DENIED": "payment_failed",
        CAPTURE_REFUSED_EVENT: "payment_failed",
        "PAYMENT.CAPTURE.REFUNDED": "refund_completed",
        "PAYMENT.REFUND.PENDING": "refund_pending",
        FIRST_SALE_EVENT: "payment_completed",
        "PAYMENT.SALE.COMPLETED": "subscription_renewed",
        "BILLING.SUBSCRIPTION.ACTIVATED": "subscription_updated",
        "BILLING.SUBSCRIPTION.UPDATED": "subscription_updated",
        "BILLING.SUBSCRIPTION.SUSPENDED": "subscription_updated",
        "BILLING.SUBSCRIPTION.CANCELLED": "subscription_cancelled",
        "BILLING.SUBSCRIPTION.EXPIRED": "subscription_cancelled",
        "BILLING.SUBSCRIPTION.PAYMENT.FAILED": "subscription_past_due",
        "CUSTOMER.DISPUTE.CREATED": "dispute_created",
        "CUSTOMER.DISPUTE.UPDATED": "dispute_updated",
        "CUSTOMER.DISPUTE.RESOLVED": "dispute_updated",
        "VAULT.PAYMENT-TOKEN.CREATED": "payment_method_saved",
        "VAULT.PAYMENT-TOKEN.DELETED": "payment_method_removed",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("client_id", "client_secret")
        environment = config.get("environment", "sandbox")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self.base_url: str = ENVIRONMENTS[environment]
        self._credentials = (config["client_id"], config["client_secret"])
        self.webhook_id: str = config.get("webhook_id", "")
        self.success_url: str = config.get("success_url", "/payment/success")
        self.cancel_url: str = config.get("cancel_url", "/payment/cancel")
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self.logger.info("[PAYPAL] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.base_url == SANDBOX_BASE_URL,
                                 f"environment '{'sandbox' if self.base_url == SANDBOX_BASE_URL else 'live'}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Gets an OAuth token (proves client_id and client_secret for this environment), then
        reads the configured webhook with it, which must belong to this app."""
        response = await http_request("POST", self.base_url + OAUTH_TOKEN_PATH, timeout=timeout,
                                      data={"grant_type": "client_credentials"}, auth=self._credentials)
        if not response.is_success:
            return http_failure(response, "PayPal", resource=False)
        if not self.webhook_id:
            return CheckResult.ok("PayPal accepted the client credentials (no webhook_id to check)")
        token = response.json().get("access_token", "")
        response = await http_get(f"{self.base_url}{WEBHOOKS_PATH}/{self.webhook_id}", timeout=timeout,
                                  headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 404:
            return CheckResult.failed(RESOURCE_NOT_FOUND, "PayPal accepted the client credentials, but webhook_id "
                                                          "is not a webhook of this app")
        if not response.is_success:
            return http_failure(response, "PayPal")
        return CheckResult.ok("PayPal accepted the client credentials; webhook_id is a webhook of this app")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a PayPal order (intent CAPTURE), or a subscription for type
        "subscription", and return its approval link as url."""
        if params.get("type") == SUBSCRIPTION_TYPE:
            if params.get("save_payment_method"):
                raise KirakException(
                    "PayPal cannot save a payment method from a subscription",
                    code="NOT_SUPPORTED", status_code=501,
                )
            return await self._initiate_subscription(params)
        currency = params["currency"].upper()
        amount = int(params["amount"])
        # amount is the unit amount; the order is for all units. Converted before the row
        # is saved, so an amount PayPal cannot take saves nothing.
        value = format_major(self._to_gateway_amount(amount * int(params.get("quantity", 1)), currency))
        paypal: dict[str, Any] = {"experience_context": {"return_url": self.success_url, "cancel_url": self.cancel_url}}
        if params.get("save_payment_method"):
            paypal["attributes"] = {"vault": dict(VAULT_ON_SUCCESS)}
            # Read back by the PAYMENT.CAPTURE.COMPLETED webhook, which saves the method.
            params = dict(params, payment_meta={
                **(params.get("payment_meta") or {}), "save_payment_method": True, "consent": params["consent"],
            })
        params, ref = self._with_ref(params)
        db_tid = await self._save_pending_transaction(params, amount, currency)
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "amount": {"currency_code": currency, "value": value},
                "custom_id": self._custom_id(db_tid, ref),
            }],
            "payment_source": {"paypal": paypal},
        }
        try:
            order = await self._paypal_http(
                "POST", ORDERS_PATH, json=body,
                headers=self._scoped_request_id(INITIATE_REQUEST_SCOPE, params["user_id"], params.get("idempotency_key")),
            )
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the approval link, so nothing can
            # be paid on this row: FAILED, not PENDING for good. A retry with the
            # same key replays the order onto a new row, found by its order id.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed", "ipn_dump": {"error_status": e.details.get("status"), "issue": self._issue(e)},
            })
            raise
        # Stored before the link is read: the order exists at PayPal either way.
        await self._kirak_update("transactions", where={"id": db_tid}, data={
            "transaction_id": order["id"], "ipn_dump": {"order_id": order["id"], "status": order.get("status")},
        })
        url = self._approve_url(order)
        return create_success_response(data={"url": url, "order_id": order["id"], "transaction_id": db_tid, "reference": ref})

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read an order by its id (payment_id) and capture it if the buyer approved it.

        Never marks the row COMPLETED: only PAYMENT.CAPTURE.COMPLETED does that.
        data["status"] is the transaction's status after this call.
        """
        order_id = self._required_param(params, "payment_id")
        order = await self._paypal_http("GET", f"{ORDERS_PATH}/{order_id}")
        row = await self._own_transaction(
            self._order_custom_id(order), (order_id, self._first_capture(order).get("id")),
        )
        if row is None:
            raise KirakException(f"No transaction for order {order_id}", code="TRANSACTION_NOT_FOUND", status_code=404)
        data: dict[str, Any] = {"transaction_id": row["id"], "order_id": order_id}
        if order.get("status") == ORDER_APPROVED:
            try:
                order = (await self._capture(order_id, row["id"]))[0] or order
            except GatewayUnavailable:
                # Outcome unknown: PayPal may have captured. The webhook settles it.
                await self.update_unless_settled(row["id"], {
                    "payment_status": "processing", "ipn_dump": {"order_id": order_id, "outcome": "unknown"},
                })
                data["outcome"] = "unknown"
        data["order_status"] = order.get("status")
        data["capture_id"] = self._first_capture(order).get("id")
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a capture (payment_id = capture id): in full, or partially with amount.

        The refund is recorded by the PAYMENT.CAPTURE.REFUNDED webhook, not here.
        """
        capture_id = self._required_param(params, "payment_id")
        row = await self._capture_transaction(capture_id)
        if row is None:
            raise KirakException(f"No transaction for capture {capture_id}", code="TRANSACTION_NOT_FOUND", status_code=404)
        body: dict[str, Any] = {"custom_id": str(row["id"])}
        if params.get("amount"):
            currency = (params.get("currency") or row.get("currency") or "").upper()
            value = format_major(self._to_gateway_amount(int(params["amount"]), currency))
            body["amount"] = {"currency_code": currency, "value": value}
        refund = await self._paypal_http(
            "POST", f"{CAPTURES_PATH}/{capture_id}/refund", json=body,
            headers=self._scoped_request_id(REFUND_REQUEST_SCOPE, row.get("user_id"), params.get("idempotency_key")),
        )
        return create_success_response(data={
            "refund_id": refund.get("id"), "status": refund.get("status"), "capture_id": capture_id,
        })

    async def _plan_price(self, plan_id: str) -> tuple[int, Optional[str]]:
        """(amount in minor units, currency) of a plan's regular billing cycle: what PayPal
        charges each period after any trial."""
        plan = await self._paypal_http("GET", f"{PLANS_PATH}/{plan_id}")
        cycles = plan.get("billing_cycles") or []
        regular = next((c for c in cycles if c.get("tenure_type") == REGULAR_TENURE), cycles[-1] if cycles else {})
        price = (regular.get("pricing_scheme") or {}).get("fixed_price") or {}
        currency = (price.get("currency_code") or "").upper() or None
        if price.get("value") is None or currency is None:
            return 0, currency
        return self._from_gateway_amount_lenient(price["value"], currency), currency

    async def _initiate_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a subscription on a PayPal plan (subscription_plan_id) and return its
        approve link as url. The plan sets the price, and the row records it: the
        caller's amount / currency are not trusted."""
        plan_id = params.get("subscription_plan_id")
        if not plan_id:
            raise KirakException(
                "subscription_plan_id is required", code="MISSING_SUBSCRIPTION_PLAN_ID", status_code=400,
            )
        amount, currency = await self._plan_price(plan_id)
        params, ref = self._with_ref(params)
        db_tid = await self._save_pending_transaction(params, amount, currency)
        body: dict[str, Any] = {
            "plan_id": plan_id,
            "custom_id": self._custom_id(db_tid, ref),
            # Deprecated by PayPal but still the only return-URL field for subscriptions.
            "application_context": {"return_url": self.success_url, "cancel_url": self.cancel_url},
        }
        if params.get("quantity"):
            body["quantity"] = str(int(params["quantity"]))
        try:
            subscription = await self._paypal_http(
                "POST", SUBSCRIPTIONS_PATH, json=body,
                headers=self._scoped_request_id(INITIATE_REQUEST_SCOPE, params["user_id"], params.get("idempotency_key")),
            )
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the approval link.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException as e:
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed", "ipn_dump": {"error_status": e.details.get("status"), "issue": self._issue(e)},
            })
            raise
        sub_id = subscription["id"]
        await self._kirak_update("transactions", where={"id": db_tid}, data={
            "transaction_id": sub_id, "subscription_id": sub_id,
            "ipn_dump": {"subscription_id": sub_id, "plan_id": plan_id, "status": subscription.get("status")},
        })
        url = self._approve_url(subscription)
        return create_success_response(data={"url": url, "subscription_id": sub_id, "transaction_id": db_tid, "reference": ref})

    # ------------------------------------------------------------------
    # SupportsSubscriptionLifecycle / SupportsPause / SupportsDisputeRead
    # No local writes: the BILLING.SUBSCRIPTION.* webhooks keep subscriptions in sync.
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Cancel a subscription now. PayPal has no cancel at period end, so
        at_period_end=True is NOT_SUPPORTED (501)."""
        sub_id = self._required_param(params, "subscription_id")
        if params.get("at_period_end"):
            raise KirakException(
                "PayPal cannot cancel a subscription at the end of the billing period",
                code="NOT_SUPPORTED", status_code=501,
            )
        await self._paypal_http("POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/cancel", json={"reason": self._reason(params)})
        return create_success_response(data={"subscription_id": sub_id, "status": SUBSCRIPTION_CANCELED})

    async def update_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Revise a subscription to new_plan_id (and quantity). PayPal applies it only
        after the buyer approves at data["url"]; BILLING.SUBSCRIPTION.UPDATED then
        records the new plan."""
        sub_id = self._required_param(params, "subscription_id")
        new_plan_id = self._required_param(params, "new_plan_id")
        body: dict[str, Any] = {"plan_id": new_plan_id}
        if params.get("quantity"):
            body["quantity"] = str(int(params["quantity"]))
        revised = await self._paypal_http("POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/revise", json=body)
        links = {link.get("rel"): link.get("href") for link in (revised or {}).get("links") or []}
        return create_success_response(data={"subscription_id": sub_id, "plan_id": new_plan_id, "url": links.get("approve")})

    async def pause_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Suspend a subscription."""
        sub_id = self._required_param(params, "subscription_id")
        await self._paypal_http("POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/suspend", json={"reason": self._reason(params)})
        return create_success_response(data={"subscription_id": sub_id, "status": SUBSCRIPTION_PAUSED})

    async def resume_subscription(self, params: dict[str, Any]) -> dict[str, Any]:
        """Activate a suspended subscription."""
        sub_id = self._required_param(params, "subscription_id")
        await self._paypal_http("POST", f"{SUBSCRIPTIONS_PATH}/{sub_id}/activate", json={"reason": self._reason(params)})
        return create_success_response(data={"subscription_id": sub_id, "status": SUBSCRIPTION_ACTIVE})

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read a dispute by its PayPal dispute id."""
        dispute_id = self._required_param(params, "dispute_id")
        dispute = await self._paypal_http("GET", f"{DISPUTES_PATH}/{dispute_id}")
        return create_success_response(data={
            "dispute_id": dispute.get("dispute_id"), "status": dispute.get("status"), "dispute": dispute,
        })

    async def submit_dispute_evidence(self, params: dict[str, Any]) -> dict[str, Any]:
        """Provide evidence for a dispute. params["evidence"] is PayPal's provide-evidence
        input ({"evidences": [{"evidence_type", "evidence_info", "notes"}]}), sent as the
        multipart "input" part; params["files"] ({"filename", "content" base64,
        "content_type"} each) are optional -- tracking numbers and notes need none."""
        dispute_id = self._required_param(params, "dispute_id")
        evidence = params.get("evidence")
        if not isinstance(evidence, dict) or not evidence:
            raise KirakException("evidence is required", code="MISSING_EVIDENCE", status_code=400)
        files: list[tuple[str, tuple[Optional[str], bytes, str]]] = [
            (EVIDENCE_INPUT_PART, (None, json.dumps(evidence).encode("utf-8"), "application/json")),
        ]
        for document in params.get("files") or []:
            try:
                content = base64.b64decode(document["content"], validate=True)
            except (KeyError, TypeError, ValueError, binascii.Error):
                raise KirakException(
                    "each file needs a base64 content", code="INVALID_PARAMS", status_code=400,
                )
            files.append((EVIDENCE_FILE_PART, (
                document.get("filename") or EVIDENCE_FILE_PART, content,
                document.get("content_type") or "application/octet-stream",
            )))
        await self._paypal_http("POST", f"{DISPUTES_PATH}/{dispute_id}/provide-evidence", files=files)
        dispute = await self._paypal_http("GET", f"{DISPUTES_PATH}/{dispute_id}")
        return create_success_response(data={"dispute_id": dispute_id, "status": dispute.get("status")})

    async def _payment_row(self, payment_id: str) -> Optional[dict[str, Any]]:
        """Also by the order id the buyer has: once paid, the row holds the capture id
        instead. The order is read for its custom_id and capture."""
        row = await super()._payment_row(payment_id)
        if row is not None:
            return row
        try:
            order = await self._paypal_http("GET", f"{ORDERS_PATH}/{payment_id}")
        except KirakException:
            return None
        return await self._own_transaction(
            self._order_custom_id(order), (payment_id, self._first_capture(order).get("id")),
        )

    @staticmethod
    def _reason(params: dict[str, Any]) -> str:
        return params.get("reason") or DEFAULT_REASON

    # ------------------------------------------------------------------
    # SupportsPaymentMethods / SupportsOffSessionCharge (Vault v3)
    # ------------------------------------------------------------------

    async def detach_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """Delete the payment token from PayPal's vault."""
        await self._paypal_http("DELETE", f"{PAYMENT_TOKENS_PATH}/{params['method']['gateway_method_id']}")
        return create_success_response(data={})

    async def set_default_payment_method(self, params: dict[str, Any]) -> dict[str, Any]:
        """PayPal's vault has no default token; the choice is kept only in payment_methods."""
        return create_success_response(data={})

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """One order on the vaulted account. PayPal captures it in the same call, but the
        row stays PROCESSING: only PAYMENT.CAPTURE.COMPLETED completes it."""
        currency = params["currency"].upper()
        value = format_major(self._to_gateway_amount(params["amount"], currency))
        params, ref = self._with_ref(params)
        tid = await self._save_off_session_transaction(params)
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "amount": {"currency_code": currency, "value": value},
                "custom_id": self._custom_id(tid, ref),
                "description": params.get("description") or params["name"],
            }],
            "payment_source": {"paypal": {
                "vault_id": params["method"]["gateway_method_id"],
                "stored_credential": dict(MERCHANT_STORED_CREDENTIAL),
            }},
        }
        try:
            order = await self._paypal_http(
                "POST", ORDERS_PATH, json=body,
                headers=self._scoped_request_id(OFF_SESSION_REQUEST_SCOPE, params["user_id"], params["idempotency_key"]),
            )
        except GatewayUnavailable as e:
            return await self._off_session_unknown(tid, e)
        except KirakException as e:
            return await self._off_session_refused(tid, e)
        if order.get("status") == PAYER_ACTION_REQUIRED:
            await self.update_unless_settled(tid, {
                "transaction_id": order["id"], "payment_status": REQUIRES_ACTION,
                "ipn_dump": {"order_id": order["id"], "status": order.get("status")},
            })
            return self._off_session_result(tid, REQUIRES_ACTION, order["id"])
        capture = self._first_capture(order)
        ipn_dump = {"order_id": order["id"], "capture_id": capture.get("id"), "capture_status": capture.get("status")}
        # The capture id, as returned in gateway_payment_id, so an idempotent replay (which
        # reports transaction_id) gives the same id. Capture webhooks match it too.
        gateway_id = capture.get("id") or order["id"]
        if capture.get("status") in ("DECLINED", "FAILED"):
            decline_code = self._processor_code(capture) or capture.get("status")
            await self.update_unless_settled(tid, {
                "transaction_id": gateway_id, "payment_status": "failed",
                "ipn_dump": {**ipn_dump, "decline_code": decline_code},
            })
            return self._off_session_result(tid, "failed", capture.get("id"), decline_code)
        await self.update_unless_settled(tid, {
            "transaction_id": gateway_id, "payment_status": "processing", "ipn_dump": ipn_dump,
        })
        status = "completed" if capture.get("status") == "COMPLETED" else "processing"
        return self._off_session_result(tid, status, capture.get("id"))

    async def _off_session_refused(self, tid: str, error: KirakException) -> dict[str, Any]:
        """A definite 4xx. A 422 is PayPal refusing this charge (a decline, or the payer
        must act) and is returned; any other 4xx is a bad request and raises."""
        issue = self._issue(error)
        if error.details.get("status") == HTTP_UNPROCESSABLE and issue == PAYER_ACTION_REQUIRED:
            await self.update_unless_settled(tid, {"payment_status": REQUIRES_ACTION, "ipn_dump": {"issue": issue}})
            return self._off_session_result(tid, REQUIRES_ACTION, None)
        await self.update_unless_settled(tid, {
            "payment_status": "failed",
            "ipn_dump": {"error_status": error.details.get("status"), "issue": issue, "decline_code": issue},
        })
        if error.details.get("status") != HTTP_UNPROCESSABLE:
            raise error
        return self._off_session_result(tid, "failed", None, issue)

    async def _save_vaulted_method(self, row: dict[str, Any], order_id: Optional[str]) -> None:
        """Save the PayPal account an order vaulted (payment_source.paypal.attributes.vault).

        An unknown read outcome raises, so the webhook is redelivered before the claim; a
        refused read or an order PayPal did not vault is logged and must not block the
        payment's completion.
        """
        try:
            order = await self._paypal_http("GET", f"{ORDERS_PATH}/{order_id}")
        except GatewayUnavailable:
            raise
        except KirakException as e:
            self.logger.warning(f"[PAYPAL] Could not read order {order_id} to save its vault: {e.details.get('status')}")
            return
        paypal = (order.get("payment_source") or {}).get("paypal") or {}
        vault = (paypal.get("attributes") or {}).get("vault") or {}
        if not vault.get("id"):
            self.logger.warning(f"[PAYPAL] Order {order_id} was not vaulted; no payment method saved")
            return
        status = method_store.METHOD_ACTIVE if vault.get("status") == VAULT_STATUS_VAULTED else method_store.METHOD_PENDING
        meta = {"email_address": paypal["email_address"]} if paypal.get("email_address") else {}
        try:
            await method_store.save_method(
                self._crud, self.instance_name, row["user_id"], vault["id"],
                gateway_customer_id=(vault.get("customer") or {}).get("id") or "", method_type=PAYPAL_METHOD_TYPE,
                brand=PAYPAL_METHOD_TYPE, consent=(row.get("payment_meta") or {}).get("consent") or {}, meta=meta,
                status=status,
            )
        except method_store.MethodOwnedByAnotherUser as e:
            self.logger.warning(f"[PAYPAL] Vault of order {order_id}: {e.message}; not saved")

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify the webhook with PayPal, skip a repeat delivery, then dispatch."""
        event = await self._verify_webhook(params.get("payload", b""), params.get("headers") or {})
        event_id = event.get("id", "")
        event_type = event.get("event_type", "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"

        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[PAYPAL] Duplicate webhook event skipped: {event_id}")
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

    async def _verify_webhook(self, payload: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """Ask PayPal whether this delivery is genuine (verify-webhook-signature).

        There is no freshness window on paypal-transmission-time: PayPal retries a
        delivery for up to 3 days and does not document re-signing a retry, so a
        window could reject every retry. Replays are covered by the online check
        plus webhook_events dedup on the event id.
        """
        if not self.webhook_id:
            self.logger.error("[PAYPAL] webhook_id is not configured")
            raise KirakException(
                "Webhook ID not configured", code="WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500,
            )

        received = {name.lower(): value for name, value in headers.items()}
        fields: dict[str, str] = {}
        for header, field in TRANSMISSION_HEADERS.items():
            value = received.get(header)
            if not value:
                self.logger.warning(f"[PAYPAL] Missing webhook header {header}")
                raise KirakException(
                    f"Missing webhook header {header}", code="MISSING_WEBHOOK_SIGNATURE", status_code=400,
                )
            fields[field] = value

        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)

        fields["webhook_id"] = self.webhook_id
        # PayPal checks the event exactly as it was sent; parsing and re-serialising it
        # can change the bytes and fail verification, so the raw body is spliced in.
        body = json.dumps(fields).encode("utf-8")[:-1] + b',"webhook_event":' + payload + b"}"
        result = await self._paypal_http("POST", VERIFY_WEBHOOK_PATH, content=body)
        if (result or {}).get("verification_status") != VERIFICATION_SUCCESS:
            self.logger.warning("[PAYPAL] Webhook signature verification failed")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        return event

    async def _dispatch_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type = event.get("event_type", "")
        handlers = {
            "CHECKOUT.ORDER.APPROVED": self._on_order_approved,
            "PAYMENT.CAPTURE.COMPLETED": self._on_capture_completed,
            "PAYMENT.CAPTURE.DECLINED": self._on_capture_declined,
            "PAYMENT.CAPTURE.DENIED": self._on_capture_declined,
            "PAYMENT.CAPTURE.PENDING": self._on_capture_pending,
            "PAYMENT.CAPTURE.REFUNDED": self._on_capture_refunded,
            "PAYMENT.REFUND.PENDING": self._on_refund_pending,
            "PAYMENT.SALE.COMPLETED": self._on_sale_completed,
            "BILLING.SUBSCRIPTION.ACTIVATED": self._on_subscription_changed,
            "BILLING.SUBSCRIPTION.UPDATED": self._on_subscription_changed,
            "BILLING.SUBSCRIPTION.SUSPENDED": self._on_subscription_changed,
            "BILLING.SUBSCRIPTION.CANCELLED": self._on_subscription_changed,
            "BILLING.SUBSCRIPTION.EXPIRED": self._on_subscription_changed,
            "BILLING.SUBSCRIPTION.PAYMENT.FAILED": self._on_subscription_payment_failed,
            "CUSTOMER.DISPUTE.CREATED": self._on_dispute,
            "CUSTOMER.DISPUTE.UPDATED": self._on_dispute,
            "CUSTOMER.DISPUTE.RESOLVED": self._on_dispute,
            "VAULT.PAYMENT-TOKEN.CREATED": self._on_token_created,
            "VAULT.PAYMENT-TOKEN.DELETED": self._on_token_deleted,
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[PAYPAL] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        try:
            return await handler(event.get("resource") or {})
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and PayPal redelivers.
            self.logger.error(f"[PAYPAL] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_order_approved(self, order: dict[str, Any]) -> dict[str, Any]:
        row = await self._own_transaction(self._order_custom_id(order), (order.get("id"),))
        if row is None:
            return dict(FOREIGN_RESULT)
        captured, failed = await self._capture(order["id"], row["id"])
        if failed:
            # No capture was created, so no PAYMENT.CAPTURE.DECLINED will follow: this
            # webhook reports the failure itself.
            return {
                "success": True, "message": "Capture refused", "transaction_id": row["id"],
                "payment_status": "failed", "user_id": row.get("user_id"), "event_type": CAPTURE_REFUSED_EVENT,
            }
        message = "Order captured" if captured else "Capture refused"
        return {"success": True, "message": message, "transaction_id": row["id"]}

    async def _on_capture_completed(self, capture: dict[str, Any]) -> dict[str, Any]:
        row = await self._own_transaction(capture.get("custom_id"), self._capture_ids(capture))
        if row is None:
            return dict(FOREIGN_RESULT)
        money = capture.get("amount") or {}
        currency = (money.get("currency_code") or row.get("currency") or "").upper()
        amount = self._from_gateway_amount_lenient(money["value"], currency)
        ipn_dump = {
            "order_id": self._related_order_id(capture), "capture_id": capture["id"],
            "status": capture.get("status"), "amount": amount,
        }
        mismatch = await self._amount_mismatch(
            row, amount, currency, {"transaction_id": capture["id"], "ipn_dump": ipn_dump},
        )
        if mismatch:
            return mismatch
        # Saved before the claim so a failed save is retried by the redelivery; never for a
        # settled row, so a late redelivery cannot bring back a method removed since.
        wants_save = (row.get("payment_meta") or {}).get("save_payment_method")
        if wants_save and row.get("payment_status") not in SETTLED_STATUSES:
            order_id = self._related_order_id(capture) or (row.get("ipn_dump") or {}).get("order_id")
            await self._save_vaulted_method(row, order_id)
        first = await self.claim_completion(row["id"], {
            "transaction_id": capture["id"], "payment_status": "completed", "currency": currency,
            "ipn_dump": ipn_dump,
        })
        result: dict[str, Any] = {
            "success": True, "message": "Payment completed", "transaction_id": row["id"],
            "payment_status": "completed", "user_id": row.get("user_id"), "amount": amount, "currency": currency,
        }
        if not first:
            result["already_processed"] = True
        return result

    async def _on_capture_declined(self, capture: dict[str, Any]) -> dict[str, Any]:
        row = await self._own_transaction(capture.get("custom_id"), self._capture_ids(capture))
        if row is None:
            return dict(FOREIGN_RESULT)
        ipn_dump: dict[str, Any] = {"capture_id": capture.get("id"), "status": capture.get("status")}
        # ipn_dump is replaced, so a decline code the charge call stored is carried over.
        decline_code = self._processor_code(capture) or (row.get("ipn_dump") or {}).get("decline_code")
        if decline_code:
            ipn_dump["decline_code"] = decline_code
        written = await self.update_unless_settled(row["id"], {"payment_status": "failed", "ipn_dump": ipn_dump})
        if not written:
            return {
                "success": True, "message": "Transaction already settled", "transaction_id": row["id"],
                "already_processed": True,
            }
        return {
            "success": True, "message": "Payment declined", "transaction_id": row["id"],
            "payment_status": "failed", "user_id": row.get("user_id"),
        }

    async def _on_capture_pending(self, capture: dict[str, Any]) -> dict[str, Any]:
        row = await self._own_transaction(capture.get("custom_id"), self._capture_ids(capture))
        if row is None:
            return dict(FOREIGN_RESULT)
        await self.update_unless_settled(row["id"], {
            "payment_status": "processing",
            "ipn_dump": {"capture_id": capture.get("id"), "status": capture.get("status")},
        })
        return {"success": True, "message": "Capture pending", "transaction_id": row["id"]}

    async def _on_capture_refunded(self, refund: dict[str, Any]) -> dict[str, Any]:
        row = await self._refund_transaction(refund)
        if row is None:
            return dict(FOREIGN_RESULT)
        money = refund.get("amount") or {}
        currency = (money.get("currency_code") or row.get("currency") or "").upper()
        amount = self._from_gateway_amount_lenient(money["value"], currency)
        # total_refunded_amount is cumulative over every refund of the capture, so partial
        # refunds that add up to the full amount end REFUNDED. Refund events can arrive out
        # of order, so the refunds already recorded (plus this one) also count: a REFUNDED
        # row never goes back to PARTIALLY_REFUNDED.
        refunded = await self._refunded_amount(row, exclude_refund_id=refund.get("id")) + amount
        total = (refund.get("seller_payable_breakdown") or {}).get("total_refunded_amount") or {}
        if total.get("value") is not None:
            total_currency = (total.get("currency_code") or currency).upper()
            refunded = max(refunded, self._from_gateway_amount_lenient(total["value"], total_currency))
        status = "refunded" if refunded >= self._charged_total(row) else "partially_refunded"
        if row.get("payment_status") == "refunded":
            status = "refunded"
        recorded = await self._record_refund(
            row["id"], refund.get("id"), amount,
            {"refund_id": refund.get("id"), "status": refund.get("status"), "amount": amount},
            payment_status=status,
        )
        if not recorded:
            return {
                "success": True, "message": "Refund already processed", "refund_id": refund.get("id"),
                "already_processed": True,
            }
        return {
            "success": True, "message": "Refund recorded", "refund_id": refund.get("id"),
            "transaction_id": row["id"], "payment_status": status,
        }

    async def _on_refund_pending(self, refund: dict[str, Any]) -> dict[str, Any]:
        """Reported as refund_pending; the row is settled by PAYMENT.CAPTURE.REFUNDED later."""
        row = await self._refund_transaction(refund)
        if row is None:
            return dict(FOREIGN_RESULT)
        return {
            "success": True, "message": "Refund pending", "refund_id": refund.get("id"),
            "transaction_id": row["id"],
        }

    async def _on_subscription_changed(self, subscription: dict[str, Any]) -> dict[str, Any]:
        status = self._subscription_status(subscription.get("status"))
        if not status:
            raise ValueError(f"Subscription {subscription.get('id')} event has no Kirak status: {subscription.get('status')!r}")
        return await self._record_subscription_status(subscription, status)

    async def _on_subscription_payment_failed(self, subscription: dict[str, Any]) -> dict[str, Any]:
        return await self._record_subscription_status(subscription, PAST_DUE_STATUS)

    async def _record_subscription_status(self, subscription: dict[str, Any], status: str) -> dict[str, Any]:
        """Save the subscriptions row with this status (and the event's plan_id).

        A delivery that changes nothing (a repeat, or a late event for a subscription
        already CANCELED) is already_processed, so it reports no event.
        """
        row = await self._subscription_transaction(subscription.get("custom_id"), subscription.get("id"))
        if row is None:
            return dict(FOREIGN_RESULT)
        sub_id = subscription["id"]
        result: dict[str, Any] = {
            "success": True, "subscription_id": sub_id, "subscription_status": status,
            "transaction_id": row["id"], "user_id": row.get("user_id"),
        }
        changed = await self._save_subscription(
            row, sub_id, status, subscription.get("plan_id"), self._next_billing_time(subscription),
        )
        if not changed:
            return {**result, "message": "Subscription unchanged", "already_processed": True}
        return {**result, "message": "Subscription updated"}

    async def _save_subscription(
        self, row: dict[str, Any], sub_id: str, status: str, plan_id: Optional[str], expires_on: Optional[datetime],
    ) -> bool:
        """Create or update the subscriptions row. Returns whether its status or plan changed.

        Status events are applied in the order received (PayPal's resource carries no
        sequence Kirak can store), except that CANCELED is final and a
        PAYMENT.FAILED never overwrites SUSPENDED. A new expires_on alone is written
        but reports no change.
        """
        existing = await self._kirak_fetch("subscriptions", {"subscription_id": sub_id}, 1)
        if not existing:
            await self._kirak_create("subscriptions", {
                "user_id":         row["user_id"],
                "payment_service": self.instance_name,
                "subscription_id": sub_id,
                "payment_email":   row.get("payment_email", ""),
                "plan_id":         plan_id or "",
                # PayPal's subscription carries no plan price; each sale updates it.
                "amount":          row.get("amount") or 0,
                "net_amount":      row.get("amount") or 0,
                "currency":        row.get("currency"),
                "status":          status,
                "expires_on":      expires_on,
            })
            return True
        current = existing[0]
        if current.get("status") in FINAL_SUBSCRIPTION_STATUSES:
            return False
        if status == PAST_DUE_STATUS and current.get("status") == SUSPENDED_STATUS:
            return False
        data: dict[str, Any] = {"status": status}
        if plan_id:
            data["plan_id"] = plan_id
        changed = any(current.get(key) != value for key, value in data.items())
        if expires_on:
            data["expires_on"] = expires_on
        if changed or expires_on:
            await self._kirak_update("subscriptions", where={"subscription_id": sub_id}, data=data)
        return changed

    def _next_billing_time(self, subscription: Any) -> Optional[datetime]:
        """billing_info.next_billing_time (RFC 3339) as an aware datetime, or None."""
        value = (((subscription or {}).get("billing_info") or {}).get("next_billing_time"))
        return self._parse_rfc3339(value, "next_billing_time")

    async def _subscription_period_end(self, sub_id: str) -> Optional[datetime]:
        """The subscription's next billing time, read from PayPal after a sale.

        An unknown outcome raises, so the webhook fails before any write and PayPal
        redelivers; a refused read only skips expires_on (the sale is still recorded).
        """
        try:
            subscription = await self._paypal_http("GET", f"{SUBSCRIPTIONS_PATH}/{sub_id}")
        except GatewayUnavailable:
            raise
        except KirakException as e:
            self.logger.warning(f"[PAYPAL] Could not read subscription {sub_id}: {e.details.get('status')}")
            return None
        return self._next_billing_time(subscription)

    async def _on_sale_completed(self, sale: dict[str, Any]) -> dict[str, Any]:
        """A subscription payment (billing_agreement_id = subscription id).

        The first sale pays the initial transaction initiate_payment saved, so it
        completes that row (reported as payment_completed) instead of adding a second
        one; every later sale is a new subscription_renewal row. The sale id becomes the
        row's transaction_id, which is what tells a redelivery apart.
        """
        sub_id = sale.get("billing_agreement_id")
        sale_id = sale.get("id")
        if not sub_id or not sale_id:
            return dict(FOREIGN_RESULT)
        initial = await self._subscription_transaction(None, sub_id)
        if initial is None:
            return dict(FOREIGN_RESULT)
        money = sale.get("amount") or {}
        currency = (money.get("currency") or initial.get("currency") or "").upper()
        amount = self._from_gateway_amount_lenient(money["total"], currency)
        result: dict[str, Any] = {
            "success": True, "subscription_id": sub_id, "sale_id": sale_id, "payment_status": "completed",
            "user_id": initial.get("user_id"), "amount": amount, "currency": currency,
        }
        recorded = await self._kirak_fetch("transactions", {
            "transaction_id": sale_id,
            "payment_service": self.instance_name,
        }, 1)
        if recorded:
            return {**result, "message": "Sale already recorded", "transaction_id": recorded[0]["id"], "already_processed": True}

        # Before the row write that marks the sale done, so a failure here is retried.
        period: dict[str, Any] = {"amount": amount, "net_amount": amount}
        expires_on = await self._subscription_period_end(sub_id)
        if expires_on:
            period["expires_on"] = expires_on
        await self._kirak_update("subscriptions", where={"subscription_id": sub_id}, data=period)
        await self._kirak_update(
            "subscriptions", where={"subscription_id": sub_id, "status": PAST_DUE_STATUS}, data={"status": SUBSCRIPTION_ACTIVE},
        )
        ipn_dump = {"subscription_id": sub_id, "sale_id": sale_id, "state": sale.get("state"), "amount": amount}
        if initial.get("payment_status") not in SETTLED_STATUSES:
            first = await self.claim_completion(initial["id"], {
                "transaction_id": sale_id, "payment_status": "completed", "currency": currency, "ipn_dump": ipn_dump,
            })
            if first:
                return {
                    **result, "message": "First subscription payment completed", "transaction_id": initial["id"],
                    "event_type": FIRST_SALE_EVENT,
                }
            # Lost the claim: a concurrent delivery of this same sale is a repeat; only a
            # different payment settling the row makes this sale a renewal.
            current = await self._kirak_fetch("transactions", {"id": initial["id"]}, 1)
            if current and current[0].get("transaction_id") == sale_id:
                return {
                    **result, "message": "Sale already recorded", "transaction_id": initial["id"],
                    "already_processed": True,
                }
        created = await self._kirak_create("transactions", {
            "user_id":          initial["user_id"],
            "payment_email":    initial.get("payment_email", ""),
            "payment_status":   "completed",
            "transaction_id":   sale_id,
            "transaction_type": RENEWAL_TYPE,
            "subscription_id":  sub_id,
            "quantity":         1,
            "amount":           amount,
            "net_amount":       amount,
            "currency":         currency,
            "payment_service":  self.instance_name,
            "payment_meta":     {},
            "ipn_dump":         ipn_dump,
        })
        return {**result, "message": "Subscription renewed", "transaction_id": (created.get("data") or {}).get("id")}

    async def _on_dispute(self, dispute: dict[str, Any]) -> dict[str, Any]:
        """Reported as a notification; the transaction row is not changed (a DISPUTED
        status is not settled, so it would let a late completion event rewrite the row,
        and many PayPal disputes are inquiries that move no money)."""
        row = await self._dispute_transaction(dispute)
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "message": "Dispute reported", "dispute_id": dispute.get("dispute_id"),
            "dispute_status": dispute.get("status"), "transaction_id": row["id"], "user_id": row.get("user_id"),
        }
        money = dispute.get("dispute_amount") or {}
        if money.get("value") is not None and money.get("currency_code"):
            currency = money["currency_code"].upper()
            result["amount"] = self._from_gateway_amount_lenient(money["value"], currency)
            result["currency"] = currency
        return result

    async def _on_token_created(self, token: dict[str, Any]) -> dict[str, Any]:
        """Activate a method saved PENDING because its vault was not final yet. A token
        this instance never saved (or one already active) changes nothing."""
        row = await method_store.activate_method(self._crud, self.instance_name, token.get("id") or "")
        if row is None:
            return {"success": True, "message": "Payment token was not pending", "already_processed": True}
        return {
            "success": True, "message": "Payment method saved", "user_id": row["user_id"], "payment_method_id": row["id"],
        }

    async def _on_token_deleted(self, token: dict[str, Any]) -> dict[str, Any]:
        row = await method_store.revoke_method(self._crud, self.instance_name, token.get("id") or "")
        if row is None:
            # Unknown here, or already revoked by detach_payment_method.
            return {"success": True, "message": "Payment method was not active", "already_processed": True}
        return {
            "success": True, "message": "Payment method removed", "user_id": row["user_id"], "payment_method_id": row["id"],
        }

    # ------------------------------------------------------------------
    # Capture and transaction helpers
    # ------------------------------------------------------------------

    async def _capture(self, order_id: str, db_tid: str) -> tuple[Optional[dict[str, Any]], bool]:
        """Capture an approved order and write PROCESSING (or FAILED for a declined capture).

        Called from the CHECKOUT.ORDER.APPROVED webhook and from verify_payment with the
        same PayPal-Request-Id, so PayPal replays the first result within its 6 h window;
        after that it answers ORDER_ALREADY_CAPTURED and the order is read instead. The id
        is keyed on the order id: order ids are unique at PayPal, Kirak row ids are not
        across databases sharing one PayPal account.

        Returns (order, False), or (None, refused_written) when PayPal refused the capture;
        refused_written is True when this call wrote the row FAILED.
        Raises GatewayUnavailable when the outcome is unknown (row unchanged), including
        a 429: a rate-limited capture was not processed and must be retried.
        """
        path = f"{ORDERS_PATH}/{order_id}/capture"
        try:
            order = await self._paypal_http(
                "POST", path, json={}, headers=self._request_id(f"{CAPTURE_REQUEST_PREFIX}{order_id}"),
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if e.code != f"{PAYPAL_CODE}_ERROR":
                raise
            issue = self._issue(e)
            if issue != ORDER_ALREADY_CAPTURED:
                self.logger.warning(f"[PAYPAL] Capture of order {order_id} refused: {issue}")
                written = await self.update_unless_settled(db_tid, {
                    "payment_status": "failed", "ipn_dump": {"order_id": order_id, "issue": issue},
                })
                return None, written
            order = await self._paypal_http("GET", f"{ORDERS_PATH}/{order_id}")
        capture = self._first_capture(order)
        declined = capture.get("status") in ("DECLINED", "FAILED")
        if not declined and await self._declined_earlier(db_tid, capture.get("id")):
            # A replayed capture response must not undo the DECLINED webhook's FAILED.
            return order, False
        await self.update_unless_settled(db_tid, {
            "payment_status": "failed" if declined else "processing",
            "ipn_dump": {"order_id": order_id, "capture_id": capture.get("id"), "capture_status": capture.get("status")},
        })
        return order, False

    async def _declined_earlier(self, db_tid: str, capture_id: Optional[str]) -> bool:
        """Whether the row is already FAILED for this very capture."""
        if not capture_id:
            return False
        rows = await self._kirak_fetch("transactions", {"id": db_tid}, 1)
        if not rows or rows[0].get("payment_status") != "failed":
            return False
        return (rows[0].get("ipn_dump") or {}).get("capture_id") == capture_id

    async def _own_transaction(self, custom_id: Any, gateway_ids: tuple) -> Optional[dict[str, Any]]:
        """The row this instance created for a PayPal order or capture, or None.

        Matched first by transaction_id: the order id until completion, the capture id
        after it. A retry after an unknown initiate outcome makes a second row, and
        PayPal-Request-Id replay hands it the original order (whose custom_id names the
        first row), so the order id, not custom_id, says which row owns the order.

        custom_id is only a fallback, for a row of this instance that never stored an
        order id. A row that holds a different id is not taken: other software on the same
        PayPal account can set a custom_id of its own. Nor is one whose kirak_ref
        custom_id does not carry (see _matches_kirak_ref).
        """
        for gateway_id in gateway_ids:
            if not gateway_id:
                continue
            rows = await self._kirak_fetch("transactions", {
                "transaction_id": gateway_id,
                "payment_service": self.instance_name,
            }, 1)
            if rows:
                return rows[0]
        tid, ref = self._parse_custom_id(custom_id)
        if tid is None:
            return None
        rows = await self._kirak_fetch("transactions", {"id": tid, "payment_service": self.instance_name}, 1)
        if not rows or rows[0].get("transaction_id") or not self._matches_kirak_ref(rows[0], ref):
            return None
        return rows[0]

    async def _capture_transaction(self, capture_id: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's completed row for a capture id, or None."""
        if not capture_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": capture_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _refund_transaction(self, refund: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The row a refund belongs to, by its capture id only.

        custom_id is not used: refunding a row that has not stored its capture id yet would
        settle it, and the later PAYMENT.CAPTURE.COMPLETED would then be a repeat that never
        stores the capture id or reports payment_completed.
        """
        return await self._capture_transaction(self._refunded_capture_id(refund))

    async def _subscription_transaction(self, custom_id: Any, sub_id: Optional[str]) -> Optional[dict[str, Any]]:
        """The initial transaction this instance saved for a subscription, or None.

        Matched by the subscription_id column (transaction_id holds the first sale id
        once paid). custom_id is only a fallback, for a row of this instance that never
        stored a subscription (initiate_payment's outcome was unknown); that row then
        takes the subscription id. A row holding another id is never taken, as in
        _own_transaction.
        """
        if not sub_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "subscription_id": sub_id,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, 1)
        if rows:
            return rows[0]
        tid, ref = self._parse_custom_id(custom_id)
        if tid is None:
            return None
        rows = await self._kirak_fetch("transactions", {
            "id": tid,
            "transaction_type": SUBSCRIPTION_TYPE,
            "payment_service": self.instance_name,
        }, 1)
        if not rows or rows[0].get("subscription_id") or rows[0].get("transaction_id"):
            return None
        if not self._matches_kirak_ref(rows[0], ref):
            return None
        ids = {"transaction_id": sub_id, "subscription_id": sub_id}
        await self._kirak_update("transactions", where={"id": rows[0]["id"]}, data=ids)
        return {**rows[0], **ids}

    async def _dispute_transaction(self, dispute: dict[str, Any]) -> Optional[dict[str, Any]]:
        """This instance's row for a disputed capture or sale (seller_transaction_id)."""
        for disputed in dispute.get("disputed_transactions") or []:
            row = await self._capture_transaction(disputed.get("seller_transaction_id"))
            if row is not None:
                return row
        return None

    @staticmethod
    def _request_id(key: Optional[str]) -> Optional[dict[str, str]]:
        return {REQUEST_ID_HEADER: key} if key else None

    @staticmethod
    def _scoped_request_id(operation: str, user_id: Any, key: Optional[str]) -> Optional[dict[str, str]]:
        """PayPal-Request-Id for a caller's idempotency_key. Kirak keys are per user and up
        to 200 chars; PayPal's header is per account and at most 108 chars, so a hash is
        sent. The operation is part of it so one key reused for, say, a payment and a
        refund never makes PayPal replay the other call's result."""
        if not key:
            return None
        digest = hashlib.sha256(f"{operation}:{user_id}:{key}".encode("utf-8")).hexdigest()
        return {REQUEST_ID_HEADER: f"{REQUEST_ID_PREFIX}{digest}"}

    @staticmethod
    def _issue(error: KirakException) -> Optional[str]:
        """The first issue code of a PayPal error body (details[].issue)."""
        body = error.details.get("body")
        if not isinstance(body, dict):
            return None
        for detail in body.get("details") or []:
            if isinstance(detail, dict) and detail.get("issue"):
                return detail["issue"]
        return None

    @staticmethod
    def _approve_url(order: Any) -> str:
        links = {link.get("rel"): link.get("href") for link in (order or {}).get("links") or []}
        for rel in APPROVE_LINK_RELS:
            if links.get(rel):
                return links[rel]
        raise KirakException("PayPal order has no approval link", code="PAYPAL_ERROR", status_code=502)

    def _with_ref(self, params: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """params with a new random kirak_ref in payment_meta (saved on the row), and the ref."""
        ref = self._new_kirak_ref()
        return dict(params, payment_meta={**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref}), ref

    @staticmethod
    def _custom_id(tid: str, ref: str) -> str:
        """custom_id "<row id>:<kirak_ref>" (PayPal allows 127 characters)."""
        return f"{tid}{CUSTOM_ID_SEPARATOR}{ref}"

    @staticmethod
    def _parse_custom_id(custom_id: Any) -> tuple[Optional[str], Optional[str]]:
        """(row id, kirak_ref) from a custom_id, or (None, None). A custom_id holding only
        the row id predates references: (row id, None)."""
        tid_text, _, ref = str(custom_id or "").partition(CUSTOM_ID_SEPARATOR)
        tid = parse_uuid(tid_text)
        if not tid:
            return None, None
        return tid, ref or None

    @staticmethod
    def _order_custom_id(order: dict[str, Any]) -> Optional[str]:
        units = order.get("purchase_units") or [{}]
        return units[0].get("custom_id")

    @staticmethod
    def _first_capture(order: dict[str, Any]) -> dict[str, Any]:
        units = order.get("purchase_units") or [{}]
        captures = (units[0].get("payments") or {}).get("captures") or [{}]
        return captures[0]

    @staticmethod
    def _processor_code(capture: dict[str, Any]) -> Optional[str]:
        return (capture.get("processor_response") or {}).get("response_code")

    @staticmethod
    def _related_order_id(capture: dict[str, Any]) -> Optional[str]:
        return ((capture.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id")

    def _capture_ids(self, capture: dict[str, Any]) -> tuple:
        return (self._related_order_id(capture), capture.get("id"))

    @staticmethod
    def _refunded_capture_id(refund: dict[str, Any]) -> Optional[str]:
        """The capture a refund belongs to, from its rel=up link."""
        for link in refund.get("links") or []:
            href = link.get("href") or ""
            if link.get("rel") == "up" and f"{CAPTURES_PATH}/" in href:
                return href.rstrip("/").rsplit("/", 1)[-1]
        return None

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _paypal_http(
        self, method: str, path: str, *, json: Any = None, content: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None, files: Optional[list] = None,
    ) -> Any:
        """Call a PayPal REST endpoint with the cached bearer token and any extra headers
        (PayPal-Request-Id). Raises like http.request_json."""
        try:
            return await self._send(method, path, json=json, content=content, extra_headers=headers, files=files)
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if e.details.get("status") != HTTP_UNAUTHORIZED:
                raise
        # PayPal can revoke a token before its expires_in; a 401 means the call was
        # not processed, so it is safe to repeat once with a fresh token.
        self.logger.info("[PAYPAL] Access token rejected, fetching a new one")
        self._token = ""
        return await self._send(method, path, json=json, content=content, extra_headers=headers, files=files)

    async def _send(
        self, method: str, path: str, *, json: Any, content: Optional[bytes],
        extra_headers: Optional[dict[str, str]], files: Optional[list] = None,
    ) -> Any:
        headers = {**(extra_headers or {}), "Authorization": f"Bearer {await self._access_token()}"}
        if content is not None:
            headers["Content-Type"] = "application/json"
        extra: dict[str, Any] = {"files": files} if files else {}
        return await http.request_json(
            self._http, method, self.base_url + path, error_code=PAYPAL_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout,
            json=json, content=content, headers=headers, **extra,
        )

    async def _access_token(self) -> str:
        """The OAuth client-credentials token, reused until shortly before it expires."""
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token
        try:
            token = await http.request_json(
                self._http, "POST", self.base_url + OAUTH_TOKEN_PATH, error_code=PAYPAL_CODE,
                timeout=self.gateway_timeout, auth=self._credentials, data={"grant_type": "client_credentials"},
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            raise self._auth_failed(e.details.get("status")) from e
        if not isinstance(token, dict) or not token.get("access_token"):
            raise self._auth_failed(None)
        self._token = token["access_token"]
        self._token_expires_at = time.monotonic() + int(token.get("expires_in") or 0) - TOKEN_EXPIRY_MARGIN_SECONDS
        return self._token

    @staticmethod
    def _auth_failed(status: Optional[int]) -> KirakException:
        # Status only: nothing from the credential exchange goes into error details or logs.
        # Kirak's credentials, not the caller's fault: 502.
        return GatewayError("PAYPAL_AUTH_FAILED", "PayPal OAuth failed", KIND_UNAVAILABLE, details={"status": status})
