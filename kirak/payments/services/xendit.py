# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Xendit payment provider (Invoices).

Every gateway call goes through one seam, _xendit_http (httpx via
core/http.request_json), so tests mock only that. There is no SDK: the official
`xendit-python` package needs Python >= 3.10.

One-time payment (callbacks find the row by the external_id stored on it, within this
instance; it is Kirak's own and is stored before Xendit is called):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex>
                     -- POST /v2/invoices --> invoice id kept in ipn_dump, url = invoice_url
    invoice callback (the invoice object, x-callback-token) -- GET /v2/invoices/{id}
                     (external_id, the stored invoice id, status, currency, amount,
                     metadata)
                     PAID / SETTLED --> claim_completion --> COMPLETED
                     EXPIRED        --> FAILED (an expired invoice cannot be paid)

Refund (recorded only once Xendit reports it succeeded):

    refund_payment -- POST /refunds {invoice_id} (Idempotency-key) --> SUCCEEDED? record
    refund.succeeded -- GET /refunds/{id} + GET /v2/invoices/{invoice_id} --> _record_refund

x-callback-token is a static token, not a signature, so every state change comes from the
re-read object. Callbacks carry no id: a delivery is deduplicated on the sha256 of its
raw body, and every handler is idempotent on the row.

Subscriptions, disputes, saved payment methods and off-session charges are not
supported yet.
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

from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, PaymentProvider
from ..utils.constants import GATEWAY_RETRY

XENDIT_CODE = "XENDIT"
BASE_URL = "https://api.xendit.co"
# One host for both modes: the secret key decides.
ENVIRONMENTS = {"test": "xnd_development_", "live": "xnd_production_"}
INVOICES_PATH = "/v2/invoices"
REFUNDS_PATH = "/refunds"
REFERENCE_PREFIX = "kirak-"
ABSOLUTE_URL_PREFIXES = ("https://", "http://")
CALLBACK_TOKEN_HEADER = "x-callback-token"
IDEMPOTENCY_HEADER = "Idempotency-key"
# Invoice statuses.
PAID_STATUSES = ("PAID", "SETTLED")
EXPIRED = "EXPIRED"
# Refund statuses and events.
REFUND_SUCCEEDED = "SUCCEEDED"
REFUND_SUCCEEDED_EVENT = "refund.succeeded"
REFUND_FAILED_EVENT = "refund.failed"
DEFAULT_REFUND_REASON = "REQUESTED_BY_CUSTOMER"
# Not Xendit event names: result event_types of an invoice callback (which has no name).
INVOICE_EVENT = "invoice"
INVOICE_EXPIRED_EVENT = "invoice.expired"
UNCONFIRMED_EVENT = "invoice.unconfirmed"
REFUND_RECORDED_EVENT = "refund.recorded"
AMOUNT_NOT_REPRESENTABLE = "AMOUNT_NOT_REPRESENTABLE"
HTTP_CONFLICT = 409
HTTP_NOT_FOUND = 404


class XenditProvider(PaymentProvider):
    """
    Xendit (Invoices) implementation of PaymentProvider.

    Config keys: secret_key and callback_token (secrets, from env; callback_token is the
    webhook verification token of the Xendit dashboard, sent back as x-callback-token);
    environment ("test" default, or "live", checked against the key's
    xnd_development_/xnd_production_ prefix); success_url (sent as the invoice's
    success and failure redirect URL when absolute).

    One-time payments and refunds only: subscriptions, disputes, saved payment methods
    and off-session charges are NOT_SUPPORTED (501).
    """

    TYPE_NAME = "xendit"
    SECRET_FIELDS = _specs.XENDIT.secret_fields
    WEBHOOK_SIGNATURE_HEADER = CALLBACK_TOKEN_HEADER
    SUPPORTS_SUBSCRIPTIONS = False
    # Major-unit amounts; IDR must be a whole number at Xendit (ISO 4217 says 2).
    MAJOR_UNITS = True
    CURRENCY_EXPONENTS = {"IDR": 0}
    EVENT_MAP = {
        INVOICE_EVENT: "payment_completed",
        INVOICE_EXPIRED_EVENT: "payment_failed",
        REFUND_RECORDED_EVENT: "refund_completed",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("secret_key", "callback_token")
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
        self._callback_token: str = config["callback_token"]
        self.success_url: str = config.get("success_url", "")
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[XENDIT] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "test", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/balance", timeout=timeout, auth=(self._secret_key, ""))
        if not response.is_success:
            return http_failure(response, "Xendit", resource=False)
        return CheckResult.ok("Xendit accepted the secret key (read the balance)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a Xendit invoice for amount x quantity and return its invoice_url."""
        currency = params["currency"].upper()
        amount = int(params["amount"])
        quantity = int(params.get("quantity", 1))
        # Converted before the row is saved, so an amount Xendit cannot take saves nothing.
        total = self._json_number(self._to_gateway_amount(amount * quantity, currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        # Random, not derived from idempotency_key: another Kirak database on the account
        # could repeat that. Stored before the call, so an invoice always has its row.
        reference = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": reference})
        body: dict[str, Any] = {
            "external_id": reference, "amount": total, "currency": currency,
            "description": params.get("name") or "Payment",
            "metadata": {"kirak_transaction_id": str(db_tid), "kirak_instance": self.instance_name},
        }
        if params.get("payment_email"):
            body["payer_email"] = params["payment_email"]
        # The module default is a relative path, which Xendit cannot redirect to.
        if self.success_url.startswith(ABSOLUTE_URL_PREFIXES):
            body["success_redirect_url"] = self.success_url
            body["failure_redirect_url"] = self.success_url
        try:
            invoice = await self._xendit_http("POST", INVOICES_PATH, json=body)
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
        if not invoice.get("id") or not invoice.get("invoice_url"):
            raise GatewayUnavailable(XENDIT_CODE, "XENDIT returned an invoice without id or url")
        # Kept so a callback is matched to this exact invoice.
        await self.update_unless_settled(db_tid, {"ipn_dump": {"xendit_invoice_id": invoice["id"]}})
        return create_success_response(data={
            "url": invoice["invoice_url"], "reference": reference, "transaction_id": db_tid,
            "invoice_id": invoice["id"],
        })

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read the row's invoice (payment_id = the reference). A confirmed paid invoice
        sets PROCESSING (only the callback completes the row); an expired one FAILED,
        since it can no longer be paid. data["status"] is the row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        invoice_id = (row.get("ipn_dump") or {}).get("xendit_invoice_id")
        invoice = await self._invoice(invoice_id) if invoice_id else None
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference, "invoice_id": invoice_id}
        if invoice is None:
            data["outcome"] = "not_found"
        else:
            data["xendit_status"] = invoice.get("status")
            if invoice.get("status") in PAID_STATUSES and self._confirms(invoice, row, reference):
                await self.update_unless_settled(row["id"], {"payment_status": "processing", "ipn_dump": self._invoice_dump(invoice)})
            elif invoice.get("status") == EXPIRED and self._matches(invoice, row, reference):
                await self.update_unless_settled(row["id"], {"payment_status": "failed", "ipn_dump": self._invoice_dump(invoice)})
            elif invoice.get("status") in PAID_STATUSES:
                data["outcome"] = "not_confirmed"
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a completed payment (payment_id = its reference): in full, or amount
        (minor units of the payment's currency). Recorded now when Xendit answers
        SUCCEEDED, else by the refund.succeeded webhook."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        invoice_id = (row.get("ipn_dump") or {}).get("xendit_invoice_id")
        if row.get("payment_status") not in SETTLED_STATUSES or not invoice_id:
            raise KirakException(
                f"Transaction {reference} is not completed", code="TRANSACTION_NOT_COMPLETED", status_code=HTTP_CONFLICT,
            )
        currency = (row.get("currency") or params.get("currency") or "").upper()
        body: dict[str, Any] = {
            "invoice_id": invoice_id, "currency": currency, "reason": params.get("reason") or DEFAULT_REFUND_REASON,
        }
        if params.get("amount"):
            body["amount"] = self._json_number(self._to_gateway_amount(int(params["amount"]), currency))
        refund = await self._xendit_http(
            "POST", REFUNDS_PATH, json=body,
            headers={IDEMPOTENCY_HEADER: self._refund_idempotency_key(reference, params)},
        )
        status = refund.get("status") or ""
        data: dict[str, Any] = {"refund_id": refund.get("id"), "status": status, "transaction_id": row["id"]}
        if status != REFUND_SUCCEEDED or refund.get("id") is None or not self._is_number(refund.get("amount")):
            self.logger.info(f"[XENDIT] Refund of {reference} is {status!r}; recorded when it succeeds")
            return create_success_response(data=data)
        _, payment_status = await self._apply_refund(row, refund, currency)
        data["payment_status"] = payment_status
        return create_success_response(data=data)

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Check x-callback-token, skip a repeat delivery, then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = self._verify_webhook(payload, params)
        # An invoice callback is the bare invoice object; other webhooks carry "event".
        event_type = str(event.get("event") or "") if "event" in event else INVOICE_EVENT
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = hashlib.sha256(payload).hexdigest()
        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[XENDIT] Duplicate webhook delivery skipped: {event_type}")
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
        """Check x-callback-token against the configured token. It is a static token, not
        a signature over the body, so the body is only a hint: every state change is
        re-read from Xendit."""
        headers = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        supplied = headers.get(CALLBACK_TOKEN_HEADER) or params.get("signature") or ""
        if not supplied:
            self.logger.warning("[XENDIT] Missing x-callback-token header")
            raise KirakException("Missing x-callback-token header", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(self._callback_token.encode("utf-8"), supplied.encode("utf-8")):
            self.logger.warning("[XENDIT] Webhook callback token mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        handlers = {INVOICE_EVENT: self._on_invoice, REFUND_SUCCEEDED_EVENT: self._on_refund}
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[XENDIT] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        data = event if event_type == INVOICE_EVENT else event.get("data")
        try:
            return await handler(data if isinstance(data, dict) else {})
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Xendit retries.
            self.logger.error(f"[XENDIT] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_invoice(self, callback: dict[str, Any]) -> dict[str, Any]:
        """An invoice changed: re-read it. PAID/SETTLED completes the row once, after the
        invoice is confirmed as the row's (external_id, the stored invoice id, currency,
        amount, metadata); EXPIRED fails it (an expired invoice cannot be paid)."""
        reference = callback.get("external_id")
        row = await self._own_transaction(reference)
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            return {**result, "message": "Transaction already settled", "already_processed": True}
        invoice_id = (row.get("ipn_dump") or {}).get("xendit_invoice_id") or callback.get("id")
        if str(callback.get("id")) != str(invoice_id):
            self.logger.warning(f"[XENDIT] Callback for {reference} names invoice {callback.get('id')}, not {invoice_id}")
            return {**result, "message": "Invoice not confirmed by Xendit", "event_type": UNCONFIRMED_EVENT}
        invoice = await self._invoice(str(invoice_id))
        if invoice is None:
            raise RuntimeError(f"Xendit has no invoice {invoice_id} yet")
        status = invoice.get("status")
        if status == EXPIRED and self._matches(invoice, row, reference):
            written = await self.update_unless_settled(row["id"], {
                "payment_status": "failed", "ipn_dump": self._invoice_dump(invoice),
            })
            if not written or row.get("payment_status") == "failed":
                return {**result, "message": "Transaction already failed", "already_processed": True}
            return {**result, "message": "Invoice expired", "event_type": INVOICE_EXPIRED_EVENT, "payment_status": "failed"}
        if status not in PAID_STATUSES:
            return {**result, "message": f"Invoice {status}", "event_type": f"invoice.{str(status).lower()}"}
        if not self._confirms(invoice, row, reference):
            self.logger.warning(f"[XENDIT] Invoice {invoice_id} not confirmed for {reference}")
            return {**result, "message": "Invoice not confirmed by Xendit", "event_type": UNCONFIRMED_EVENT}
        currency = str(invoice["currency"]).upper()
        first = await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": currency, "ipn_dump": self._invoice_dump(invoice),
        })
        # The callback's own type ("invoice") names the completion; every other outcome
        # above sets its own event_type.
        result.update({
            "message": "Payment completed", "payment_status": "completed",
            "amount": self._paid_amount(invoice, currency), "currency": currency,
        })
        if not first:
            result["already_processed"] = True
        return result

    async def _on_refund(self, refund: dict[str, Any]) -> dict[str, Any]:
        """refund.succeeded: re-read the refund and its invoice; recorded for the row
        whose invoice it is (running total, keyed by refund id)."""
        refund_id = refund.get("id")
        if not refund_id:
            return dict(FOREIGN_RESULT)
        current = await self._xendit_http("GET", f"{REFUNDS_PATH}/{refund_id}", allow_not_found=True)
        invoice_id = (current or {}).get("invoice_id")
        if not invoice_id:
            return dict(FOREIGN_RESULT)
        invoice = await self._invoice(str(invoice_id))
        row = await self._own_transaction((invoice or {}).get("external_id"))
        if row is None or str((row.get("ipn_dump") or {}).get("xendit_invoice_id")) != str(invoice_id):
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "refund_id": str(refund_id), "transaction_id": row["id"], "user_id": row.get("user_id"),
        }
        if row.get("payment_status") not in SETTLED_STATUSES:
            raise RuntimeError(f"Refund {refund_id} of {row['transaction_id']} arrived before completion")
        if current.get("status") != REFUND_SUCCEEDED or not self._is_number(current.get("amount")):
            return {**result, "message": f"Refund {current.get('status')}", "event_type": "refund.unconfirmed"}
        currency = str(current.get("currency") or row.get("currency") or "").upper()
        recorded, status = await self._apply_refund(row, current, currency)
        if not recorded:
            return {**result, "message": "Refund already recorded", "already_processed": True}
        return {
            **result, "message": "Refund recorded", "event_type": REFUND_RECORDED_EVENT, "payment_status": status,
            "amount": self._refund_amount(current, currency), "currency": currency,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _own_transaction(self, reference: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a reference, or None. A bare Kirak row id
        (metadata) is never used to find one."""
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": str(reference),
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _invoice(self, invoice_id: str) -> Optional[dict[str, Any]]:
        return await self._xendit_http("GET", f"{INVOICES_PATH}/{invoice_id}", allow_not_found=True)

    def _matches(self, invoice: dict[str, Any], row: dict[str, Any], reference: str) -> bool:
        """Whether an invoice is the row's: same external_id and stored invoice id, and
        Kirak ids in metadata, where present, naming this row and instance."""
        if invoice.get("external_id") != reference:
            return False
        stored = (row.get("ipn_dump") or {}).get("xendit_invoice_id")
        if stored is not None and str(invoice.get("id")) != str(stored):
            return False
        metadata = invoice.get("metadata") if isinstance(invoice.get("metadata"), dict) else {}
        tagged_tid = metadata.get("kirak_transaction_id")
        if tagged_tid is not None and str(tagged_tid) != str(row.get("id")):
            return False
        tagged_instance = metadata.get("kirak_instance")
        return tagged_instance is None or tagged_instance == self.instance_name

    def _confirms(self, invoice: dict[str, Any], row: dict[str, Any], reference: str) -> bool:
        """_matches, plus the row's currency and an amount of at least amount x quantity."""
        if not self._matches(invoice, row, reference):
            return False
        currency = (row.get("currency") or "").upper()
        if str(invoice.get("currency") or "").upper() != currency:
            return False
        paid = self._paid_amount(invoice, currency)
        return paid is not None and paid >= self._charged_total(row)

    def _paid_amount(self, invoice: dict[str, Any], currency: str) -> Optional[int]:
        """The invoice's paid_amount (else amount), major units read via str (never
        float), in minor units; None when missing or finer than the currency allows."""
        value = invoice.get("paid_amount") if self._is_number(invoice.get("paid_amount")) else invoice.get("amount")
        if not self._is_number(value):
            return None
        try:
            return self._from_gateway_amount(str(value), currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[XENDIT] Amount {value} {currency} is off the minor-unit grid")
        return None

    async def _apply_refund(self, row: dict[str, Any], refund: dict[str, Any], currency: str) -> tuple[bool, str]:
        """Record a succeeded refund keyed by its id; see _record_refund_total."""
        return await self._record_refund_total(
            row, str(refund["id"]), self._refund_amount(refund, currency),
            {"refund_gateway_amount": refund.get("amount")},
        )

    def _refund_amount(self, refund: dict[str, Any], currency: str) -> int:
        return self._from_gateway_amount_lenient(str(refund["amount"]), currency)

    @staticmethod
    def _invoice_dump(invoice: dict[str, Any]) -> dict[str, Any]:
        return {
            "xendit_invoice_id": invoice.get("id"), "status": invoice.get("status"),
            "gateway_amount": invoice.get("amount"), "paid_amount": invoice.get("paid_amount"),
            "payment_method": invoice.get("payment_method"), "payment_channel": invoice.get("payment_channel"),
            "payment_id": invoice.get("payment_id"),
        }

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _xendit_http(
        self, method: str, path: str, *, json: Any = None, headers: Optional[dict[str, str]] = None,
        allow_not_found: bool = False,
    ) -> Any:
        """Call a Xendit endpoint (HTTP Basic auth, the secret key as user) and return its
        JSON object. Raises like http.request_json; a 2xx that is not a JSON object is an
        unknown outcome (GatewayUnavailable). allow_not_found: a 404 returns None."""
        try:
            body = await http.request_json(
                self._http, method, self.base_url + path, error_code=XENDIT_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json,
                headers=headers or {}, auth=(self._secret_key, ""),
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if allow_not_found and e.details.get("status") == HTTP_NOT_FOUND:
                return None
            raise
        if not isinstance(body, dict):
            raise GatewayUnavailable(XENDIT_CODE, "XENDIT returned a response that is not an object")
        return body
