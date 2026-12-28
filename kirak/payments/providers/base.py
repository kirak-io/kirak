# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Base class for payment providers."""

import hashlib
import logging
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import (
    DEFAULT_TIMEOUT_SECONDS, KIND_REJECTED, KIND_UNAVAILABLE, KIND_UNEXPECTED, GatewayError,
)
from kirak.core.provider_check import ProviderCheckMixin
from kirak.core.providers import TimedProviderMixin

from ..utils.constants import (
    DISPUTE_STATUSES, IDEMPOTENT_REPLAY, OFF_SESSION_TYPE, SUBSCRIPTION_INCOMPLETE, SUBSCRIPTION_STATUSES,
)
from ..utils.currency import ISO_EXPONENTS, AmountInput, from_gateway, to_gateway

# A payment whose gateway reports a different amount or currency than the row expected:
# money moved, but the app must decide (refund or accept); see _amount_mismatch.
AMOUNT_MISMATCH = "amount_mismatch"
# result["event_type"] of a mismatch; the webhook operation reports it as this event.
AMOUNT_MISMATCH_EVENT_TYPE = "kirak.payment_amount_mismatch"
PAYMENT_AMOUNT_MISMATCH_EVENT = "payment_amount_mismatch"

# A transaction in one of these states has already been paid; a later "completed"
# notification for it is a repeat and must not run the completed hook again.
SETTLED_STATUSES: Tuple[str, ...] = ("completed", "refunded", "partially_refunded", AMOUNT_MISMATCH)

REFUNDED = "refunded"
PARTIALLY_REFUNDED = "partially_refunded"
# payments_refunds.status. SUCCEEDED: a refund a webhook (or a gateway read) recorded.
# The rest are refund_payment request rows: PENDING while the gateway call runs,
# REQUESTED once the gateway accepted it (until its webhook records it), FAILED when the
# gateway refused it, UNKNOWN when the call's outcome is unknown, MERGED once the
# refund is recorded by its own row.
REFUND_SUCCEEDED = "succeeded"
REFUND_PENDING = "pending"
REFUND_REQUESTED = "requested"
REFUND_FAILED = "failed"
REFUND_UNKNOWN = "unknown"
REFUND_MERGED = "merged"
REFUND_COUNTED: Tuple[str, ...] = (REFUND_SUCCEEDED,)
# refund_payment's "status": SUCCEEDED (the refund went through), REQUESTED (accepted, not done yet)
# or FAILED; a gateway status no provider maps is REQUESTED.
# Keyed by the gateway status as _status_key spells it (upper case)
REFUND_RESULT_STATUSES: Dict[str, str] = {"SUCCEEDED": REFUND_SUCCEEDED, "FAILED": REFUND_FAILED}
REFUND_IN_FLIGHT: Tuple[str, ...] = (REFUND_PENDING, REFUND_REQUESTED)
MAX_REFUNDS_PER_PAYMENT = 500
# _sync_refund_summary: one write, then one re-read and rewrite if a refund landed between.
SUMMARY_WRITES = 2

SUBSCRIPTIONS_MODEL = "subscriptions"

# Transport failures of an SDK-based gateway call: requests' errors subclass OSError
# (httpx calls go through core/http.request_json, which raises GatewayError itself).
NETWORK_ERRORS: Tuple[type, ...] = (OSError, TimeoutError)

# Decimals assumed for a major-unit amount whose currency Kirak does not know (the
# ISO 4217 default); see _from_gateway_amount_lenient.
BEST_EFFORT_EXPONENT = 2

# Hex digits of a derived refund idempotency key ("kirak-" + 40 = 46 characters).
REFUND_KEY_HEX = 40
# Hex digits of a _gateway_idempotency_key ("kirak-" + 32 = 38 characters): Square
# allows at most 45 on some endpoints.
GATEWAY_KEY_HEX = 32

# ipn_dump["completed_by"] of a row verify_payment completed; see _report_verify_completion.
VERIFY_COMPLETION = "verify_payment"

# payment_meta key (and gateway metadata key) of a row's random reference; see
# _matches_kirak_ref.
KIRAK_REF_KEY = "kirak_ref"

# A webhook for an object this instance did not create: acknowledged, never acted on,
# and marked already_processed so no neutral event reaches after_webhook. Copy it
# (dict(FOREIGN_RESULT)) before returning it.
FOREIGN_RESULT: Dict[str, Any] = {
    "success": True, "message": "Not a transaction of this instance", "already_processed": True,
}


