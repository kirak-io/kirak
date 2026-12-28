# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Airwallex payment provider (Payment Links).

Every gateway call goes through one seam, _airwallex_http (httpx via
core/http.request_json), so tests mock only that. Airwallex publishes no Python SDK
(its official server SDK is Node.js). Calls carry a bearer token from
POST /api/v1/authentication/login, cached per instance until shortly before it expires
and fetched again once on a 401.

One-time payment (webhooks find the row by the link's reference, within this instance;
it is Kirak's own and is stored before Airwallex is called):

    initiate_payment -- row PENDING, transaction_id = kirak-<32 hex>
                     -- POST /api/v1/pa/payment_links/create (reference, metadata)
                     --> link id kept in ipn_dump, url = link url
    payment_link.paid -- GET /api/v1/pa/payment_links/{id} (reference, status PAID,
                         stored link id) -- GET /api/v1/pa/payment_intents/{latest
                         successful intent} (SUCCEEDED, currency, amount)
                     --> claim_completion --> COMPLETED

Refund (recorded once Airwallex accepts it):

    refund_payment -- POST /api/v1/pa/refunds/create (request_id, payment_intent_id,
                      metadata naming the reference) --> ACCEPTED/SETTLED? record
    refund.accepted / refund.settled -- GET /api/v1/pa/refunds/{id} --> _record_refund

Disputes are read-only (GET /api/v1/pa/payment_disputes/{id}).

Webhooks are signed: x-signature = hex HMAC-SHA256 of x-timestamp + raw body with the
notification URL's secret. They are deduplicated on the event id.

Subscriptions, saved payment methods and off-session charges are not supported yet.
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_request

from ..utils.constants import DISPUTE_LOST, DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import REFUND_SUCCEEDED
from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, PaymentProvider
from ..providers.capabilities import SupportsDisputeRead
from ..utils.constants import GATEWAY_RETRY

AIRWALLEX_CODE = "AIRWALLEX"
BASE_URLS = {"sandbox": "https://api-demo.airwallex.com", "production": "https://api.airwallex.com"}
LOGIN_PATH = "/api/v1/authentication/login"
LINKS_PATH = "/api/v1/pa/payment_links"
INTENTS_PATH = "/api/v1/pa/payment_intents"
REFUNDS_PATH = "/api/v1/pa/refunds"
DISPUTES_PATH = "/api/v1/pa/payment_disputes"
REFERENCE_PREFIX = "kirak-"
SIGNATURE_HEADER = "x-signature"
TIMESTAMP_HEADER = "x-timestamp"
# A token is fetched again this long before Airwallex's expires_at.
TOKEN_MARGIN = timedelta(minutes=2)
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
LINK_PAID = "PAID"
INTENT_SUCCEEDED = "SUCCEEDED"
REFUND_RECORDED_STATUSES = ("ACCEPTED", "SETTLED")
REFUND_FAILED = "FAILED"
LINK_PAID_EVENT = "payment_link.paid"
REFUND_EVENTS = ("refund.accepted", "refund.settled")
REFUND_FAILED_EVENT = "refund.failed"
# Airwallex's error code for a request_id it has seen: the first call went through.
DUPLICATE_REQUEST = "duplicate_request"
DISPUTE_CREATED_EVENT = "payment_dispute.requires_response"
DISPUTE_PREFIX = "payment_dispute."
# Not Airwallex events: result event_types that report no neutral event, or map to one.
UNCONFIRMED_EVENT = "payment_link.unconfirmed"
REFUND_RECORDED_EVENT = "refund.recorded"
DISPUTE_UPDATED_EVENT = "payment_dispute.updated"
AMOUNT_NOT_REPRESENTABLE = "AMOUNT_NOT_REPRESENTABLE"


class AirwallexProvider(PaymentProvider, SupportsDisputeRead):
    """
    Airwallex (Payment Links) implementation of PaymentProvider.

    Config keys: client_id, api_key and webhook_secret (secrets, from env; webhook_secret
    is the secret of the webhook notification URL); environment ("sandbox" default, the
    demo host, or "production").

    One-time payments, refunds and reading disputes; subscriptions, dispute evidence,
    saved payment methods and off-session charges are NOT_SUPPORTED (501).
    """

    TYPE_NAME = "airwallex"
    SECRET_FIELDS = _specs.AIRWALLEX.secret_fields
    WEBHOOK_SIGNATURE_HEADER = SIGNATURE_HEADER
    SUPPORTS_SUBSCRIPTIONS = False
    # Major-unit amounts with ISO 4217 decimals.
    MAJOR_UNITS = True
    REFUND_STATUS_MAP = {"ACCEPTED": REFUND_SUCCEEDED, "SETTLED": REFUND_SUCCEEDED}
    DISPUTE_STATUS_MAP = {
        "REQUIRES_RESPONSE": DISPUTE_NEEDS_RESPONSE,
        "CHALLENGED": DISPUTE_UNDER_REVIEW,
        "ACCEPTED": DISPUTE_LOST,
        "EXPIRED": DISPUTE_LOST,
    }
    EVENT_MAP = {
        LINK_PAID_EVENT: "payment_completed",
        REFUND_RECORDED_EVENT: "refund_completed",
        REFUND_FAILED_EVENT: "refund_failed",
        DISPUTE_CREATED_EVENT: "dispute_created",
        DISPUTE_UPDATED_EVENT: "dispute_updated",
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("client_id", "api_key", "webhook_secret")
        environment = config.get("environment", "sandbox")
        if environment not in BASE_URLS:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment must be one of "
                f"{', '.join(BASE_URLS)}, got '{environment}'",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self.environment: str = environment
        self.base_url: str = BASE_URLS[environment]
        self._client_id: str = config["client_id"]
        self._api_key: str = config["api_key"]
        self._webhook_secret: str = config["webhook_secret"]
        self._token: Optional[str] = None
        self._token_expires: Optional[datetime] = None
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[AIRWALLEX] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "sandbox", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Logs in for a token, which proves client_id and api_key for this environment."""
        response = await http_request("POST", self.base_url + LOGIN_PATH, timeout=timeout,
                                      headers={"x-client-id": self._client_id, "x-api-key": self._api_key})
        if not response.is_success:
            return http_failure(response, "Airwallex", resource=False)
        return CheckResult.ok("Airwallex accepted the client id and API key")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a single-use Airwallex payment link for amount x quantity and return its url."""
        currency = params["currency"].upper()
        amount = int(params["amount"])
        quantity = int(params.get("quantity", 1))
        total = self._json_number(self._to_gateway_amount(amount * quantity, currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        # Random, not derived from idempotency_key: another Kirak database on the account
        # could repeat that. Stored before the call, so a link always has its row.
        reference = f"{REFERENCE_PREFIX}{uuid.uuid4().hex}"
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": reference})
        body = {
            "title": params.get("name") or "Payment", "reusable": False, "amount": total, "currency": currency,
            "reference": reference,
            "metadata": {"kirak_transaction_id": str(db_tid), "kirak_instance": self.instance_name, "kirak_reference": reference},
        }
        try:
            link = await self._airwallex_http("POST", f"{LINKS_PATH}/create", json=body)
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
        if not link.get("id") or not link.get("url"):
            raise GatewayUnavailable(AIRWALLEX_CODE, "AIRWALLEX returned a payment link without id or url")
        # Kept so a webhook is matched to this exact link.
        await self.update_unless_settled(db_tid, {"ipn_dump": {"airwallex_link_id": link["id"]}})
        return create_success_response(data={
            "url": link["url"], "reference": reference, "transaction_id": db_tid, "payment_link_id": link["id"],
        })

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read the row's link and its latest successful payment intent (payment_id = the
        reference). A confirmed payment sets PROCESSING; only the webhook completes the
        row. data["status"] is the row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference}
        intent = await self._paid_intent(row, reference)
        if intent is not None:
            data["payment_intent_id"] = intent.get("id")
            await self.update_unless_settled(row["id"], {"payment_status": "processing", "ipn_dump": self._dump(row, intent)})
        else:
            data["outcome"] = "not_paid"
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a completed payment (payment_id = its reference): in full, or amount
        (minor units). Recorded now when Airwallex answers ACCEPTED or SETTLED, else by
        the refund.accepted webhook."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        intent_id = (row.get("ipn_dump") or {}).get("airwallex_payment_intent_id")
        if row.get("payment_status") not in SETTLED_STATUSES or not intent_id:
            raise KirakException(
                f"Transaction {reference} is not completed", code="TRANSACTION_NOT_COMPLETED", status_code=HTTP_CONFLICT,
            )
        currency = (row.get("currency") or params.get("currency") or "").upper()
        body: dict[str, Any] = {
            "request_id": self._refund_idempotency_key(reference, params), "payment_intent_id": intent_id,
            "metadata": {"kirak_reference": reference, "kirak_instance": self.instance_name},
        }
        if params.get("amount"):
            body["amount"] = self._json_number(self._to_gateway_amount(int(params["amount"]), currency))
        if params.get("reason"):
            body["reason"] = params["reason"]
        try:
            refund = await self._airwallex_http("POST", f"{REFUNDS_PATH}/create", json=body)
        except KirakException as e:
            # A retry with the same request_id: the first call did refund (its answer was
            # lost), so that refund is the answer, not a failure.
            if self._error_code_of(e) != DUPLICATE_REQUEST:
                raise
            refund = await self._refund_by_request(intent_id, body["request_id"])
            if refund is None:
                raise
        status = refund.get("status") or ""
        data: dict[str, Any] = {"refund_id": refund.get("id"), "status": status, "transaction_id": row["id"]}
        if status not in REFUND_RECORDED_STATUSES or refund.get("id") is None or not self._is_number(refund.get("amount")):
            self.logger.info(f"[AIRWALLEX] Refund of {reference} is {status!r}; recorded when accepted")
            return create_success_response(data=data)
        _, payment_status = await self._apply_refund(row, refund, currency)
        data["payment_status"] = payment_status
        return create_success_response(data=data)

    async def _refund_by_request(self, intent_id: str, request_id: str) -> Optional[dict[str, Any]]:
        """The refund of a payment intent that a request_id created, or None."""
        listed = await self._airwallex_http("GET", f"{REFUNDS_PATH}?payment_intent_id={intent_id}")
        for item in (listed or {}).get("items") or []:
            if isinstance(item, dict) and item.get("request_id") == request_id:
                return item
        return None

    @staticmethod
    def _error_code_of(error: KirakException) -> Optional[str]:
        """The code of an Airwallex error body ({"code", "message"})."""
        body = (error.details or {}).get("body")
        return body.get("code") if isinstance(body, dict) else None

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        dispute_id = self._required_param(params, "dispute_id")
        if not self._is_path_id(dispute_id):
            raise KirakException("dispute_id must be an Airwallex dispute id", code="INVALID_DISPUTE_ID", status_code=400)
        dispute = await self._airwallex_http("GET", f"{DISPUTES_PATH}/{dispute_id}")
        return create_success_response(data={"dispute_id": dispute.get("id"), "status": dispute.get("status"), "dispute": dispute})

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify x-signature, skip a repeat delivery (by event id), then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = self._verify_webhook(payload, params)
        event_type = str(event.get("name") or "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = str(event.get("id") or "") or hashlib.sha256(payload).hexdigest()
        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[AIRWALLEX] Duplicate webhook delivery skipped: {event_type}")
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
        """x-signature must be the hex HMAC-SHA256 of x-timestamp (milliseconds, as sent)
        followed by the raw body, with the webhook secret. No time window: Airwallex does
        not document whether a retry is signed again; repeats are deduplicated."""
        headers = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        signature = headers.get(SIGNATURE_HEADER) or params.get("signature") or ""
        timestamp = headers.get(TIMESTAMP_HEADER) or ""
        if not signature or not timestamp:
            self.logger.warning("[AIRWALLEX] Missing x-signature or x-timestamp header")
            raise KirakException("Missing webhook signature", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        expected = hmac.new(self._webhook_secret.encode("utf-8"), timestamp.encode("utf-8") + payload, hashlib.sha256).hexdigest()
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
            self.logger.warning("[AIRWALLEX] Webhook signature mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        if event_type == LINK_PAID_EVENT:
            handler = self._on_link_paid
        elif event_type in REFUND_EVENTS:
            handler = self._on_refund
        elif event_type == REFUND_FAILED_EVENT:
            handler = self._on_refund_failed
        elif event_type.startswith(DISPUTE_PREFIX):
            handler = self._on_dispute
        else:
            self.logger.info(f"[AIRWALLEX] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        obj = (event.get("data") or {}).get("object") if isinstance(event.get("data"), dict) else None
        try:
            return await handler(obj if isinstance(obj, dict) else {}, event_type)
        except Exception as e:
            # Reported as a failure so handle_webhook answers 500 and Airwallex retries.
            self.logger.error(f"[AIRWALLEX] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_link_paid(self, link: dict[str, Any], event_type: str) -> dict[str, Any]:
        """A payment link was paid: re-read the link and its latest successful payment
        intent; the row completes once for a SUCCEEDED intent in the row's currency for at
        least amount x quantity."""
        reference = link.get("reference")
        row = await self._own_transaction(reference)
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            return {**result, "message": "Transaction already settled", "already_processed": True}
        stored = (row.get("ipn_dump") or {}).get("airwallex_link_id")
        if stored is not None and str(link.get("id")) != str(stored):
            self.logger.warning(f"[AIRWALLEX] payment_link.paid for {reference} names link {link.get('id')}")
            return {**result, "message": "Payment not confirmed by Airwallex", "event_type": UNCONFIRMED_EVENT}
        # No stored id when the create call's answer was lost: the event's link is used,
        # and re-read, so only a link carrying this row's random reference counts.
        intent = await self._paid_intent(row, reference, link_id=stored or link.get("id"))
        if intent is None:
            raise RuntimeError(f"Payment link of {reference} is not paid at Airwallex yet")
        currency = str(intent["currency"]).upper()
        first = await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": currency, "ipn_dump": self._dump(row, intent, link.get("id")),
        })
        result.update({
            "message": "Payment completed", "payment_status": "completed",
            "amount": self._paid_amount(intent, currency), "currency": currency,
        })
        if not first:
            result["already_processed"] = True
        return result

    async def _on_refund(self, refund: dict[str, Any], event_type: str) -> dict[str, Any]:
        """refund.accepted / refund.settled: re-read the refund; recorded for the row whose
        payment intent it refunds, found through the refund's metadata (refunds made in
        the Airwallex web app carry none and are not recorded)."""
        refund_id = refund.get("id")
        found = await self._refund_and_row(refund_id)
        if found is None:
            return dict(FOREIGN_RESULT)
        current, row = found
        result: dict[str, Any] = {"success": True, "refund_id": str(refund_id), "transaction_id": row["id"], "user_id": row.get("user_id")}
        if current.get("status") not in REFUND_RECORDED_STATUSES or not self._is_number(current.get("amount")):
            return {**result, "message": f"Refund {current.get('status')}", "event_type": "refund.unconfirmed"}
        currency = str(current.get("currency") or row.get("currency") or "").upper()
        recorded, status = await self._apply_refund(row, current, currency)
        if not recorded:
            return {**result, "message": "Refund already recorded", "already_processed": True}
        return {
            **result, "message": "Refund recorded", "event_type": REFUND_RECORDED_EVENT, "payment_status": status,
            "amount": self._refund_amount(current, currency), "currency": currency,
        }

    async def _refund_and_row(self, refund_id: Any) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
        """(the refund re-read, the row whose payment intent it refunds), found through the
        refund's metadata, or None (refunds made in the Airwallex web app carry none)."""
        if not refund_id or not self._is_path_id(refund_id):
            return None
        current = await self._airwallex_http("GET", f"{REFUNDS_PATH}/{refund_id}")
        metadata = current.get("metadata") if isinstance(current.get("metadata"), dict) else {}
        if metadata.get("kirak_instance") not in (None, self.instance_name):
            return None
        row = await self._own_transaction(metadata.get("kirak_reference"))
        if row is None or str(current.get("payment_intent_id")) != str((row.get("ipn_dump") or {}).get("airwallex_payment_intent_id")):
            return None
        return current, row

    async def _on_refund_failed(self, refund: dict[str, Any], event_type: str) -> dict[str, Any]:
        """refund.failed: a refund Kirak answered as accepted did not happen. The row is
        unchanged; the refund stops counting as in flight and the app is told."""
        refund_id = refund.get("id")
        found = await self._refund_and_row(refund_id)
        if found is None:
            return dict(FOREIGN_RESULT)
        current, row = found
        await self._fail_refund_request(str(refund_id))
        self.logger.warning(f"[AIRWALLEX] Refund {refund_id} of transaction {row['id']} failed")
        return {
            "success": True, "message": "Refund failed", "event_type": REFUND_FAILED_EVENT, "refund_id": str(refund_id),
            "transaction_id": row["id"], "user_id": row.get("user_id"),
            "amount": self._refund_amount(current, str(current.get("currency") or row.get("currency") or "").upper())
            if self._is_number(current.get("amount")) else None,
        }

    async def _on_dispute(self, dispute: dict[str, Any], event_type: str) -> dict[str, Any]:
        """A payment_dispute.* event: re-read the dispute and its payment intent, and
        report it for the row that intent completed (matched through the intent's
        metadata or merchant_order_id naming the reference). The row is not changed;
        disputes are answered in the Airwallex web app."""
        dispute_id = dispute.get("id")
        if not dispute_id or not self._is_path_id(dispute_id):
            return dict(FOREIGN_RESULT)
        current = await self._airwallex_http("GET", f"{DISPUTES_PATH}/{dispute_id}")
        intent_id = current.get("payment_intent_id")
        row = await self._intent_row(intent_id) if intent_id else None
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "message": "Dispute reported",
            "event_type": DISPUTE_CREATED_EVENT if event_type == DISPUTE_CREATED_EVENT else DISPUTE_UPDATED_EVENT,
            "dispute_id": current.get("id"), "dispute_status": current.get("status"), "transaction_id": row["id"],
            "user_id": row.get("user_id"), "gateway_amount": current.get("amount"),
        }
        currency = str(current.get("currency") or "").upper()
        amount = self._paid_amount(current, currency) if currency else None
        if amount is not None:
            result.update({"amount": amount, "currency": currency})
        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _own_transaction(self, reference: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a reference, or None. A bare Kirak row id is never
        used to find one."""
        if not reference:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": str(reference),
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _intent_row(self, intent_id: str) -> Optional[dict[str, Any]]:
        """The row a payment intent completed, through the intent's metadata or
        merchant_order_id naming the reference, confirmed by the stored intent id."""
        if not self._is_path_id(intent_id):
            return None
        intent = await self._airwallex_http("GET", f"{INTENTS_PATH}/{intent_id}", allow_not_found=True)
        if intent is None:
            return None
        metadata = intent.get("metadata") if isinstance(intent.get("metadata"), dict) else {}
        reference = metadata.get("kirak_reference") or intent.get("merchant_order_id")
        row = await self._own_transaction(reference)
        if row is None or str((row.get("ipn_dump") or {}).get("airwallex_payment_intent_id")) != str(intent_id):
            return None
        return row

    async def _paid_intent(
        self, row: dict[str, Any], reference: str, link_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """The row's link (link_id, else the stored one) re-read, and its latest
        successful payment intent when the link carries the row's reference, is PAID, and
        the intent SUCCEEDED in the row's currency for at least amount x quantity; None
        otherwise."""
        link_id = link_id or (row.get("ipn_dump") or {}).get("airwallex_link_id")
        if not link_id or not self._is_path_id(link_id):
            return None
        link = await self._airwallex_http("GET", f"{LINKS_PATH}/{link_id}", allow_not_found=True)
        if link is None or link.get("reference") != reference or str(link.get("status")).upper() != LINK_PAID:
            return None
        metadata = link.get("metadata") if isinstance(link.get("metadata"), dict) else {}
        if metadata.get("kirak_transaction_id") not in (None, str(row["id"])):
            return None
        if metadata.get("kirak_instance") not in (None, self.instance_name):
            return None
        intent_id = link.get("latest_successful_payment_intent_id")
        if not intent_id or not self._is_path_id(intent_id):
            return None
        intent = await self._airwallex_http("GET", f"{INTENTS_PATH}/{intent_id}", allow_not_found=True)
        if intent is None or intent.get("status") != INTENT_SUCCEEDED:
            return None
        currency = (row.get("currency") or "").upper()
        if str(intent.get("currency") or "").upper() != currency:
            return None
        paid = self._paid_amount(intent, currency)
        return intent if paid is not None and paid >= self._charged_total(row) else None

    def _paid_amount(self, obj: dict[str, Any], currency: str) -> Optional[int]:
        value = obj.get("captured_amount") if self._is_number(obj.get("captured_amount")) else obj.get("amount")
        if not self._is_number(value):
            return None
        try:
            return self._from_gateway_amount(str(value), currency)
        except KirakException as e:
            if e.code != AMOUNT_NOT_REPRESENTABLE:
                raise
        self.logger.warning(f"[AIRWALLEX] Amount {value} {currency} is off the minor-unit grid")
        return None

    async def _apply_refund(self, row: dict[str, Any], refund: dict[str, Any], currency: str) -> tuple[bool, str]:
        return await self._record_refund_total(
            row, str(refund["id"]), self._refund_amount(refund, currency),
            {"refund_gateway_amount": refund.get("amount")},
        )

    def _refund_amount(self, refund: dict[str, Any], currency: str) -> int:
        return self._from_gateway_amount_lenient(str(refund["amount"]), currency)

    @staticmethod
    def _dump(row: dict[str, Any], intent: dict[str, Any], link_id: Optional[str] = None) -> dict[str, Any]:
        return {
            "airwallex_link_id": link_id or (row.get("ipn_dump") or {}).get("airwallex_link_id"),
            "airwallex_payment_intent_id": intent.get("id"), "status": intent.get("status"),
            "gateway_amount": intent.get("amount"), "captured_amount": intent.get("captured_amount"),
        }

    @staticmethod
    def _is_path_id(value: Any) -> bool:
        """An Airwallex id safe to put in a path (letters, digits, '_' and '-')."""
        text = str(value or "")
        return bool(text) and all(c.isascii() and (c.isalnum() or c in "_-") for c in text)

    # ------------------------------------------------------------------
    # Gateway seam (httpx) and token
    # ------------------------------------------------------------------

    async def _access_token(self, force: bool = False) -> str:
        """A bearer token, cached until TOKEN_MARGIN before Airwallex's expires_at."""
        now = datetime.now(timezone.utc)
        if not force and self._token and self._token_expires and now < self._token_expires - TOKEN_MARGIN:
            return self._token
        body = await http.request_json(
            self._http, "POST", self.base_url + LOGIN_PATH, error_code=AIRWALLEX_CODE, timeout=self.gateway_timeout,
            headers={"x-client-id": self._client_id, "x-api-key": self._api_key},
        )
        token = body.get("token") if isinstance(body, dict) else None
        if not token:
            raise GatewayUnavailable(AIRWALLEX_CODE, "AIRWALLEX login returned no token")
        expires = self._parse_rfc3339(body.get("expires_at"), "expires_at")
        self._token, self._token_expires = token, expires or now + timedelta(minutes=30)
        return token

    async def _airwallex_http(
        self, method: str, path: str, *, json: Any = None, allow_not_found: bool = False,
    ) -> Any:
        """Call an Airwallex endpoint with the bearer token and return its JSON object. A
        401 drops the token and retries once with a new one. Raises like
        http.request_json; a 2xx that is not a JSON object is an unknown outcome.
        allow_not_found: a 404 returns None."""
        for attempt in (0, 1):
            token = await self._access_token(force=attempt == 1)
            try:
                body = await http.request_json(
                    self._http, method, self.base_url + path, error_code=AIRWALLEX_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except GatewayUnavailable:
                raise
            except KirakException as e:
                status = e.details.get("status")
                if status == HTTP_UNAUTHORIZED and attempt == 0:
                    self._token = None
                    continue
                if allow_not_found and status == HTTP_NOT_FOUND:
                    return None
                raise
            if not isinstance(body, dict):
                raise GatewayUnavailable(AIRWALLEX_CODE, "AIRWALLEX returned a response that is not an object")
            return body
        raise GatewayUnavailable(AIRWALLEX_CODE, "AIRWALLEX rejected the access token twice")
