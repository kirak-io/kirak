# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Telr payment provider (Hosted Payment Page).

Every gateway call goes through one seam, _telr_http (httpx via
core/http.request_json), so tests mock only that. Telr publishes no Python SDK.

One-time payment (the row holds Kirak's random cart id as transaction_id, stored before
Telr is called; the order ref Telr returns is kept in ipn_dump):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex> (the cart id)
                     -- order.json method "create" --> url = order.url
    verify_payment   -- order.json method "check" (cart id, paid, currency, amount)
                        paid --> claim_completion --> COMPLETED
                        expired / cancelled --> FAILED
    transaction advice (form POST, tran_check = SHA1 of the secret key and the
                        transaction fields) -- a sale runs the same "check"; a refund
                        of the completing transaction is recorded

Telr retries an advice only 3 times, 5 seconds apart, so verify_payment (after the buyer
returns) is the main completion path; the advice is never trusted to complete a row.

refund_payment is NOT_SUPPORTED: refunds go through Telr's Remote API, which is enabled
per account; refunds made in the Telr admin are recorded from their advice.
Subscriptions, disputes, saved payment methods and off-session charges are not supported.
"""

import hashlib
import hmac
import uuid
from typing import Any, Optional
from urllib.parse import parse_qsl

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CHECK_NOT_SUPPORTED, CheckResult

from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, VERIFY_COMPLETION, PaymentProvider
from ..utils.currency import format_major

TELR_CODE = "TELR"
ORDER_URL = "https://secure.telr.com/gateway/order.json"
ENVIRONMENTS = {"test": 1, "live": 0}
REFERENCE_PREFIX = "kirak-"
ABSOLUTE_URL_PREFIXES = ("https://", "http://")
# order.json "check" status: 3 Paid (a sale); -1 Expired and -2 Cancelled end the order.
ORDER_PAID = (3,)
ORDER_PAID_TEXT = "paid"
ORDER_ENDED = (-1, -2)
# Transaction advice: tran_status A (authorised) or H (authorised, on hold) succeeded.
AUTHORISED_STATUSES = ("A", "H")
SALE_TYPES = ("1", "sale")
REFUND_TYPES = ("3", "refund")
ADVICE_EVENT = "transaction_advice"
# The fields tran_check signs, in order, after the secret key.
CHECK_FIELDS = (
    "tran_store", "tran_type", "tran_class", "tran_test", "tran_ref", "tran_prevref", "tran_firstref",
    "tran_currency", "tran_amount", "tran_cartid", "tran_desc", "tran_status", "tran_authcode", "tran_authmessage",
)
# Not Telr events: result event_types that report no neutral event, or map to one. A
# completion keeps the advice's own name (ADVICE_EVENT); every other outcome sets one.
PAYMENT_FAILED_EVENT = "order.ended"
REFUND_RECORDED_EVENT = "refund.recorded"
NOT_PAID_EVENT = "order.not_paid"
DECLINED_EVENT = "advice.declined"
IGNORED_EVENT = "advice.ignored"


class TelrProvider(PaymentProvider):
    """
    Telr (Hosted Payment Page) implementation of PaymentProvider.

    Config keys: store_id (the numeric store id, in kirak.json), auth_key and
    advice_secret (secrets, from env: the store's authentication key, and the secret key
    of the transaction advice settings, which signs tran_check); environment ("test"
    default, sending order.test = 1, or "live"); success_url (required and absolute: the
    return URL of the payment page).

    One-time payments only; refund_payment, subscriptions, disputes, saved payment
    methods and off-session charges are NOT_SUPPORTED (501).
    """

    TYPE_NAME = "telr"
    SECRET_FIELDS = _specs.TELR.secret_fields
    WEBHOOK_SIGNATURE_HEADER = None
    SUPPORTS_SUBSCRIPTIONS = False
    # Major-unit decimal strings with ISO 4217 decimals (KWD, BHD, OMR, JOD have 3).
    MAJOR_UNITS = True
    EVENT_MAP = {
        ADVICE_EVENT: "payment_completed",
        PAYMENT_FAILED_EVENT: "payment_failed",
        REFUND_RECORDED_EVENT: "refund_completed",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("auth_key", "advice_secret")
        environment = config.get("environment", "test")
        if environment not in ENVIRONMENTS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(ENVIRONMENTS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        store_id = str(config.get("store_id") or "")
        if not store_id.isdigit():
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': store_id must be the numeric Telr store id",
                config_key=f"payments.providers.{self.instance_name}.store_id",
            )
        success_url = config.get("success_url", "")
        if not success_url.startswith(ABSOLUTE_URL_PREFIXES):
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': success_url must be an absolute URL (Telr returns the buyer to it)",
                config_key=f"payments.providers.{self.instance_name}.success_url",
            )
        self.environment: str = environment
        self.store_id: str = store_id
        self.success_url: str = success_url
        self._auth_key: str = config["auth_key"]
        self._advice_secret: str = config["advice_secret"]
        self._http = http.client(allowed_hosts=[httpx.URL(ORDER_URL).host])
        self.logger.info("[TELR] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "test", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        # order.json has no call that reads without an order: only creating one proves the key.
        return CheckResult.unverified(CHECK_NOT_SUPPORTED, "Telr has no read-only call to prove the auth key; "
                                                           "only its format and the settings were checked")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Telr payment page order for amount x quantity and return its url (short
        lived: redirect the buyer at once)."""
        currency = params["currency"].upper()
        amount = int(params["amount"])
        total = format_major(self._to_gateway_amount(amount * int(params.get("quantity", 1)), currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        # Random, not derived from idempotency_key: a cart id is unique per store, which
        # another Kirak database on the store could otherwise repeat.
        cart_id = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": cart_id})
        body: dict[str, Any] = {
            "method": "create", "store": int(self.store_id), "authkey": self._auth_key, "framed": 0,
            "order": {
                "cartid": cart_id, "test": ENVIRONMENTS[self.environment], "amount": total, "currency": currency,
                "description": (params.get("name") or "Payment")[:63],
            },
            "return": {"authorised": self.success_url, "declined": self.success_url, "cancelled": self.success_url},
        }
        if params.get("payment_email"):
            body["customer"] = {"email": params["payment_email"]}
        try:
            created = await self._telr_http(body)
            if not isinstance(created.get("error"), dict):
                order = created.get("order") if isinstance(created.get("order"), dict) else {}
                if not order.get("ref") or not order.get("url"):
                    raise GatewayUnavailable(TELR_CODE, "TELR returned an order without ref or url")
        except GatewayUnavailable as e:
            # Outcome unknown, but the buyer never got the checkout: FAILED, not PENDING for good.
            # A paid advice still completes it, as FAILED is not settled.
            await self._fail_initiate(db_tid, e)
            raise
        if isinstance(created.get("error"), dict):
            await self.update_unless_settled(db_tid, {"payment_status": "failed", "ipn_dump": {"error": created["error"]}})
            raise KirakException(
                f"Telr refused the order: {created['error'].get('message')}", code="TELR_ERROR", status_code=400,
                details={"error": created["error"]},
            )
        await self.update_unless_settled(db_tid, {"ipn_dump": {"telr_order_ref": order["ref"]}})
        return create_success_response(data={"url": order["url"], "reference": cart_id, "transaction_id": db_tid})

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Check the row's order (payment_id = the cart id): a paid order of the row's cart
        id, currency and amount completes the row once (payment_completed is not reported
        here: the first sale advice of that transaction reports it); an expired or cancelled one fails it. Call
        this when the buyer returns. data["status"] is the row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        order = await self._check(row)
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference}
        if order is None:
            data["outcome"] = "not_found"
        else:
            data["telr_status"] = (order.get("status") or {}).get("text")
            await self._settle_from_order(row, order, by_verify=True)
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        raise KirakException(
            "Telr refunds need its Remote API (enabled per account); refund in the Telr admin, and its "
            "transaction advice records the refund", code="NOT_SUPPORTED", status_code=501,
        )

    # ------------------------------------------------------------------
    # Webhooks (transaction advice)
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify tran_check, skip a repeat (by tran_ref), then act on the advice."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        advice = self._verify_webhook(payload)
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = f"{advice.get('tran_type')}:{advice.get('tran_ref')}"
        if await self._kirak_event_already_processed(service, event_id):
            return create_success_response(data={
                "message": "Duplicate event, already processed", "event_type": ADVICE_EVENT, "already_processed": True,
            })
        try:
            result = await self._on_advice(advice)
        except Exception as e:
            # A 500 so Telr sends the advice again (3 attempts in all).
            self.logger.error(f"[TELR] transaction advice handling failed: {e}", exc_info=True)
            raise KirakException(
                str(e), code="WEBHOOK_EVENT_PROCESSING_FAILED", status_code=500, details={"event_type": ADVICE_EVENT},
            )
        result.setdefault("event_type", ADVICE_EVENT)
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, ADVICE_EVENT)
        return create_success_response(data=result)

    def _verify_webhook(self, payload: bytes) -> dict[str, str]:
        """The advice is a form POST; tran_check must be the SHA1 hex of
        "<secret>:<tran_store>:...:<tran_authmessage>" (CHECK_FIELDS, missing ones empty),
        compared in constant time. The store must be this instance's."""
        try:
            advice = dict(parse_qsl(payload.decode("utf-8"), keep_blank_values=True))
        except UnicodeDecodeError:
            raise KirakException("Invalid advice payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        supplied = advice.get("tran_check") or ""
        if not supplied:
            raise KirakException("Missing tran_check", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        signed = ":".join([self._advice_secret] + [advice.get(field, "") for field in CHECK_FIELDS])
        # Telr defines tran_check as a SHA-1, so no stronger hash can be used.
        expected = hashlib.sha1(signed.encode("utf-8")).hexdigest()  # nosec B324
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(expected.encode("utf-8"), supplied.lower().encode("utf-8")):
            self.logger.warning("[TELR] Transaction advice tran_check mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        if advice.get("tran_store") != self.store_id:
            raise KirakException("Advice of another store", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        return advice

    async def _on_advice(self, advice: dict[str, str]) -> dict[str, Any]:
        row = await self._own_transaction(advice.get("tran_cartid"))
        if row is None:
            return dict(FOREIGN_RESULT)
        tran_type = str(advice.get("tran_type") or "").lower()
        if advice.get("tran_status") not in AUTHORISED_STATUSES:
            return {
                "success": True, "message": f"Transaction {advice.get('tran_status')}", "transaction_id": row["id"],
                "event_type": DECLINED_EVENT,
            }
        if tran_type in SALE_TYPES:
            order = await self._check(row)
            if order is None:
                raise RuntimeError(f"Telr has no order for {row['transaction_id']} yet")
            return await self._settle_from_order(row, order)
        if tran_type in REFUND_TYPES:
            return await self._record_advice_refund(row, advice)
        return {"success": True, "message": f"Advice {tran_type} ignored", "transaction_id": row["id"], "event_type": IGNORED_EVENT}

    async def _record_advice_refund(self, row: dict[str, Any], advice: dict[str, str]) -> dict[str, Any]:
        """A signed, authorised refund advice of the transaction that completed the row
        (tran_prevref), recorded keyed by its tran_ref with a running total."""
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        completed_by = (row.get("ipn_dump") or {}).get("telr_tran_ref")
        if row.get("payment_status") not in SETTLED_STATUSES or advice.get("tran_prevref") != completed_by:
            return {**result, "message": "Refund of another transaction", "already_processed": True}
        currency = (advice.get("tran_currency") or row.get("currency") or "").upper()
        amount = self._from_gateway_amount(advice.get("tran_amount") or "0", currency)
        recorded, status = await self._record_refund_total(row, advice["tran_ref"], amount, {})
        if not recorded:
            return {**result, "message": "Refund already recorded", "already_processed": True}
        return {**result, "message": "Refund recorded", "event_type": REFUND_RECORDED_EVENT, "payment_status": status,
                "amount": amount, "currency": currency}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _settle_from_order(self, row: dict[str, Any], order: dict[str, Any], by_verify: bool = False) -> dict[str, Any]:
        """Complete the row once from a paid order, or fail it from an ended one. From an
        advice, an order not paid yet raises so Telr sends the advice again, and a row
        verify_payment completed reports payment_completed once."""
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            transaction = order.get("transaction") if isinstance(order.get("transaction"), dict) else {}
            completed_by_this = (row.get("ipn_dump") or {}).get("telr_tran_ref") == transaction.get("ref")
            if not by_verify and completed_by_this and await self._report_verify_completion(row):
                return self._completed_result(result, order)
            return {**result, "message": "Transaction already settled", "already_processed": True}
        status = order.get("status") or {}
        code = status.get("code")
        if code in ORDER_ENDED:
            written = await self.update_unless_settled(row["id"], {"payment_status": "failed", "ipn_dump": self._dump(row, order)})
            if not written or row.get("payment_status") == "failed":
                return {**result, "message": "Transaction already failed", "already_processed": True}
            return {**result, "message": f"Order {status.get('text')}", "event_type": PAYMENT_FAILED_EVENT, "payment_status": "failed"}
        if not by_verify and not self._paid(order):
            # The advice says authorised, but the check does not show it paid yet.
            raise RuntimeError(f"Order of {row['transaction_id']} is {status.get('text')!r}, not paid yet")
        if not self._confirms(order, row):
            return {**result, "message": f"Order {status.get('text')}", "event_type": NOT_PAID_EVENT}
        dump = self._dump(row, order)
        if by_verify:
            dump["completed_by"] = VERIFY_COMPLETION
        first = await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": str(order["currency"]).upper(), "ipn_dump": dump,
        })
        result = self._completed_result(result, order)
        if not first:
            result["already_processed"] = True
        return result

    def _completed_result(self, result: dict[str, Any], order: dict[str, Any]) -> dict[str, Any]:
        # The advice keeps its own type (ADVICE_EVENT), which reports payment_completed.
        currency = str(order["currency"]).upper()
        return {
            **result, "message": "Payment completed", "payment_status": "completed",
            "amount": self._from_gateway_amount(str(order["amount"]), currency), "currency": currency,
        }

    @staticmethod
    def _paid(order: dict[str, Any]) -> bool:
        status = order.get("status") or {}
        return status.get("code") in ORDER_PAID or str(status.get("text") or "").lower() == ORDER_PAID_TEXT

    def _confirms(self, order: dict[str, Any], row: dict[str, Any]) -> bool:
        """A paid order of the row's cart id, in the row's currency, for at least amount x
        quantity, whose transaction was authorised."""
        transaction = order.get("transaction") if isinstance(order.get("transaction"), dict) else {}
        if not self._paid(order) or order.get("cartid") != row.get("transaction_id") or transaction.get("status") not in AUTHORISED_STATUSES:
            return False
        currency = (row.get("currency") or "").upper()
        if str(order.get("currency") or "").upper() != currency or order.get("amount") in (None, ""):
            return False
        try:
            paid_amount = self._from_gateway_amount(str(order["amount"]), currency)
        except KirakException:
            return False
        return paid_amount >= self._charged_total(row)

    async def _check(self, row: dict[str, Any]) -> Optional[dict[str, Any]]:
        """order.json "check" of the row's stored order ref; None when there is none."""
        order_ref = (row.get("ipn_dump") or {}).get("telr_order_ref")
        if not order_ref:
            return None
        checked = await self._telr_http({"method": "check", "store": int(self.store_id), "authkey": self._auth_key, "order": {"ref": order_ref}})
        if isinstance(checked.get("error"), dict):
            return None
        order = checked.get("order")
        if not isinstance(order, dict):
            raise GatewayUnavailable(TELR_CODE, "TELR returned a check without an order")
        return order

    async def _own_transaction(self, cart_id: Optional[str]) -> Optional[dict[str, Any]]:
        if not cart_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": str(cart_id),
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    @staticmethod
    def _dump(row: dict[str, Any], order: dict[str, Any]) -> dict[str, Any]:
        transaction = order.get("transaction") if isinstance(order.get("transaction"), dict) else {}
        return {
            "telr_order_ref": order.get("ref") or (row.get("ipn_dump") or {}).get("telr_order_ref"),
            "telr_tran_ref": transaction.get("ref"), "status": (order.get("status") or {}).get("text"),
            "gateway_amount": order.get("amount"),
        }

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _telr_http(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST to order.json and return its JSON object (a refusal comes back as a 200
        with an "error" object, left to the caller). Raises like http.request_json; a 2xx
        that is not a JSON object is an unknown outcome."""
        response = await http.request_json(self._http, "POST", ORDER_URL, error_code=TELR_CODE, timeout=self.gateway_timeout, json=body)
        if not isinstance(response, dict):
            raise GatewayUnavailable(TELR_CODE, "TELR returned a response that is not an object")
        return response