class PaymentProvider(TimedProviderMixin, ProviderCheckMixin, ABC):
    """
    Abstract base class for all payment providers.

    Providers receive the Payments module instance and must route all domain
    data operations (transactions, subscriptions, merchant_accounts) through
    the Kirak CRUD engine via the _kirak_* helpers below so that hooks
    registered on those models fire correctly.

    Class attributes a provider declares:
        TYPE_NAME:                the "type" string used in kirak.json.
        SECRET_FIELDS:            config fields read from env vars, never from kirak.json.
                                  Field F on instance "main" is read from
                                  KIRAK_PAYMENT_MAIN_F.
        EVENT_MAP:                gateway event type -> neutral event name (a leading
                                  "after_" is accepted and dropped). Payments reports it
                                  to after_webhook hooks as result["data"]["event"].
        WEBHOOK_SIGNATURE_HEADER: request header carrying the webhook signature.
        SUBSCRIPTION_STATUS_MAP:  gateway subscription status (upper case, "-" as "_") ->
                                  Kirak's (SUBSCRIPTION_STATUSES), for the names that differ.
                                  Every subscriptions row written goes through it.
        REFUND_STATUS_MAP:        gateway refund status -> SUCCEEDED or FAILED (others are REQUESTED).
        DISPUTE_STATUS_MAP:       gateway dispute status -> Kirak's (DISPUTE_STATUSES), for the
                                  names that differ.
        MAJOR_UNITS, CURRENCY_EXPONENTS:
                                  how this provider's gateway represents money, relative to
                                  Kirak's ISO 4217 minor units (see utils/currency.py and
                                  _to_gateway_amount/_from_gateway_amount below).

    Webhooks are delivered at least once, so a completed payment can be reported
    more than once. Mark the transaction completed with claim_completion(); when
    it returns False the payment was already processed, and the provider should
    add "already_processed": True to its webhook result. Payments then reports
    event = None for that delivery (after_webhook still fires).
    """

    TYPE_NAME: str = ""
    SECRET_FIELDS: Tuple[str, ...] = ()
    EVENT_MAP: Dict[str, str] = {}
    SUBSCRIPTION_STATUS_MAP: Dict[str, str] = {}
    REFUND_STATUS_MAP: Dict[str, str] = {}
    DISPUTE_STATUS_MAP: Dict[str, str] = {}
    WEBHOOK_SIGNATURE_HEADER: Optional[str] = None

    # Amount conversion (F1c): identity by default (major_units=False, no overrides) --
    # correct for a gateway that already uses ISO 4217 minor-unit integers.
    MAJOR_UNITS: bool = False
    CURRENCY_EXPONENTS: Dict[str, int] = {}

    # Whether initiate_payment supports type="subscription". False for a provider
    # whose checkout cannot start a subscription (e.g. Stripe Connect, payment-mode only);
    # initiate_payment then raises NOT_SUPPORTED (501) rather than mis-starting one.
    SUPPORTS_SUBSCRIPTIONS: bool = True

    # Whether the gateway's refund call takes an idempotency key (from
    # _refund_idempotency_key / _gateway_idempotency_key). When it does, refund_payment
    # may retry a call whose outcome was unknown with the same key; when it does not,
    # such a retry is refused instead of risking a second refund.
    REFUND_IDEMPOTENT_AT_GATEWAY: bool = True

    def __init__(self, config: Dict[str, Any], payments: Any = None):
        self.config = config
        self.payments = payments

    @property
    def instance_name(self) -> str:
        """The kirak.json instance name; falls back to the type when built directly."""
        return self.config.get("name") or self.TYPE_NAME

    @property
    def gateway_timeout(self) -> float:
        """Seconds one gateway call may take: the instance's "timeout" in kirak.json,
        else DEFAULT_TIMEOUT_SECONDS."""
        return float(self.config.get("timeout") or DEFAULT_TIMEOUT_SECONDS)

    # ------------------------------------------------------------------
    # Gateway errors
    # ------------------------------------------------------------------

    # Exception types this provider's SDK raises for a failed gateway call (beyond
    # NETWORK_ERRORS); a provider overrides _gateway_error_kind to classify them.
    GATEWAY_FAILURES: Tuple[type, ...] = ()

    def _gateway_error_kind(self, error: Exception) -> str:
        """KIND_REJECTED when the gateway refused the caller's input, KIND_UNAVAILABLE
        when it failed or refused Kirak's credentials. Default: the HTTP status on the
        error (http_status / status_code), 400-499 except 401 / 403 / 408 / 429 being a
        rejection; no status is a failure."""
        status = getattr(error, "http_status", None) or getattr(error, "status_code", None)
        if isinstance(status, int) and 400 <= status < 500 and status not in (401, 403, 408, 429):
            return KIND_REJECTED
        return KIND_UNAVAILABLE

    def _gateway_error_reason(self, error: Exception) -> Optional[str]:
        """The gateway's short user-facing reason for a rejection, when it gives one."""
        return None

    def _gateway_error(self, code: str, error: Exception) -> KirakException:
        """The exception to raise for a failed gateway call: a GatewayError of this
        provider's code, classified by _gateway_error_kind, the raw text logged. A
        KirakException passes through, and an error that is not a gateway failure at
        all (a bug) becomes KIND_UNEXPECTED (500), still without its text."""
        if isinstance(error, KirakException):
            return error
        label = f"[{self.TYPE_NAME.upper()}:{self.instance_name}]"
        if not isinstance(error, NETWORK_ERRORS + self.GATEWAY_FAILURES):
            self.logger.error(f"{label} {code}: unexpected error: {error}", exc_info=error)
            return GatewayError(code, str(error), KIND_UNEXPECTED)
        kind = self._gateway_error_kind(error)
        self.logger.error(f"{label} {code} ({kind}): {error}")
        reason = self._gateway_error_reason(error) if kind == KIND_REJECTED else None
        return GatewayError(code, str(error), kind, reason=reason)

    def _require(self, *fields: str) -> None:
        """Fail early when a required config field (usually a secret) is missing."""
        missing = [f for f in fields if not self.config.get(f)]
        if missing:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}' is missing: {', '.join(missing)}. "
                f"Secrets are read from KIRAK_PAYMENT_{self.instance_name.upper()}_<FIELD>.",
                config_key=f"payments.providers.{self.instance_name}",
            )

    @property
    def logger(self) -> logging.Logger:
        """Logger from the payments module."""
        return self.payments.logger if self.payments else logging.getLogger(self.__class__.__name__)

    @property
    def _crud(self) -> Any:
        """The CRUD engine, for utils/method_store; None when built without a module."""
        return self.payments._kirak if self.payments else None

    # ------------------------------------------------------------------
    # Amount conversion -- gateway edge only, both directions (F1c)
    # ------------------------------------------------------------------

    def _to_gateway_amount(self, amount_minor: int, currency: str) -> Decimal:
        """Kirak's integer ISO minor units -> what this provider's gateway expects,
        using its own MAJOR_UNITS/CURRENCY_EXPONENTS class attributes.
        """
        return to_gateway(amount_minor, currency, major_units=self.MAJOR_UNITS, overrides=self.CURRENCY_EXPONENTS)

    def _from_gateway_amount(self, value: AmountInput, currency: str) -> int:
        """The exact inverse of _to_gateway_amount."""
        return from_gateway(value, currency, major_units=self.MAJOR_UNITS, overrides=self.CURRENCY_EXPONENTS)

    def _from_gateway_amount_lenient(self, value: Any, currency: Optional[str]) -> Any:
        """_from_gateway_amount for webhook read-backs of money that already moved.

        With no currency, or one not in ISO 4217 (e.g. a row made before its code was
        withdrawn), the amount is read best-effort instead of failing the webhook, which
        the gateway would redeliver forever: unconverted for a minor-unit gateway, and
        assuming 2 decimals for a MAJOR_UNITS one, so callers can always do integer
        arithmetic on it. Outgoing amounts keep the strict conversion.
        """
        if value is None:
            return None
        if currency in ISO_EXPONENTS:
            return self._from_gateway_amount(value, currency)
        if currency:
            self.logger.warning(
                f"[{self.TYPE_NAME.upper()}] Unknown currency {currency}: amount {value!r} read best-effort"
            )
        amount = Decimal(str(value))
        if self.MAJOR_UNITS:
            amount = amount.scaleb(BEST_EFFORT_EXPONENT)
        return int(amount.quantize(Decimal(1)))

    @staticmethod
    def _charged_total(row: Dict[str, Any]) -> int:
        """What a transaction row charged: amount is the unit amount, so amount x quantity."""
        return int(row.get("amount") or 0) * int(row.get("quantity") or 1)

    # ------------------------------------------------------------------
    # CRUD engine helpers -- use these instead of execute_query/execute_insert
    # ------------------------------------------------------------------

    async def _kirak_create(self, model: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Insert a record via the CRUD engine (fires after_create hooks)."""
        if model == SUBSCRIPTIONS_MODEL and "status" in data:
            data = {**data, "status": self._subscription_status(data["status"]) or SUBSCRIPTION_INCOMPLETE}
        with as_system():
            return await self.payments._kirak.create(model, data)

    async def _kirak_update(self, model: str, where: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
        """Update records via the CRUD engine (fires after_update hooks)."""
        if model == SUBSCRIPTIONS_MODEL:
            where, data = self._subscription_where(where), self._subscription_data(data)
        with as_system():
            return await self.payments._kirak.update(model, where, data)

    def _subscription_status(self, status: Any) -> Optional[str]:
        """A gateway's (or this provider's own) subscription status as Kirak's, or None when it
        maps to none: an app reads the same status whatever the provider."""
        if not status:
            return None
        key = self._status_key(status)
        mapped = self.SUBSCRIPTION_STATUS_MAP.get(key, key.lower())
        if mapped in SUBSCRIPTION_STATUSES:
            return mapped
        self.logger.warning("[%s] subscription status %r has no Kirak status; not stored", self.TYPE_NAME, status)
        return None

    @staticmethod
    def _status_key(status: Any) -> str:
        return str(status).upper().replace("-", "_").replace(" ", "_")

    def _refund_status(self, status: Any) -> str:
        """A gateway's refund status as refund_payment reports it: SUCCEEDED, REQUESTED or FAILED."""
        key = self._status_key(status or "")
        return {**REFUND_RESULT_STATUSES, **self.REFUND_STATUS_MAP}.get(key, REFUND_REQUESTED)

    def _dispute_status(self, status: Any) -> Optional[str]:
        """A gateway's dispute status as Kirak's (DISPUTE_STATUSES), or None when it maps to none."""
        if not status:
            return None
        key = self._status_key(status)
        mapped = self.DISPUTE_STATUS_MAP.get(key, key.lower())
        if mapped in DISPUTE_STATUSES:
            return mapped
        self.logger.warning("[%s] dispute status %r has no Kirak status", self.TYPE_NAME, status)
        return None

    def _subscription_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """An unknown status leaves the row's status as it is, rather than store a status apps do not know."""
        if "status" not in data:
            return data
        status = self._subscription_status(data["status"])
        if status is None:
            return {key: value for key, value in data.items() if key != "status"}
        return {**data, "status": status}

    def _subscription_where(self, where: Dict[str, Any]) -> Dict[str, Any]:
        if "status" in where:
            where = {**where, "status": self._subscription_status(where["status"]) or where["status"]}
        for key in ("status__in", "status__not_in"):
            if key in where:
                where = {**where, key: [self._subscription_status(s) or s for s in where[key]]}
        return where

    async def _set_cancel_at_period_end(self, subscription_id: str, value: bool) -> None:
        """Record on the subscriptions row whether a cancel is scheduled for the period end, as soon
        as Kirak schedules or undoes one (the provider's webhook writes the same later)."""
        await self._kirak_update("subscriptions", where={
            "subscription_id": subscription_id, "payment_service": self.instance_name,
        }, data={"cancel_at_period_end": value})

    @staticmethod
    def _subscription_ended(subscription_id: str) -> KirakException:
        return KirakException(
            f"Subscription {subscription_id} has ended and cannot be resumed; start a new one.",
            code="SUBSCRIPTION_ENDED", status_code=409,
        )

    def _resumed(self, subscription_id: str, status: Any, undid: List[str]) -> Dict[str, Any]:
        """resume_subscription's answer: what it undid, "pause" and / or "scheduled_cancel"
        (empty when the subscription was already renewing normally)."""
        return create_success_response(data={
            "subscription_id": subscription_id, "status": self._subscription_status(status), "undid": undid,
        })

    async def _kirak_fetch(self, model: str, where: Dict[str, Any], limit: int, **options: Any) -> List[Dict[str, Any]]:
        """Fetch records via the CRUD engine. Returns the data list directly."""
        with as_system():
            result = await self.payments._kirak.fetch(model, where, limit=limit, **options)
        return result.get("data") or []

    # ------------------------------------------------------------------
    # Webhook event dedup -- guards against at-least-once gateway redelivery
    # ------------------------------------------------------------------

    async def _kirak_event_already_processed(self, service: str, event_id: str) -> bool:
        """Return True if this gateway event ID was already processed."""
        if not event_id:
            return False
        rows = await self._kirak_fetch("webhook_events", {"event_key": f"{service}:{event_id}"}, 1)
        return bool(rows)

    async def _kirak_mark_event_processed(self, service: str, event_id: str, event_type: str = "") -> None:
        """Record a gateway event ID as processed. Call only after successful dispatch."""
        if not event_id:
            return
        try:
            await self._kirak_create("webhook_events", {
                "event_key": f"{service}:{event_id}",
                "payment_service": service,
                "event_type": event_type,
            })
        except Exception as e:
            # A unique-constraint race between two concurrent redeliveries of the same
            # event is expected and harmless -- log it, don't raise, since the event was
            # already (or is concurrently being) marked processed either way.
            self.logger.debug(f"[DEDUP] mark_event_processed race or error (service={service}, event_id={event_id}): {e}")

    async def update_unless_settled(self, transaction_id: str, data: Dict[str, Any]) -> bool:
        """Record a status other than COMPLETED, without overwriting a transaction that is
        already COMPLETED or REFUNDED (gateway events can arrive out of order).

        Returns True when the row was written, False when it was already settled (or
        does not exist)."""
        result = await self._kirak_update(
            "transactions",
            where={"id": transaction_id, "payment_status__not_in": list(SETTLED_STATUSES)},
            data=data,
        )
        return bool(((result or {}).get("data") or {}).get("updated_count", 0))

    async def claim_completion(self, transaction_id: str, data: Dict[str, Any]) -> bool:
        """Write ``data`` to a transaction unless it is already COMPLETED or REFUNDED.

        The check and the write are one conditional UPDATE, so two deliveries of the
        same webhook cannot both succeed. Returns True when this call changed the row
        (first delivery: let the completed hook fire) and False when the payment had
        already been processed (repeat delivery: skip it). Raises KirakException when
        the transaction does not exist, and lets database errors propagate, so a
        failure is never mistaken for a repeat.
        """
        result = await self._kirak_update(
            "transactions",
            where={"id": transaction_id, "payment_status__not_in": list(SETTLED_STATUSES)},
            data=data,
        )
        if (result.get("data") or {}).get("updated_count", 0):
            return True
        if not await self._kirak_fetch("transactions", {"id": transaction_id}, 1):
            raise KirakException(
                f"Transaction {transaction_id} not found",
                code="TRANSACTION_NOT_FOUND",
                status_code=404,
            )
        return False

    # ------------------------------------------------------------------
    # Refunds -- one payments_refunds row per refund
    # ------------------------------------------------------------------
    #
    #   refund_payment (operation)            gateway webhook
    #   --------------------------            ---------------
    #   _begin_refund_request:                _record_refund:
    #     insert PENDING row keyed by the       insert row keyed "<instance>:<refund id>";
    #     caller's idempotency_key (a retry     the unique key is the dedup (a repeat
    #     finds it and replays)                 delivery fails the insert)
    #   gateway call                          _sync_refund_summary:
    #   _finish_refund_request:                 transaction status / refunded_on /
    #     REQUESTED with the refund id          refunded_meta rebuilt from the rows
    #     (counted as in flight until the     and the REQUESTED row of the same refund
    #     webhook records the refund)           becomes MERGED
    #
    # refunded_meta["refunds"] stays a summary of the rows (each entry names its "row");
    # entries without one were recorded before the table existed and still count.

    def _refund_key(self, refund_id: Optional[str]) -> str:
        return f"{self.instance_name}:{refund_id}" if refund_id else f"{self.instance_name}:none:{uuid.uuid4().hex}"

    async def _transaction(self, transaction_id: str) -> Dict[str, Any]:
        rows = await self._kirak_fetch("transactions", {"id": transaction_id}, 1)
        if not rows:
            raise KirakException(f"Transaction {transaction_id} not found", code="TRANSACTION_NOT_FOUND", status_code=404)
        return rows[0]

    async def _refund_rows(self, transaction_id: str) -> List[Dict[str, Any]]:
        return await self._kirak_fetch("refunds", {"transaction_id": transaction_id}, MAX_REFUNDS_PER_PAYMENT)

    async def _refunded_amount(
        self, row: Dict[str, Any], exclude_refund_id: Optional[str] = None, include_pending: bool = False,
    ) -> int:
        """The total refunded on a transaction (minor units), optionally without one
        refund (for a caller recomputing a status that counts it itself), and with the
        refund requests still in flight (for the remaining-amount check)."""
        statuses = REFUND_COUNTED + (REFUND_IN_FLIGHT if include_pending else ())
        rows = [r for r in await self._refund_rows(row["id"]) if r.get("status") in statuses]
        return sum(
            int(r.get("amount") or 0) for r in rows
            if not exclude_refund_id or r.get("refund_id") != exclude_refund_id
        )

    async def _refund_recorded(self, row: Dict[str, Any], refund_id: str) -> bool:
        """Whether this refund of the transaction is already recorded."""
        return bool(await self._kirak_fetch("refunds", {"refund_key": self._refund_key(refund_id)}, 1))

    async def _insert_refund(
        self, row: Dict[str, Any], refund_id: Optional[str], amount: Any, meta: Dict[str, Any],
    ) -> bool:
        """Insert this refund's row; False when it is already recorded (a repeat)."""
        key = self._refund_key(refund_id)
        try:
            await self._kirak_create("refunds", {
                "refund_key": key, "transaction_id": row["id"], "payment_service": self.instance_name,
                "refund_id": refund_id, "amount": amount, "currency": row.get("currency"),
                "status": REFUND_SUCCEEDED, "meta": meta,
            })
        except Exception:
            if not await self._kirak_fetch("refunds", {"refund_key": key}, 1):
                raise
            return False
        if refund_id:
            await self._merge_refund_request(refund_id)
        return True

    async def _fail_refund_request(self, refund_id: str) -> None:
        """A refund the gateway accepted and then failed: its refund_payment request stops
        counting as in flight, so what it held back can be refunded again."""
        await self._kirak_update("refunds", where={
            "payment_service": self.instance_name, "refund_id": refund_id, "status": REFUND_REQUESTED,
        }, data={"status": REFUND_FAILED})

    async def _merge_refund_request(self, refund_id: str) -> None:
        """The refund_payment request of a refund its webhook has now recorded stops
        counting as in flight."""
        await self._kirak_update("refunds", where={
            "payment_service": self.instance_name, "refund_id": refund_id, "status": REFUND_REQUESTED,
        }, data={"status": REFUND_MERGED})

    async def _sync_refund_summary(
        self, transaction_id: str, ipn_dump: Optional[Dict[str, Any]], payment_status: Optional[str] = None,
    ) -> str:
        """Write the transaction's refund status, refunded_on and refunded_meta from its
        refund rows and return the status. payment_status None: REFUNDED once the total
        reaches amount x quantity, else PARTIALLY_REFUNDED. REFUNDED never moves back.

        Concurrent refunds each insert their own row first, so the writer that inserted
        last reads them all; the summary is read back once and rewritten if a refund
        landed in between."""
        status = REFUNDED
        written = None
        for attempt in range(SUMMARY_WRITES):
            row = await self._transaction(transaction_id)
            rows = [r for r in await self._refund_rows(transaction_id) if r.get("status") in REFUND_COUNTED]
            entries = [
                {"id": r.get("refund_id"), "amount": r.get("amount"), "at": r.get("created_at"), "row": r["id"]}
                for r in rows
            ]
            if attempt and entries == written:
                break
            written = entries
            total = sum(int(e.get("amount") or 0) for e in entries)
            status = payment_status or (REFUNDED if total >= self._charged_total(row) else PARTIALLY_REFUNDED)
            if row.get("payment_status") == REFUNDED:
                status = REFUNDED
            data: Dict[str, Any] = {
                "payment_status": status, "refunded_on": datetime.now(timezone.utc),
                "refunded_meta": {**(row.get("refunded_meta") or {}), "refunds": entries},
            }
            if ipn_dump is not None:
                data["ipn_dump"] = ipn_dump
            where: Dict[str, Any] = {"id": transaction_id}
            if status != REFUNDED:
                where["payment_status__not_in"] = [REFUNDED]
            await self._kirak_update("transactions", where=where, data=data)
            ipn_dump = None
        return status

    async def _record_refund(
        self, transaction_id: str, refund_id: Optional[str], amount: Any, ipn_dump: Dict[str, Any],
        payment_status: Optional[str] = None,
    ) -> bool:
        """Record one refund of a transaction and mark it refunded (or partially).

        The gateway's own refund id is what tells a repeat delivery from a genuine
        second partial refund: the webhook delivery's event id is not enough (Square
        reports one refund through two different events), and the transaction id is
        shared by every partial refund. The refund row's unique key makes the check
        and the record one step, so concurrent deliveries cannot both record it or
        lose one another.

        payment_status None computes it from the refunded total; a caller with the
        gateway's own cumulative total (Stripe: amount_refunded vs amount) passes it.
        Both are in SETTLED_STATUSES, so a later duplicate completion event cannot
        clobber them.

        Returns True when this refund was recorded (let the refunded hook fire) and
        False when it already was (a repeat: nothing is written). A missing refund_id
        cannot be told apart, so it is always recorded."""
        row = await self._transaction(transaction_id)
        if not await self._insert_refund(row, refund_id, amount, ipn_dump):
            return False
        await self._sync_refund_summary(transaction_id, ipn_dump, payment_status)
        return True

    async def _record_refund_total(
        self, row: Dict[str, Any], refund_id: Optional[str], amount: int, dump: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """_record_refund with the status from the running total, for gateways that send
        no cumulative refunded total. Returns (recorded, the row's payment status)."""
        ipn_dump = {**(row.get("ipn_dump") or {}), "refund_id": refund_id, "refund_amount": amount, **dump}
        if not await self._insert_refund(row, refund_id, amount, ipn_dump):
            return False, row.get("payment_status")
        return True, await self._sync_refund_summary(row["id"], ipn_dump)

    # -- refund requests (refund_payment's idempotency_key) ------------

    async def _payment_row(self, payment_id: str) -> Optional[Dict[str, Any]]:
        """This instance's transaction a verify_payment / refund_payment payment_id names,
        or None: by default the row whose transaction_id it is. A provider whose callers
        hold another id than the one the row ends up with (a checkout session, an order,
        a payment of an order) overrides this to accept those too."""
        rows = await self._kirak_fetch("transactions", {
            "transaction_id": payment_id,
            "payment_service": self.instance_name,
        }, 1)
        return rows[0] if rows else None

    def _request_key(self, row: Dict[str, Any], idempotency_key: str) -> str:
        digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:GATEWAY_KEY_HEX]
        return f"{self.instance_name}:request:{row['id']}:{digest}"

    async def _refundable(self, row: Dict[str, Any]) -> int:
        """What is left to refund: amount x quantity minus the refunds recorded and in flight."""
        return self._charged_total(row) - await self._refunded_amount(row, include_pending=True)

    async def _begin_refund_request(
        self, row: Dict[str, Any], idempotency_key: str, amount: int,
    ) -> Optional[Dict[str, Any]]:
        """Claim this (transaction, idempotency_key) before the gateway call. Returns
        None when claimed (go ahead), or the existing request row of an earlier call
        with the same key (the caller replays or refuses it)."""
        key = self._request_key(row, idempotency_key)
        try:
            await self._kirak_create("refunds", {
                "refund_key": key, "transaction_id": row["id"], "payment_service": self.instance_name,
                "amount": amount, "currency": row.get("currency"), "status": REFUND_PENDING,
                "idempotency_key": idempotency_key, "meta": {},
            })
            return None
        except Exception:
            existing = await self._kirak_fetch("refunds", {"refund_key": key}, 1)
            if not existing:
                raise
            return existing[0]

    async def _retry_refund_request(self, request: Dict[str, Any], amount: int) -> None:
        await self._kirak_update("refunds", where={"id": request["id"]}, data={
            "status": REFUND_PENDING, "amount": amount,
        })

    async def _finish_refund_request(
        self, row: Dict[str, Any], idempotency_key: str, result: Dict[str, Any], status: str,
    ) -> None:
        """After the gateway call: store its outcome on the request row (what a retry
        replays). A refund the gateway accepted stays REQUESTED -- in flight for the
        remaining-amount check -- until its webhook records it; MERGED at once when the
        webhook already has."""
        where = {"refund_key": self._request_key(row, idempotency_key)}
        refund_id = str(result["refund_id"]) if result.get("refund_id") else None
        data: Dict[str, Any] = {"status": status, "meta": {"result": result}}
        if refund_id:
            data["refund_id"] = refund_id
            if status == REFUND_REQUESTED and await self._kirak_fetch(
                "refunds", {"refund_key": self._refund_key(refund_id)}, 1,
            ):
                data["status"] = REFUND_MERGED
        await self._kirak_update("refunds", where=where, data=data)

    async def _report_verify_completion(self, row: Dict[str, Any]) -> bool:
        """Whether a webhook for a row that verify_payment completed (ipn_dump
        completed_by = VERIFY_COMPLETION) reports payment_completed: only the first time,
        since verify_payment reports no event. Marks it reported. A read then a write,
        like _record_refund: repeats of one delivery are deduplicated before this."""
        dump = row.get("ipn_dump") or {}
        if dump.get("completed_by") != VERIFY_COMPLETION or dump.get("completion_reported"):
            return False
        await self._kirak_update("transactions", where={"id": row["id"]}, data={
            "ipn_dump": {**dump, "completion_reported": True},
        })
        return True

    async def _amount_mismatch(
        self, row: Dict[str, Any], paid: Optional[int], currency: Optional[str], data: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Check what a completion webhook says was paid against what the row expects
        (amount x quantity, in Kirak minor units, and its currency) before the row is
        marked COMPLETED. None when it matches, or when either side is unknown (no
        paid amount from the gateway, or a row saved with amount 0).

        On a mismatch the row becomes AMOUNT_MISMATCH (in SETTLED_STATUSES: never
        COMPLETED or FAILED by a later event) with ``data`` written too (so a refund can
        still find the payment), and the returned webhook result reports the
        payment_amount_mismatch event; the caller returns it instead of completing. A
        row already settled is not checked (a repeat), and a repeat of a mismatched
        delivery returns already_processed."""
        if row.get("payment_status") in SETTLED_STATUSES:
            # A repeat of a settled payment: the completion claim reports it as one.
            return None
        expected = self._charged_total(row)
        expected_currency = (row.get("currency") or "").upper() or None
        paid_currency = (currency or "").upper() or None
        if paid is None or not expected:
            return None
        currency_differs = bool(paid_currency and expected_currency and paid_currency != expected_currency)
        if int(paid) == expected and not currency_differs:
            return None
        result: Dict[str, Any] = {
            "success": True, "message": "Paid amount does not match the transaction",
            "event_type": AMOUNT_MISMATCH_EVENT_TYPE, "transaction_id": row["id"],
            "user_id": row.get("user_id"), "payment_status": AMOUNT_MISMATCH,
            "expected_amount": expected, "expected_currency": expected_currency,
            "paid_amount": int(paid), "paid_currency": paid_currency,
        }
        self.logger.error(
            f"[{self.TYPE_NAME.upper()}] transaction {row['id']}: paid {paid} {paid_currency}, "
            f"expected {expected} {expected_currency}; marked {AMOUNT_MISMATCH}"
        )
        mismatch = {
            "expected_amount": expected, "expected_currency": expected_currency,
            "paid_amount": int(paid), "paid_currency": paid_currency,
        }
        written = await self.update_unless_settled(row["id"], {
            **data, "payment_status": AMOUNT_MISMATCH,
            "ipn_dump": {**(data.get("ipn_dump") or {}), "amount_mismatch": mismatch},
        })
        if not written:
            result["already_processed"] = True
        return result

    async def _create_renewal(self, gateway_ref: str, data: Dict[str, Any]) -> Optional[str]:
        """Insert a renewal row for one gateway charge and return its id, or None when a
        concurrent delivery of the same charge inserted it first: idempotency_scope is
        unique, so a check-then-insert race cannot record the charge twice."""
        scope = f"renewal:{self.instance_name}:{gateway_ref}"
        try:
            created = await self._kirak_create("transactions", {**data, "idempotency_scope": scope})
        except Exception:
            if not await self._kirak_fetch("transactions", {"idempotency_scope": scope}, 1):
                raise
            return None
        return (created.get("data") or {}).get("id")

    @staticmethod
    def _new_kirak_ref() -> str:
        """A random reference for a row, saved in its payment_meta before the gateway call
        and sent in the gateway object's metadata; see _matches_kirak_ref."""
        return f"kirak-{uuid.uuid4().hex}"

    @staticmethod
    def _matches_kirak_ref(row: Dict[str, Any], sent_ref: Optional[str]) -> bool:
        """Whether a gateway object whose metadata names this row's id is really this
        row's. A row id is no secret (API answers carry it), so other software on the
        same gateway account can put one in an object's metadata; only the random
        reference, which never leaves the row and the gateway object, proves Kirak made it. An object without one was created before
        references existed and matches only a row from before them too: this code sends
        one for every row it makes, so a row holding one never takes an object without
        it (another database on older code, sharing the account)."""
        stored = (row.get("payment_meta") or {}).get(KIRAK_REF_KEY)
        if not sent_ref:
            return not stored
        return stored == sent_ref

    @staticmethod
    def _gateway_idempotency_key(operation: str, anchor: Any, params: Dict[str, Any]) -> Optional[str]:
        """The idempotency key to send a gateway for one operation on one object, derived
        from the caller's idempotency_key, or None when there is none.

        Gateway keys are shared by the whole account, so the caller's key is never sent
        as it is: reused for a checkout and then a refund, the second call would be
        refused, and another Kirak database on the account could send the same key. The
        hash covers the operation and anchor, an id only this database's object has (a
        gateway payment id, or a row's random kirak_ref); a retry of the same call still
        sends the same key."""
        key = params.get("idempotency_key")
        if not key:
            return None
        digest = hashlib.sha256(f"{operation}:{anchor}:{key}".encode("utf-8")).hexdigest()
        return "kirak-" + digest[:GATEWAY_KEY_HEX]

    @staticmethod
    def _refund_idempotency_key(reference: str, params: Dict[str, Any]) -> str:
        """The idempotency key a refund call sends. With the caller's idempotency_key,
        a hash of it and the transaction's own reference: a retry after an unknown
        outcome reuses it, so the gateway does not refund twice, and the random
        per-transaction reference keeps it from repeating in another Kirak database on
        the account. Without one, a fresh random key (no retry protection)."""
        key = params.get("idempotency_key")
        if not key:
            return str(uuid.uuid4())
        return "kirak-" + hashlib.sha256(f"refund:{reference}:{key}".encode("utf-8")).hexdigest()[:REFUND_KEY_HEX]

    @staticmethod
    def _json_number(value: Decimal) -> Any:
        """A major-unit amount as a JSON number, for gateways whose amount fields are
        numbers: an int when whole, else a float sent only when its shortest text is
        exactly the Decimal, so no float rounding reaches the gateway."""
        if value == value.to_integral_value():
            return int(value)
        number = float(value)
        if Decimal(repr(number)) != value:
            raise KirakException(f"Amount {value} cannot be sent exactly", code="AMOUNT_NOT_REPRESENTABLE", status_code=400)
        return number

    @staticmethod
    def _is_number(value: Any) -> bool:
        """Whether a gateway value reads as a finite number (never a bool)."""
        if value is None or isinstance(value, bool):
            return False
        try:
            return Decimal(str(value)).is_finite()
        except ArithmeticError:
            return False

    async def _save_off_session_transaction(self, params: Dict[str, Any]) -> int:
        """Save the PENDING transaction for a charge_off_session call and return its id.

        idempotency_key goes on the row at insert, before the gateway is ever called, so
        a retry after a failed/timed-out gateway call still finds this row and replays
        instead of charging a second time (see _find_by_idempotency_key).

        idempotency_scope is unique, so of two concurrent calls with the same key only
        one insert succeeds; the other raises IDEMPOTENT_REPLAY (409) naming the
        winner's row, before its gateway call."""
        scope = f"{params['user_id']}:{params['idempotency_key']}"
        try:
            result = await self._kirak_create("transactions", {
                "user_id":          params["user_id"],
                "payment_email":    "",
                "payment_status":   "pending",
                "transaction_type": OFF_SESSION_TYPE,
                "idempotency_key":  params["idempotency_key"],
                "idempotency_scope": scope,
                "quantity":         1,
                "amount":           params["amount"],
                "net_amount":       params["amount"],
                "currency":         (params.get("currency") or "").upper() or None,
                "payment_service":  self.instance_name,
                "payment_meta":     {
                    **(params.get("payment_meta") or {}),
                    # None for a provider that charges without a saved method (Paddle).
                    "payment_method_id": (params.get("method") or {}).get("id"),
                    "initiated_by": params.get("initiated_by"),
                },
                "ipn_dump":         {},
            })
        except Exception:
            rows = await self._kirak_fetch("transactions", {"idempotency_scope": scope}, 1)
            if not rows:
                raise
            raise KirakException(
                "A charge with this idempotency_key already exists", code=IDEMPOTENT_REPLAY,
                status_code=409, details={"transaction_id": rows[0]["id"]},
            )
        tid = (result.get("data") or {}).get("id")
        if not tid:
            raise KirakException(
                "Failed to save off-session transaction", code="TRANSACTION_SAVE_FAILED", status_code=500
            )
        return tid

    async def _save_pending_transaction(self, params: Dict[str, Any], amount: int, currency: Optional[str]) -> int:
        """Save the PENDING row initiate_payment creates before its gateway call and
        return its id (amount is the unit amount, next to params["quantity"])."""
        result = await self._kirak_create("transactions", {
            "user_id":          params["user_id"],
            "payment_email":    params.get("payment_email", ""),
            "payment_status":   "pending",
            "transaction_type": params.get("type"),
            "quantity":         int(params.get("quantity", 1)),
            "amount":           amount,
            "net_amount":       amount,
            "currency":         currency,
            "payment_service":  self.instance_name,
            "payment_meta":     params.get("payment_meta") or {},
            "ipn_dump":         {},
        })
        tid = (result.get("data") or {}).get("id")
        if not tid:
            raise KirakException("Failed to save initial transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
        return tid

    async def _fail_initiate(self, tid: Optional[str], error: Exception) -> None:
        """Mark the PENDING row of an initiate_payment whose gateway call failed FAILED,
        with the error in ipn_dump: the buyer never got a checkout, so the row must not
        stay a pending payment for good. Best-effort: the caller is already
        raising the gateway error, which this must not replace."""
        if not tid:
            return
        try:
            await self.update_unless_settled(tid, {
                "payment_status": "failed", "ipn_dump": {"error": str(error), "failed_at": "initiate"},
            })
        except Exception as e:
            self.logger.error(f"[{self.TYPE_NAME.upper()}] could not mark transaction {tid} FAILED: {e}")

    async def _off_session_unknown(self, tid: str, error: KirakException) -> Dict[str, Any]:
        """A timeout, 5xx or 429 on an off-session charge: the gateway may have charged,
        so the row stays PROCESSING and the webhook settles it (section 1.4, rule 3)."""
        self.logger.warning(f"[{self.TYPE_NAME.upper()}] charge_off_session outcome unknown (tid={tid}): {error}")
        await self.update_unless_settled(tid, {
            "payment_status": "processing", "ipn_dump": {"error_status": error.details.get("status"), "outcome": "unknown"},
        })
        return self._off_session_result(tid, "processing", None)

    def _parse_rfc3339(self, value: Any, label: str) -> Optional[datetime]:
        """An RFC 3339 timestamp from a gateway as an aware datetime, or None.

        "Z" is rewritten because fromisoformat accepts it only from Python 3.11. An
        unreadable value is logged (named by label) and ignored: it must not fail the
        whole webhook.
        """
        if not isinstance(value, str) or not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            self.logger.warning(f"[{self.TYPE_NAME.upper()}] Unreadable {label}: {value!r}")
            return None

    @staticmethod
    def _required_param(params: Dict[str, Any], name: str) -> Any:
        """params[name], or a 400 MISSING_<NAME> when it is missing or empty."""
        value = params.get(name)
        if not value:
            raise KirakException(f"{name} is required", code=f"MISSING_{name.upper()}", status_code=400)
        return value

    @staticmethod
    def _off_session_result(
        transaction_id: str, status: str, gateway_payment_id: Optional[str], decline_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "transaction_id": transaction_id, "status": status, "gateway_payment_id": gateway_payment_id,
        }
        if decline_code:
            data["decline_code"] = decline_code
        return create_success_response(data=data)

    # ------------------------------------------------------------------
    # Abstract interface - every provider must implement all four methods
    # ------------------------------------------------------------------

    @abstractmethod
    async def initiate_payment(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Start a payment / checkout session.

        Args:
            params: amount, currency, user_id, name, type, etc.

        Raises:
            KirakException: on failure, preserving a stable `code`.

        Returns:
            create_success_response(data={"url": ..., "transaction_id": ..., ...})
        """

    @abstractmethod
    async def verify_payment(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Verify the status of an existing payment.

        Args:
            params: {"payment_id": ...}

        Raises:
            KirakException: on failure, preserving a stable `code`.

        Returns:
            create_success_response(data={"status": ..., ...})
        """

    @abstractmethod
    async def refund_payment(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Issue a refund for a completed payment.

        Args:
            params: {"payment_id": ..., "amount": (optional)}

        Raises:
            KirakException: on failure, preserving a stable `code`.

        Returns:
            create_success_response(data={"refund_id": ..., ...})
        """

    @abstractmethod
    async def handle_webhook(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Verify and process an incoming webhook from the payment gateway.

        IMPORTANT: signature verification MUST be the first operation.
        Never read or act on payload data before the signature check passes.
        Raise immediately on failure:
            raise KirakException("Invalid webhook signature", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)

        Args:
            params: {"service": ..., "payload": bytes, "signature": ..., "headers": {...},
                     "query": {...}}  (query: the request's query-string parameters)

        Raises:
            KirakException: on failure, preserving a stable `code`.

        Returns:
            create_success_response(data={...})
        """

    # ------------------------------------------------------------------
    # Optional capability -- override only if the gateway has a native
    # customer-facing self-service portal (currently only Stripe).
    # ------------------------------------------------------------------

    async def get_billing_portal(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Default: not supported. Override for providers with a native portal."""
        raise KirakException(
            f"{self.__class__.__name__} does not support a billing portal",
            code="NOT_SUPPORTED",
            status_code=501,
        )

    # ------------------------------------------------------------------
    # Capability introspection
    # ------------------------------------------------------------------

    @property
    def capabilities(self) -> frozenset:
        """Frozenset of optional capability names this provider instance supports,
        beyond the mandatory 4-method contract. Callers/UI use this to introspect
        what's available before calling a capability-gated Payments facade method."""
        from .capabilities import (
            SupportsCancelSubscription, SupportsDisputeEvidence, SupportsDisputeRead, SupportsOffSessionCharge,
            SupportsPause, SupportsPaymentMethods, SupportsUpdateSubscription,
        )
        caps = set()
        if isinstance(self, SupportsCancelSubscription):
            caps.add("subscription_cancel")
        if isinstance(self, SupportsUpdateSubscription):
            caps.add("subscription_update")
        # The combined names follow from both halves, however the provider subclasses them.
        if {"subscription_cancel", "subscription_update"} <= caps:
            caps.add("subscription_lifecycle")
        if isinstance(self, SupportsPause):
            caps.add("pause")
        if isinstance(self, SupportsPaymentMethods):
            caps.add("payment_methods")
        if isinstance(self, SupportsDisputeRead):
            caps.add("dispute_read")
        if isinstance(self, SupportsDisputeEvidence):
            caps.add("dispute_evidence")
        if {"dispute_read", "dispute_evidence"} <= caps:
            caps.add("disputes")
        if isinstance(self, SupportsOffSessionCharge):
            caps.add("off_session")
        if self.SUPPORTS_SUBSCRIPTIONS:
            caps.add("subscriptions")
        return frozenset(caps)
