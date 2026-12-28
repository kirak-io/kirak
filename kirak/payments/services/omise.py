# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Omise (Opn Payments) payment provider (Links).

Every gateway call goes through one seam, _omise_http (httpx via
core/http.request_json), so tests mock only that. The official `omise` package keeps
the API key in module-global state (omise.api_secret), so two Omise instances in one
process would share one key; it is not used.

One-time payment (webhooks find the row by the link id stored on it as transaction_id,
within this instance; the link's URL reaches the buyer only after it is stored):

    initiate_payment -- row PENDING -- POST /links (single use)
                     --> transaction_id = the link id, url = payment_uri
    charge.complete -- GET /charges/{id} (its link, status, paid, currency, amount)
                    successful --> claim_completion --> COMPLETED
                    failed     --> row stays PENDING (the link can be paid again)
    verify_payment  -- GET /links/{id} and its charges (Omise does not guarantee
                       webhook retries, so this is the fallback)

Refunds: POST /charges/{id}/refunds, recorded at once; refund.create re-reads it.
Disputes are read-only (GET /disputes/{id}).

Webhooks are verified by Omise-Signature (hex HMAC-SHA256 of "<timestamp>.<raw body>"
with the base64-decoded webhook secret; two comma-separated signatures during a secret
rotation) when a webhook secret is configured, else by reading the event back
(GET /events/{id}). Deliveries are deduplicated on the event id.

Subscriptions, saved payment methods and off-session charges are not supported yet.
"""

import base64
import binascii
import hashlib
import hmac
import json
from typing import Any, Optional

import httpx

from kirak.catalog.specs import payments as _specs
from kirak.core import http
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayUnavailable
from kirak.core.provider_check import CheckResult, http_failure, http_get

from ..utils.constants import DISPUTE_NEEDS_RESPONSE, DISPUTE_UNDER_REVIEW
from ..providers.base import FOREIGN_RESULT, SETTLED_STATUSES, VERIFY_COMPLETION, PaymentProvider
from ..providers.capabilities import SupportsDisputeRead
from ..utils.constants import GATEWAY_RETRY

OMISE_CODE = "OMISE"
BASE_URL = "https://api.omise.co"
# One host for both modes: the secret key decides.
ENVIRONMENTS = {"test": "skey_test_", "live": "skey_"}
LINKS_PATH = "/links"
CHARGES_PATH = "/charges"
DISPUTES_PATH = "/disputes"
EVENTS_PATH = "/events"
SIGNATURE_HEADER = "omise-signature"
TIMESTAMP_HEADER = "omise-signature-timestamp"
CHARGE_SUCCESSFUL = "successful"
CHARGE_COMPLETE_EVENT = "charge.complete"
REFUND_CREATE_EVENT = "refund.create"
DISPUTE_CREATE_EVENT = "dispute.create"
DISPUTE_EVENTS = (DISPUTE_CREATE_EVENT, "dispute.update", "dispute.accept", "dispute.close")
# Not Omise events: result event_types that report no neutral event, or map to one.
UNCONFIRMED_EVENT = "charge.unconfirmed"
FAILED_ATTEMPT_EVENT = "charge.failed_attempt"
REFUND_RECORDED_EVENT = "refund.recorded"
DISPUTE_UPDATED_EVENT = "dispute.updated"
HTTP_CONFLICT = 409
HTTP_NOT_FOUND = 404
PATH_ID_CHARS = "_-"


class OmiseProvider(PaymentProvider, SupportsDisputeRead):
    """
    Omise (Opn Payments, Links) implementation of PaymentProvider.

    Config keys: secret_key (secret, from env), webhook_secret (secret, optional: the
    base64 webhook secret of the dashboard; without it each webhook is verified by
    reading its event back); environment ("test" default, or "live", checked against the
    key's skey_test_ prefix).

    One-time payments, refunds and reading disputes; subscriptions, dispute evidence,
    saved payment methods and off-session charges are NOT_SUPPORTED (501).
    """

    TYPE_NAME = "omise"
    # The refund API takes no idempotency key: refund_payment replays a retry locally
    # and refuses one whose first call's outcome is unknown.
    REFUND_IDEMPOTENT_AT_GATEWAY = False
    SECRET_FIELDS = _specs.OMISE.secret_fields
    WEBHOOK_SIGNATURE_HEADER = SIGNATURE_HEADER
    SUPPORTS_SUBSCRIPTIONS = False
    # Minor units with ISO 4217 exponents (satang; JPY has none).
    MAJOR_UNITS = False
    DISPUTE_STATUS_MAP = {"OPEN": DISPUTE_NEEDS_RESPONSE, "PENDING": DISPUTE_UNDER_REVIEW}
    EVENT_MAP = {
        CHARGE_COMPLETE_EVENT: "payment_completed",
        REFUND_RECORDED_EVENT: "refund_completed",
        DISPUTE_CREATE_EVENT: "dispute_created",
        DISPUTE_UPDATED_EVENT: "dispute_updated",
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
        key = config["secret_key"]
        is_test_key = key.startswith(ENVIRONMENTS["test"])
        if (environment == "test") != is_test_key or not key.startswith(ENVIRONMENTS["live"]):
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': environment '{environment}' does not match the secret key",
                config_key=f"payments.providers.{self.instance_name}.environment",
            )
        self._webhook_key: Optional[bytes] = None
        if config.get("webhook_secret"):
            try:
                self._webhook_key = base64.b64decode(config["webhook_secret"], validate=True)
            except (binascii.Error, ValueError):
                raise ConfigurationError(
                    f"Payment provider '{self.instance_name}': webhook_secret must be the base64 secret Omise shows",
                    config_key=f"payments.providers.{self.instance_name}.webhook_secret",
                )
        self.environment: str = environment
        self.base_url: str = BASE_URL
        self._secret_key: str = key
        self._http = http.client(allowed_hosts=[httpx.URL(self.base_url).host])
        self.logger.info("[OMISE] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return self._mode_result(self.environment == "test", f"environment '{self.environment}'")

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        response = await http_get(f"{self.base_url}/account", timeout=timeout, auth=(self._secret_key, ""))
        if not response.is_success:
            return http_failure(response, "Omise", resource=False)
        return CheckResult.ok("Omise accepted the secret key (read the account)")

    # ------------------------------------------------------------------
    # PaymentProvider interface
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create a single-use Omise link for amount x quantity and return its payment_uri."""
        currency = params["currency"].upper()
        amount = int(params["amount"])
        total = int(self._to_gateway_amount(amount * int(params.get("quantity", 1)), currency))
        db_tid = await self._save_pending_transaction(params, amount, currency)
        body = {
            "amount": total, "currency": currency.lower(), "title": params.get("name") or "Payment",
            "description": params.get("description") or params.get("name") or "Payment", "multiple": False,
        }
        try:
            link = await self._omise_http("POST", LINKS_PATH, json=body)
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
        if not link.get("id") or not link.get("payment_uri"):
            raise GatewayUnavailable(OMISE_CODE, "OMISE returned a link without id or payment_uri")
        # Omise-generated and unique, stored before the buyer can pay: charges carry it.
        await self._kirak_update("transactions", where={"id": db_tid}, data={"transaction_id": link["id"]})
        return create_success_response(data={"url": link["payment_uri"], "reference": link["id"], "transaction_id": db_tid})

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read the link's charges (payment_id = the link id). Since Omise does not
        guarantee webhook retries, a confirmed successful charge found here completes the
        row: call this after the buyer returns. No event is reported here; the first
        charge.complete for that charge reports payment_completed. data["status"] is the
        row's status after this call."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        data: dict[str, Any] = {"transaction_id": row["id"], "reference": reference}
        charge = await self._successful_charge(row)
        if charge is None:
            data["outcome"] = "not_paid"
        else:
            data["charge_id"] = charge.get("id")
            await self._complete(row, charge, completed_by=VERIFY_COMPLETION)
        data["status"] = (await self._kirak_fetch("transactions", {"id": row["id"]}, 1))[0]["payment_status"]
        return create_success_response(data=data)

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a completed payment (payment_id = the link id): in full, or amount
        (minor units). Omise refunds at once, so the refund is recorded now."""
        reference = self._required_param(params, "payment_id")
        row = await self._own_transaction(reference)
        if row is None:
            raise KirakException(f"No transaction for {reference}", code="TRANSACTION_NOT_FOUND", status_code=404)
        charge_id = (row.get("ipn_dump") or {}).get("omise_charge_id")
        if row.get("payment_status") not in SETTLED_STATUSES or not charge_id:
            raise KirakException(f"Transaction {reference} is not completed", code="TRANSACTION_NOT_COMPLETED", status_code=HTTP_CONFLICT)
        currency = (row.get("currency") or "").upper()
        amount = int(params["amount"]) if params.get("amount") else self._charged_total(row)
        body = {"amount": int(self._to_gateway_amount(amount, currency)), "metadata": {"kirak_instance": self.instance_name}}
        refund = await self._omise_http("POST", f"{CHARGES_PATH}/{charge_id}/refunds", json=body)
        data: dict[str, Any] = {"refund_id": refund.get("id"), "status": refund.get("status"), "transaction_id": row["id"]}
        if refund.get("id") is None or not isinstance(refund.get("amount"), int):
            self.logger.warning(f"[OMISE] Refund of {reference} answered without id or amount; not recorded")
            return create_success_response(data=data)
        _, payment_status = await self._apply_refund(row, refund, currency)
        data["payment_status"] = payment_status
        return create_success_response(data=data)

    async def get_dispute(self, params: dict[str, Any]) -> dict[str, Any]:
        dispute_id = self._required_param(params, "dispute_id")
        if not self._is_path_id(dispute_id):
            raise KirakException("dispute_id must be an Omise dispute id", code="INVALID_DISPUTE_ID", status_code=400)
        dispute = await self._omise_http("GET", f"{DISPUTES_PATH}/{dispute_id}")
        return create_success_response(data={"dispute_id": dispute.get("id"), "status": dispute.get("status"), "dispute": dispute})

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify the delivery, skip a repeat (by event id), then dispatch."""
        payload = params.get("payload", b"")
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        event = await self._verify_webhook(payload, params)
        event_type = str(event.get("key") or "")
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        event_id = str(event.get("id") or "")
        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[OMISE] Duplicate webhook delivery skipped: {event_type}")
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

    async def _verify_webhook(self, payload: bytes, params: dict[str, Any]) -> dict[str, Any]:
        """With a webhook secret: Omise-Signature must hold the hex HMAC-SHA256 of
        "<Omise-Signature-Timestamp>.<raw body>" (any of its comma-separated values, two
        during a secret rotation). No time window: replay protection is optional in
        Omise's docs, and repeats are deduplicated. Without a secret: the event must be
        readable from Omise (GET /events/{id}) with the same key and object id."""
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            event = None
        if self._webhook_key is None:
            if not isinstance(event, dict) or not self._is_path_id(event.get("id")):
                raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
            stored = await self._omise_http("GET", f"{EVENTS_PATH}/{event['id']}", allow_not_found=True)
            if stored is None or stored.get("key") != event.get("key") or self._object_id(stored) != self._object_id(event):
                raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
            return stored
        headers = {name.lower(): value for name, value in (params.get("headers") or {}).items()}
        signatures = headers.get(SIGNATURE_HEADER) or params.get("signature") or ""
        timestamp = headers.get(TIMESTAMP_HEADER) or ""
        if not signatures or not timestamp:
            self.logger.warning("[OMISE] Missing Omise-Signature or Omise-Signature-Timestamp header")
            raise KirakException("Missing webhook signature", code="MISSING_WEBHOOK_SIGNATURE", status_code=400)
        expected = hmac.new(self._webhook_key, timestamp.encode("utf-8") + b"." + payload, hashlib.sha256).hexdigest().encode("utf-8")
        # Compared as bytes: compare_digest rejects non-ASCII str with TypeError.
        if not any(hmac.compare_digest(expected, s.strip().encode("utf-8")) for s in signatures.split(",")):
            self.logger.warning("[OMISE] Webhook signature mismatch")
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        if not isinstance(event, dict):
            raise KirakException("Invalid JSON payload", code="INVALID_JSON_PAYLOAD", status_code=400)
        return event

    async def _dispatch_event(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        if event_type == CHARGE_COMPLETE_EVENT:
            handler = self._on_charge_complete
        elif event_type == REFUND_CREATE_EVENT:
            handler = self._on_refund
        elif event_type in DISPUTE_EVENTS:
            handler = self._on_dispute
        else:
            self.logger.info(f"[OMISE] No handler for event: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        try:
            return await handler(data, event_type)
        except Exception as e:
            self.logger.error(f"[OMISE] {event_type} handling failed: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_charge_complete(self, charge: dict[str, Any], event_type: str) -> dict[str, Any]:
        """A charge finished: re-read it; the row of its link completes once for a
        successful, paid charge in the row's currency for amount x quantity. A failed
        attempt keeps the row PENDING (the link can be paid again)."""
        if not self._is_path_id(charge.get("id")):
            return dict(FOREIGN_RESULT)
        current = await self._omise_http("GET", f"{CHARGES_PATH}/{charge['id']}", allow_not_found=True)
        if current is None:
            raise RuntimeError(f"Omise has no charge {charge['id']} yet")
        row = await self._own_transaction(current.get("link"))
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {"success": True, "transaction_id": row["id"], "user_id": row.get("user_id")}
        if row.get("payment_status") in SETTLED_STATUSES:
            completed_by_this = (row.get("ipn_dump") or {}).get("omise_charge_id") == current.get("id")
            if completed_by_this and await self._report_verify_completion(row):
                return self._completed_result(result, current)
            return {**result, "message": "Transaction already settled", "already_processed": True}
        if current.get("status") != CHARGE_SUCCESSFUL:
            self.logger.info(f"[OMISE] Charge {current.get('id')} of {row['transaction_id']} is {current.get('status')}")
            return {**result, "message": f"Charge {current.get('status')}", "event_type": FAILED_ATTEMPT_EVENT}
        if not self._confirms(current, row):
            self.logger.warning(f"[OMISE] Charge {current.get('id')} not confirmed for {row['transaction_id']}")
            return {**result, "message": "Charge not confirmed by Omise", "event_type": UNCONFIRMED_EVENT}
        first = await self._complete(row, current)
        result = self._completed_result(result, current)
        if not first:
            result["already_processed"] = True
        return result

    def _completed_result(self, result: dict[str, Any], charge: dict[str, Any]) -> dict[str, Any]:
        # The event keeps its own type (charge.complete), which reports payment_completed.
        currency = str(charge["currency"]).upper()
        return {
            **result, "message": "Payment completed", "payment_status": "completed",
            "amount": self._from_gateway_amount(charge["amount"], currency), "currency": currency,
        }

    async def _on_refund(self, refund: dict[str, Any], event_type: str) -> dict[str, Any]:
        """refund.create: re-read the refund of its charge and record it on the row that
        charge completed."""
        charge_id, refund_id = refund.get("charge"), refund.get("id")
        if not self._is_path_id(charge_id) or not self._is_path_id(refund_id):
            return dict(FOREIGN_RESULT)
        row = await self._charge_row(charge_id)
        if row is None:
            return dict(FOREIGN_RESULT)
        current = await self._omise_http("GET", f"{CHARGES_PATH}/{charge_id}/refunds/{refund_id}")
        result: dict[str, Any] = {"success": True, "refund_id": str(refund_id), "transaction_id": row["id"], "user_id": row.get("user_id")}
        if not isinstance(current.get("amount"), int):
            return {**result, "message": "Refund not confirmed by Omise", "event_type": "refund.unconfirmed"}
        currency = (row.get("currency") or "").upper()
        recorded, status = await self._apply_refund(row, current, currency)
        if not recorded:
            return {**result, "message": "Refund already recorded", "already_processed": True}
        return {
            **result, "message": "Refund recorded", "event_type": REFUND_RECORDED_EVENT, "payment_status": status,
            "amount": self._from_gateway_amount(current["amount"], currency), "currency": currency,
        }

    async def _on_dispute(self, dispute: dict[str, Any], event_type: str) -> dict[str, Any]:
        """A dispute.* event: re-read the dispute and report it for the row its charge
        completed; the row is not changed. Disputes are answered in the Omise dashboard."""
        if not self._is_path_id(dispute.get("id")):
            return dict(FOREIGN_RESULT)
        current = await self._omise_http("GET", f"{DISPUTES_PATH}/{dispute['id']}")
        charge_id = current.get("charge")
        row = await self._charge_row(charge_id) if self._is_path_id(charge_id) else None
        if row is None:
            return dict(FOREIGN_RESULT)
        result: dict[str, Any] = {
            "success": True, "message": "Dispute reported",
            "event_type": DISPUTE_CREATE_EVENT if event_type == DISPUTE_CREATE_EVENT else DISPUTE_UPDATED_EVENT,
            "dispute_id": current.get("id"), "dispute_status": current.get("status"), "transaction_id": row["id"],
            "user_id": row.get("user_id"),
        }
        currency = str(current.get("currency") or row.get("currency") or "").upper()
        if isinstance(current.get("amount"), int) and currency:
            result.update({"amount": self._from_gateway_amount(current["amount"], currency), "currency": currency})
        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _complete(self, row: dict[str, Any], charge: dict[str, Any], completed_by: Optional[str] = None) -> bool:
        dump = {
            "omise_link_id": row.get("transaction_id"), "omise_charge_id": charge.get("id"),
            "status": charge.get("status"), "gateway_amount": charge.get("amount"),
        }
        if completed_by:
            dump["completed_by"] = completed_by
        return await self.claim_completion(row["id"], {
            "payment_status": "completed", "currency": str(charge["currency"]).upper(), "ipn_dump": dump,
        })

    async def _own_transaction(self, link_id: Optional[str]) -> Optional[dict[str, Any]]:
        """This instance's row holding a link id, or None."""
        if not link_id:
            return None
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": str(link_id),
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    async def _charge_row(self, charge_id: str) -> Optional[dict[str, Any]]:
        """The row a charge completed: the row of the charge's link, holding that charge id."""
        charge = await self._omise_http("GET", f"{CHARGES_PATH}/{charge_id}", allow_not_found=True)
        row = await self._own_transaction((charge or {}).get("link"))
        if row is None or (row.get("ipn_dump") or {}).get("omise_charge_id") != charge_id:
            return None
        return row

    async def _successful_charge(self, row: dict[str, Any]) -> Optional[dict[str, Any]]:
        """A confirmed successful charge of the row's link, or None."""
        link = await self._omise_http("GET", f"{LINKS_PATH}/{row['transaction_id']}", allow_not_found=True)
        charges = ((link or {}).get("charges") or {}).get("data") if isinstance((link or {}).get("charges"), dict) else None
        for listed in charges or []:
            if not isinstance(listed, dict) or listed.get("status") != CHARGE_SUCCESSFUL or not self._is_path_id(listed.get("id")):
                continue
            charge = await self._omise_http("GET", f"{CHARGES_PATH}/{listed['id']}")
            if charge.get("link") == row["transaction_id"] and charge.get("status") == CHARGE_SUCCESSFUL and self._confirms(charge, row):
                return charge
        return None

    def _confirms(self, charge: dict[str, Any], row: dict[str, Any]) -> bool:
        """Whether a charge is the row's paid payment: its link, paid, the row's currency
        and an amount of at least amount x quantity."""
        if charge.get("link") != row.get("transaction_id") or charge.get("paid") is not True:
            return False
        currency = (row.get("currency") or "").upper()
        if str(charge.get("currency") or "").upper() != currency or not isinstance(charge.get("amount"), int):
            return False
        return self._from_gateway_amount(charge["amount"], currency) >= self._charged_total(row)

    async def _apply_refund(self, row: dict[str, Any], refund: dict[str, Any], currency: str) -> tuple[bool, str]:
        return await self._record_refund_total(
            row, str(refund["id"]), self._from_gateway_amount(refund["amount"], currency), {},
        )

    @staticmethod
    def _object_id(event: dict[str, Any]) -> Any:
        data = event.get("data")
        return data.get("id") if isinstance(data, dict) else None

    @staticmethod
    def _is_path_id(value: Any) -> bool:
        """An Omise id safe to put in a path (letters, digits, '_' and '-')."""
        text = str(value or "")
        return bool(text) and all(c.isascii() and (c.isalnum() or c in PATH_ID_CHARS) for c in text)

    # ------------------------------------------------------------------
    # Gateway seam (httpx)
    # ------------------------------------------------------------------

    async def _omise_http(
        self, method: str, path: str, *, json: Any = None, allow_not_found: bool = False,
    ) -> Any:
        """Call an Omise endpoint (HTTP Basic auth, the secret key as user) and return its
        JSON object. Raises like http.request_json; a 2xx that is not a JSON object is an
        unknown outcome. allow_not_found: a 404 returns None."""
        try:
            body = await http.request_json(
                self._http, method, self.base_url + path, error_code=OMISE_CODE, **GATEWAY_RETRY, timeout=self.gateway_timeout, json=json,
                auth=(self._secret_key, ""),
            )
        except GatewayUnavailable:
            raise
        except KirakException as e:
            if allow_not_found and e.details.get("status") == HTTP_NOT_FOUND:
                return None
            raise
        if not isinstance(body, dict):
            raise GatewayUnavailable(OMISE_CODE, "OMISE returned a response that is not an object")
        return body
