# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Saved payment methods for the Stripe providers.

Shared by StripeProvider and StripeConnectProvider: both keep customers and methods on
the platform account. The host class supplies _api (a stripe_api.StripeApi), instance_name,
success_url, cancel_url, logger and _crud.
"""

import hashlib
import json
from typing import Any, Dict, Optional, Tuple

from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import KirakException
from kirak.core.http import GatewayError, GatewayUnavailable

from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY
from ..providers.capabilities import SupportsOffSessionCharge, SupportsPaymentMethods
from ..utils import method_store
from ..utils.constants import (
    ABSOLUTE_URL_PREFIXES,
    OFF_SESSION_METADATA_KEY,
    OFF_SESSION_TYPE,
    REQUIRES_ACTION,
)
from .stripe_api import (
    CHECKOUT_SESSIONS_PATH,
    CUSTOMERS_PATH,
    PAYMENT_INTENTS_PATH,
    PAYMENT_METHODS_PATH,
    REFUNDS_PATH,
    SETUP_INTENTS_PATH,
    SUBSCRIPTIONS_PATH,
)

SETUP_METADATA_KEY = "kirak_setup"
SAVE_METADATA_KEY = "save_payment_method"
# A stripe and a stripe_connect instance on one Stripe account both receive the
# platform's events; the tag says which instance created the object.
INSTANCE_METADATA_KEY = "kirak_instance"
# already_processed: the event is another instance's, so no neutral event is reported here.
# Refund.status values of a refund that did not happen.
FAILED_REFUND_STATUSES = ("failed", "canceled")
# Stripe's page-size maximum: more refunds of one charge are not realistic.
MAX_LISTED_REFUNDS = 100
OTHER_INSTANCE_RESULT ={"success": True, "message": "Handled by another instance", "already_processed": True}
# Marks a row written by the payment_failed webhook, so a redelivery (Connect has no
# event-id dedup) is told apart from the charge call's own synchronous FAILED write.
FAILED_WEBHOOK_SOURCE = "payment_intent.payment_failed"
# Stripe metadata values are short strings, so the user agent is left out.
CONSENT_METADATA_FIELDS = ("text_version", "agreed_at", "ip")
DEFAULT_SETUP_CURRENCY = "usd"
AUTHENTICATION_REQUIRED = "authentication_required"
# Stripe answers a declined card with 402: the parameters were valid but the charge failed.
# This is the status the SDK turned into CardError.
CARD_DECLINED_STATUS = 402
# Hex characters of the body digest in a customer's idempotency key: enough to separate one
# parameter set from another without making the key unwieldy in Stripe's logs.
CUSTOMER_KEY_HEX = 12

# Event types reported by the handlers below; host providers merge this into EVENT_MAP.
SAVED_METHOD_EVENT_MAP = {
    "payment_method.saved": "payment_method_saved",
    "payment_method.detached": "payment_method_removed",
}
OFF_SESSION_EVENT_MAP = {
    "payment_intent.succeeded.off_session": "payment_completed",
    "payment_intent.payment_failed.off_session": "payment_failed",
    "payment_intent.requires_action.off_session": "payment_action_required",
}


def consent_metadata(consent: Dict[str, Any]) -> Dict[str, str]:
    return {f"consent_{f}": str(consent[f]) for f in CONSENT_METADATA_FIELDS if consent.get(f)}


def consent_from_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    return {f: metadata[f"consent_{f}"] for f in CONSENT_METADATA_FIELDS if metadata.get(f"consent_{f}")}


def _display(pm: Dict[str, Any]) -> Dict[str, Any]:
    card = pm.get("card") or {}
    return {
        "brand": card.get("brand") or "", "last4": card.get("last4") or "",
        "exp_month": card.get("exp_month"), "exp_year": card.get("exp_year"),
    }


class StripeSavedMethods(SupportsPaymentMethods, SupportsOffSessionCharge):

    def _for_other_instance(self, metadata: Dict[str, Any]) -> bool:
        """Untagged (older) objects stay with whichever instance receives them."""
        tag = metadata.get(INSTANCE_METADATA_KEY)
        return bool(tag) and tag != self.instance_name

    async def _transaction_row(self, tid: str) -> Optional[Dict[str, Any]]:
        rows = await self._kirak_fetch("transactions", {"id": tid}, 1)
        return rows[0] if rows else None

    async def _on_charge_refunded(self, charge: Dict[str, Any]) -> Dict[str, Any]:
        """charge.refunded, for both Stripe providers."""
        try:
            pi_id = charge.get("payment_intent")
            rows = await self._kirak_fetch("transactions", {
                "transaction_id": pi_id,
                "payment_service": self.instance_name,
            }, 1) if pi_id else []
            if not rows:
                # A refund of a charge Kirak did not create.
                return dict(FOREIGN_RESULT)
            row = rows[0]

            # amount_refunded is cumulative across every refund of this charge, so
            # comparing it to the charge's own amount handles partials adding up too.
            payment_status = "refunded" if charge.get("amount_refunded", 0) >= charge.get("amount", 0) else "partially_refunded"
            currency = (charge.get("currency") or "").upper() or None

            # charge.refunded fires once per refund, and names only the charge. Every
            # refund of the charge not yet recorded is recorded, so none is lost to a
            # missed or out-of-order delivery -- but only those this delivery's
            # amount_refunded covers: the list is read now, the charge is the snapshot
            # of its own refund, and a later refund is left to its own delivery (its
            # status and its refund_completed event).
            recorded = []
            covered = 0
            for refund in await self._charge_refunds(charge):
                if refund.get("status") in FAILED_REFUND_STATUSES:
                    continue
                covered += refund.get("amount") or 0
                if covered > charge.get("amount_refunded", 0):
                    break
                amount = self._from_gateway_amount_lenient(refund.get("amount"), currency)
                if await self._record_refund(
                    row["id"], refund.get("id"), amount,
                    {"refund_id": refund.get("id"), "amount_refunded": charge.get("amount_refunded")},
                    payment_status=payment_status,
                ):
                    recorded.append(refund.get("id"))
            if not recorded:
                return {"success": True, "message": "Refund already processed", "already_processed": True}
            return {
                "success": True, "message": "Refund recorded", "refund_id": recorded[-1], "payment_status": payment_status,
                "transaction_id": row["id"], "user_id": row.get("user_id"),
            }
        except Exception as e:
            self.logger.error(f"[{self.TYPE_NAME.upper()}] charge.refunded error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _charge_refunds(self, charge: Dict[str, Any]) -> list:
        """A charge's refunds, oldest first. Since API version 2022-11-15 a Charge no
        longer carries them (charge.refunds), so they are listed; reading the first
        entry fell back to the charge id and dropped every later refund."""
        embedded = (charge.get("refunds") or {}).get("data")
        if embedded:
            return list(reversed(embedded))
        listed = await self._api.get(REFUNDS_PATH, {"charge": charge["id"], "limit": MAX_LISTED_REFUNDS})
        return list(reversed(listed.get("data") or []))

    async def _own_checkout_row(self, tid: str, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """The row a checkout session belongs to, or None: the row its metadata names,
        of this instance, holding the session's id (stored when the session was made,
        and kept in ipn_dump once completed). The id alone is not enough: a row id is no
        secret, and other software on the same Stripe account can put one in a session's
        metadata."""
        row = await self._transaction_row(tid)
        if not row or not session_id:
            return None
        owner = row.get("payment_service")
        if owner and owner != self.instance_name:
            return None
        stored = (row.get("transaction_id"), (row.get("ipn_dump") or {}).get("session_id"))
        return row if session_id in stored else None

    async def _own_off_session_row(self, metadata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The row an off-session PaymentIntent belongs to, or None: of this instance,
        with the random reference charge_off_session sent (see _matches_kirak_ref)."""
        tid = parse_uuid(metadata.get("db_transaction_id"))
        row = await self._transaction_row(tid) if tid else None
        if not row or row.get("payment_service") != self.instance_name:
            return None
        return row if self._matches_kirak_ref(row, metadata.get(KIRAK_REF_KEY)) else None

    async def _is_own_customer(self, user_id: Any, customer_id: Optional[str]) -> bool:
        """Whether a Stripe customer is the one this instance keeps for user_id. A setup
        session of another Kirak database on the account names its own user ids."""
        row = await method_store.find_customer(self._crud, self.instance_name, user_id)
        return bool(row) and bool(customer_id) and row.get("gateway_customer_id") == customer_id

    def _absolute_redirect(self, url: str, setting: str) -> str:
        """One of the redirect URLs a Checkout Session needs, refused unless Stripe can use it.

        Stripe sends the buyer's browser there, so it rejects a relative URL. The payments module
        prefixes a path with base_url, so one reaches here only when base_url is not set. Stripe
        would answer this itself with a 400 about a URL the caller never chose; raising the same
        code and status here keeps what callers see while naming the setting to fix, and saves a
        round-trip and a transaction row."""
        if url.startswith(ABSOLUTE_URL_PREFIXES):
            return url
        raise KirakException(
            f"Payment provider '{self.instance_name}': {setting} must be an absolute URL "
            f"(Stripe redirects the buyer to it), not '{url}'. Set base_url in kirak.json, "
            f"or set {setting} to an absolute URL",
            code="STRIPE_ERROR", status_code=400,
            details={"config_key": f"payments.providers.{self.instance_name}.{setting}"},
        )

    def _customer_idempotency_key(self, user_id: Any, body: dict[str, Any]) -> str:
        """The key for creating this user's Stripe customer. Derived from the user, so two
        concurrent first saves cannot create two customers; and from the body, because Stripe keeps
        a key for 24 hours and refuses it with any other parameters -- on the user alone, a changed
        email (or a rebuilt customer row) would mean a day of refused card saves."""
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
        return f"kirak-customer-{self.instance_name}-{user_id}-{digest[:CUSTOMER_KEY_HEX]}"

    async def _stripe_customer_for(self, user_id: Any, email: str = "") -> str:
        """The instance's Stripe customer for this user, created on first use."""
        row = await method_store.find_customer(self._crud, self.instance_name, user_id)
        if row:
            return row["gateway_customer_id"]
        body: Dict[str, Any] = {"metadata": {"user_id": str(user_id)}}
        if email:
            body["email"] = email
        customer = await self._api.post(
            CUSTOMERS_PATH, body,
            idempotency_key=self._customer_idempotency_key(user_id, body),
        )
        await method_store.save_customer(self._crud, self.instance_name, user_id, customer["id"], email)
        return customer["id"]

    async def _record_stripe_method(
        self, user_id: Any, customer_id: str, pm: Dict[str, Any], consent: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], bool]:
        return await method_store.save_method(
            self._crud, self.instance_name, user_id, pm["id"],
            gateway_customer_id=customer_id or "", method_type=pm.get("type") or "card",
            consent=consent, **_display(pm),
        )

    # ------------------------------------------------------------------
    # SupportsPaymentMethods
    # ------------------------------------------------------------------

    async def start_payment_method_setup(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Checkout in setup mode: the customer saves a method without paying."""
        user_id = params["user_id"]
        # Before the customer is created: a refused URL must not leave one behind.
        return_to = self._absolute_redirect(params.get("return_url") or self.success_url, "success_url")
        cancel_to = self._absolute_redirect(self.cancel_url, "cancel_url")
        try:
            customer_id = await self._stripe_customer_for(user_id, params.get("payment_email", ""))
            session = await self._api.post(CHECKOUT_SESSIONS_PATH, {
                "mode": "setup",
                "customer": customer_id,
                "currency": (params.get("currency") or DEFAULT_SETUP_CURRENCY).lower(),
                "success_url": return_to,
                "cancel_url": cancel_to,
                "metadata": {
                    "user_id": str(user_id), SETUP_METADATA_KEY: "1", INSTANCE_METADATA_KEY: self.instance_name,
                    **consent_metadata(params["consent"]),
                },
            })
        except GatewayError as e:
            raise KirakException(e.reason or str(e), code="STRIPE_ERROR", status_code=400,
                                 details=e.details) from e
        return create_success_response(data={"url": session["url"], "session_id": session["id"]})

    async def attach_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Attach a PaymentMethod created client-side (Stripe.js) to the user's customer."""
        user_id = params["user_id"]
        try:
            customer_id = await self._stripe_customer_for(user_id, params.get("payment_email", ""))
            pm = await self._api.post(
                f"{PAYMENT_METHODS_PATH}/{params['payment_method_token']}/attach", {"customer": customer_id},
            )
        except GatewayError as e:
            raise KirakException(e.reason or str(e), code="STRIPE_ERROR", status_code=400,
                                 details=e.details) from e
        row, _ = await self._record_stripe_method(user_id, customer_id, pm, params["consent"])
        return create_success_response(data={"payment_method_id": row["id"], "gateway_method_id": pm["id"]})

    async def detach_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            await self._api.post(f"{PAYMENT_METHODS_PATH}/{params['method']['gateway_method_id']}/detach")
        except GatewayError as e:
            raise KirakException(e.reason or str(e), code="STRIPE_ERROR", status_code=400,
                                 details=e.details) from e
        return create_success_response(data={})

    async def set_default_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        method = params["method"]
        try:
            await self._api.post(
                f"{CUSTOMERS_PATH}/{method['gateway_customer_id']}",
                {"invoice_settings": {"default_payment_method": method["gateway_method_id"]}},
            )
        except GatewayError as e:
            raise KirakException(e.reason or str(e), code="STRIPE_ERROR", status_code=400,
                                 details=e.details) from e
        return create_success_response(data={})

    # ------------------------------------------------------------------
    # Webhook handlers (return the provider's internal {"success": ...} dicts)
    # ------------------------------------------------------------------

    def _saved_method_handlers(self) -> Dict[str, Any]:
        return {
            "payment_method.detached": self._on_payment_method_detached,
            "payment_method.updated": self._on_payment_method_updated,
            "payment_method.automatically_updated": self._on_payment_method_updated,
            "customer.updated": self._on_customer_updated,
            "payment_intent.succeeded": self._on_payment_intent_succeeded,
            "payment_intent.payment_failed": self._on_payment_intent_failed,
        }

    # ------------------------------------------------------------------
    # SupportsOffSessionCharge
    # ------------------------------------------------------------------

    async def _off_session_extra(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Extra PaymentIntent arguments; Stripe Connect adds its fee and destination."""
        return {}

    async def charge_off_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        method = params["method"]
        gateway_amount = int(self._to_gateway_amount(params["amount"], params["currency"].upper()))
        ref = self._new_kirak_ref()
        tid = await self._save_off_session_transaction(
            dict(params, payment_meta={**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref}),
        )
        body: Dict[str, Any] = {
            "amount": gateway_amount,
            "currency": params["currency"].lower(),
            "customer": method["gateway_customer_id"],
            "payment_method": method["gateway_method_id"],
            "off_session": True,
            "confirm": True,
            "description": params.get("description") or params["name"],
            "metadata": {
                "db_transaction_id": str(tid), "user_id": str(params["user_id"]), OFF_SESSION_METADATA_KEY: "1",
                INSTANCE_METADATA_KEY: self.instance_name, KIRAK_REF_KEY: ref,
            },
            **await self._off_session_extra(params),
        }
        try:
            payment_intent = await self._api.post(
                PAYMENT_INTENTS_PATH, body,
                idempotency_key=self._gateway_idempotency_key("off_session", ref, params),
            )
        except GatewayUnavailable as e:
            # Outcome unknown: a network failure, a timeout, a 429 or a 5xx may still have
            # created/confirmed the PaymentIntent at Stripe. Marking FAILED here would invite a
            # caller to retry with a new idempotency_key and double-charge; leave it PROCESSING
            # and let the idempotency_key (already sent to Stripe) and the payment_intent webhook
            # settle the real outcome.
            self.logger.warning(f"[STRIPE] charge_off_session ambiguous error (tid={tid}): {e}")
            await self.update_unless_settled(tid, {
                "payment_status": "processing", "ipn_dump": {"error": str(e), "outcome": "unknown"},
            })
            return self._off_session_result(tid, "processing", None)
        except GatewayError as e:
            if e.details.get("status") == CARD_DECLINED_STATUS:
                return await self._off_session_declined(tid, e)
            await self.update_unless_settled(tid, {"payment_status": "failed", "ipn_dump": {"error": str(e)}})
            raise KirakException(e.reason or str(e), code="STRIPE_ERROR", status_code=400,
                                 details=e.details) from e
        # PROCESSING, not COMPLETED: the payment_intent.succeeded webhook completes the row
        # and reports payment_completed exactly once.
        await self.update_unless_settled(tid, {
            "transaction_id": payment_intent["id"], "payment_status": "processing",
            "ipn_dump": {"payment_intent": payment_intent["id"], "status": payment_intent["status"]},
        })
        status = "completed" if payment_intent["status"] == "succeeded" else "processing"
        return self._off_session_result(tid, status, payment_intent["id"])

    async def _off_session_declined(self, tid: str, error: GatewayError) -> Dict[str, Any]:
        # classify keeps the parsed error body in details, scrubbed but whole, which is where
        # the decline code and the PaymentIntent the SDK exposed as attributes now come from.
        body = (error.details.get("body") or {}).get("error") or {}
        pi_id = (body.get("payment_intent") or {}).get("id")
        code = body.get("code")
        status = REQUIRES_ACTION if code == AUTHENTICATION_REQUIRED else "failed"
        fields: Dict[str, Any] = {"payment_status": status, "ipn_dump": {"error_code": code, "decline_code": body.get("decline_code")}}
        if pi_id:
            fields["transaction_id"] = pi_id
        await self.update_unless_settled(tid, fields)
        decline_code = (body.get("decline_code") or code) if status == "failed" else None
        return self._off_session_result(tid, status, pi_id, decline_code)

    async def _on_payment_intent_succeeded(self, payment_intent: Dict[str, Any]) -> Dict[str, Any]:
        metadata = payment_intent.get("metadata") or {}
        if metadata.get(OFF_SESSION_METADATA_KEY) != "1":
            # Checkout's own PaymentIntents: checkout.session.* already reports them.
            return {"success": True, "message": "Not an off-session charge"}
        if self._for_other_instance(metadata):
            return dict(OTHER_INSTANCE_RESULT)
        try:
            row = await self._own_off_session_row(metadata)
            if row is None:
                return dict(OTHER_INSTANCE_RESULT)
            tid = row["id"]
            update = {
                "transaction_id": payment_intent["id"],
                "ipn_dump": {"payment_intent": payment_intent["id"], "amount_received": payment_intent.get("amount_received")},
            }
            currency = (payment_intent.get("currency") or "").upper() or None
            mismatch = await self._amount_mismatch(
                row, self._from_gateway_amount_lenient(payment_intent.get("amount_received"), currency), currency, update,
            )
            if mismatch:
                return mismatch
            first = await self.claim_completion(tid, {**update, "payment_status": "completed"})
            result: Dict[str, Any] = {
                "success": True, "message": "Off-session charge completed", "transaction_id": tid,
                "user_id": row.get("user_id") or metadata.get("user_id"), "transaction_type": OFF_SESSION_TYPE,
                "event_type": "payment_intent.succeeded.off_session", "payment_status": "completed",
            }
            amount = row.get("amount")
            # Some database drivers return the amount column as a Decimal.
            result.update(amount=int(amount) if amount is not None else None, currency=row.get("currency"))
            if not first:
                result["already_processed"] = True
            return result
        except Exception as e:
            self.logger.error(f"[STRIPE] payment_intent.succeeded error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_payment_intent_failed(self, payment_intent: Dict[str, Any]) -> Dict[str, Any]:
        metadata = payment_intent.get("metadata") or {}
        if metadata.get(OFF_SESSION_METADATA_KEY) != "1":
            return {"success": True, "message": "Not an off-session charge"}
        if self._for_other_instance(metadata):
            return dict(OTHER_INSTANCE_RESULT)
        try:
            row = await self._own_off_session_row(metadata)
            if row is None:
                return dict(OTHER_INSTANCE_RESULT)
            tid = row["id"]
            error = payment_intent.get("last_payment_error") or {}
            needs_action = error.get("code") == AUTHENTICATION_REQUIRED
            status = REQUIRES_ACTION if needs_action else "failed"
            event_type = "payment_intent.requires_action.off_session" if needs_action else "payment_intent.payment_failed.off_session"
            result: Dict[str, Any] = {
                "success": True, "message": "Off-session charge failed", "transaction_id": tid,
                "user_id": metadata.get("user_id"), "transaction_type": OFF_SESSION_TYPE,
                "payment_status": status, "event_type": event_type,
            }
            reported = (row.get("ipn_dump") or {}).get("source") == FAILED_WEBHOOK_SOURCE
            if reported and row.get("payment_status") == status:
                result["already_processed"] = True
                return result
            await self.update_unless_settled(tid, {
                "transaction_id": payment_intent["id"], "payment_status": status,
                "ipn_dump": {
                    "error_code": error.get("code"), "decline_code": error.get("decline_code"),
                    "source": FAILED_WEBHOOK_SOURCE,
                },
            })
            return result
        except Exception as e:
            self.logger.error(f"[STRIPE] payment_intent.payment_failed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_setup_session_completed(self, session: Dict[str, Any]) -> Dict[str, Any]:
        """checkout.session.completed for a setup-mode session: save the method."""
        try:
            metadata = session.get("metadata") or {}
            if self._for_other_instance(metadata):
                return dict(OTHER_INSTANCE_RESULT)
            if not await self._is_own_customer(metadata.get("user_id"), session.get("customer")):
                return dict(OTHER_INSTANCE_RESULT)
            setup_intent = await self._api.get(f"{SETUP_INTENTS_PATH}/{session['setup_intent']}")
            pm = await self._api.get(f"{PAYMENT_METHODS_PATH}/{setup_intent['payment_method']}")
            row, created = await self._record_stripe_method(
                metadata.get("user_id"), session.get("customer"), pm, consent_from_metadata(metadata),
            )
            result: Dict[str, Any] = {
                "success": True, "message": "Payment method saved", "event_type": "payment_method.saved",
                "user_id": metadata.get("user_id"), "payment_method_id": row["id"],
            }
            if not created:
                result["already_processed"] = True
            return result
        except method_store.MethodOwnedByAnotherUser as e:
            self.logger.warning(f"[STRIPE] setup session {session.get('id')}: {e.message}; not saved")
            return {"success": True, "message": "Payment method belongs to another user", "already_processed": True}
        except Exception as e:
            self.logger.error(f"[STRIPE] setup session error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _save_method_from_checkout(self, session: Dict[str, Any]) -> None:
        """Save the method of a paid checkout that asked for it. Raises on failure so
        the webhook is retried."""
        metadata = session.get("metadata") or {}
        if self._for_other_instance(metadata):
            return
        if session.get("mode") == "subscription":
            subscription = await self._api.get(f"{SUBSCRIPTIONS_PATH}/{session['subscription']}")
            pm_id = subscription.get("default_payment_method")
        else:
            payment_intent = await self._api.get(f"{PAYMENT_INTENTS_PATH}/{session['payment_intent']}")
            pm_id = payment_intent.get("payment_method")
        if not pm_id:
            raise ValueError(f"Checkout session {session.get('id')} has no payment method to save")
        pm = await self._api.get(f"{PAYMENT_METHODS_PATH}/{pm_id}")
        try:
            await self._record_stripe_method(metadata.get("user_id"), session.get("customer"), pm, consent_from_metadata(metadata))
        except method_store.MethodOwnedByAnotherUser as e:
            # Permanent: raising would block the payment's completion on every redelivery.
            self.logger.warning(f"[STRIPE] checkout {session.get('id')}: {e.message}; not saved")

    async def _on_payment_method_detached(self, pm: Dict[str, Any]) -> Dict[str, Any]:
        try:
            row = await method_store.revoke_method(self._crud, self.instance_name, pm["id"])
            if row is None:
                # Unknown here, or already revoked by detach_payment_method.
                return {"success": True, "message": "Payment method was not active", "already_processed": True}
            return {"success": True, "message": "Payment method removed", "user_id": row["user_id"], "payment_method_id": row["id"]}
        except Exception as e:
            self.logger.error(f"[STRIPE] payment_method.detached error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_payment_method_updated(self, pm: Dict[str, Any]) -> Dict[str, Any]:
        """Card network updates (new expiry, reissued card) keep the display fields current."""
        try:
            await method_store.update_method_display(self._crud, self.instance_name, pm["id"], _display(pm))
            return {"success": True, "message": "Payment method updated"}
        except Exception as e:
            self.logger.error(f"[STRIPE] payment_method.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_customer_updated(self, customer: Dict[str, Any]) -> Dict[str, Any]:
        """A default changed in Stripe (e.g. in the billing portal) is mirrored locally,
        unless the user's Kirak default is on another provider: Stripe's default only
        ranks Stripe's own methods."""
        try:
            default_pm = (customer.get("invoice_settings") or {}).get("default_payment_method")
            if default_pm and await self._may_take_default(default_pm):
                await method_store.set_default_by_gateway_id(self._crud, self.instance_name, default_pm)
            return {"success": True, "message": "Customer updated"}
        except Exception as e:
            self.logger.error(f"[STRIPE] customer.updated error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _may_take_default(self, gateway_method_id: str) -> bool:
        row = await method_store.find_method(self._crud, self.instance_name, gateway_method_id)
        if not row:
            return False
        current = await method_store.default_method(self._crud, row["user_id"])
        return not current or current.get("payment_service") == self.instance_name
