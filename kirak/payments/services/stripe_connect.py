# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Stripe Connect provider -- Express account onboarding + platform-fee checkout."""

from datetime import datetime, timezone
from typing import Any, Optional

from kirak.catalog.specs import payments as _specs
from kirak.core.error_response import create_success_response
from kirak.core.utils.ids import parse_uuid
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import GatewayError
from kirak.core.provider_check import CheckResult

from ..providers.base import REFUND_FAILED
from ..utils.constants import DEFAULT_CONNECT_REFRESH_URL, DEFAULT_CONNECT_RETURN_URL
from ..providers.base import FOREIGN_RESULT, KIRAK_REF_KEY, PaymentProvider
from . import stripe_check
from .stripe_api import (
    ACCOUNT_LINKS_PATH,
    ACCOUNT_PATH,
    ACCOUNTS_PATH,
    CHECKOUT_SESSIONS_PATH,
    PAYMENT_INTENTS_PATH,
    REFUNDS_PATH,
    SignatureError,
    StripeApi,
    verify_webhook,
)
from .stripe_methods import (
    OFF_SESSION_EVENT_MAP, OTHER_INSTANCE_RESULT, SAVED_METHOD_EVENT_MAP, SETUP_METADATA_KEY, StripeSavedMethods,
)

DEFAULT_PLATFORM_FEE_PERCENT = 10.0
MAX_PLATFORM_FEE_PERCENT = 100.0


def _valid_fee_percent(value: Any) -> Optional[float]:
    """The fee as a float when it is a number from 0 to 100, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= MAX_PLATFORM_FEE_PERCENT:
        return None
    return float(value)


class StripeConnectProvider(PaymentProvider, StripeSavedMethods):
    """
    Stripe Connect (Express) provider.

    Handles:
    - Merchant onboarding via Stripe-hosted Express dashboard
    - Checkout sessions with application_fee_amount (each merchant's platform_fee_percent)
    - Platform webhooks: account.updated, checkout.session.completed, deauthorized

    Two Stripe webhook endpoints point at the same route: a connected-accounts
    endpoint (account.updated, account.application.deauthorized), signed with
    webhook_secret, and a platform-account endpoint for destination-charge
    checkouts, saved payment methods and off-session charges
    (checkout.session.*, charge.refunded, payment_intent.*, payment_method.*,
    customer.updated), signed with platform_webhook_secret. handle_webhook
    tries webhook_secret first, then platform_webhook_secret.

    Config keys: secret_key, webhook_secret and platform_webhook_secret
    (secrets, from env), success_url, cancel_url, refresh_url, return_url,
    platform_fee_percent (the fee of a merchant onboarded without one, default 10).
    """

    TYPE_NAME = "stripe_connect"
    SECRET_FIELDS = _specs.STRIPE_CONNECT.secret_fields
    WEBHOOK_SIGNATURE_HEADER = "stripe-signature"
    # See StripeProvider: same Stripe account, same currency special cases
    # (docs.stripe.com/currencies "Special cases", confirmed 2026-09-24).
    MAJOR_UNITS = False
    CURRENCY_EXPONENTS = {"ISK": 2, "UGX": 2}
    # Connect checkout only ever creates a payment-mode session; initiate_payment
    # raises NOT_SUPPORTED (501) for type="subscription" rather than mis-starting one.
    SUPPORTS_SUBSCRIPTIONS = False
    REFUND_STATUS_MAP = {"CANCELED": REFUND_FAILED}
    EVENT_MAP = {
        "checkout.session.completed": "payment_completed",
        "checkout.session.async_payment_succeeded": "payment_completed",
        "checkout.session.async_payment_failed": "payment_failed",
        "account.updated": "merchant_account_updated",
        "account.application.deauthorized": "merchant_deauthorized",
        "charge.refunded": "refund_completed",
        **SAVED_METHOD_EVENT_MAP,
        **OFF_SESSION_EVENT_MAP,
    }

    def __init__(self, config: dict[str, Any], payments: Any = None):
        super().__init__(config, payments=payments)
        self._require("secret_key")
        # Passed on every call: the SDK's module-level key is process-global, so setting it
        # here would let several Stripe instances overwrite each other's key.
        self._api_key: str = config["secret_key"]
        self.connect_webhook_secret: str = config.get("webhook_secret", "")
        self.platform_webhook_secret: str = config.get("platform_webhook_secret", "")
        self.success_url: str = config.get("success_url", "/payment/success")
        self.cancel_url: str = config.get("cancel_url", "/payment/cancel")
        self.refresh_url: str = config.get("refresh_url", DEFAULT_CONNECT_REFRESH_URL)
        self.return_url: str = config.get("return_url", DEFAULT_CONNECT_RETURN_URL)
        fee = _valid_fee_percent(config.get("platform_fee_percent", DEFAULT_PLATFORM_FEE_PERCENT))
        if fee is None:
            raise ConfigurationError(
                f"Payment provider '{self.instance_name}': platform_fee_percent must be a number "
                f"from 0 to 100, got {config.get('platform_fee_percent')!r}",
                config_key=f"payments.providers.{self.instance_name}.platform_fee_percent",
            )
        self.platform_fee_percent: float = fee
        # Per instance, so this instance's key and timeout apply to its calls only.
        self._api = StripeApi(self._api_key, timeout=self.gateway_timeout, logger=self.logger,
                              label=f"[STRIPE_CONNECT:{self.instance_name}]")
        self.logger.info("[STRIPE CONNECT] Provider initialised")

    def _check_offline(self) -> Optional[CheckResult]:
        return stripe_check.check_keys(self._api_key, {"webhook_secret": self.connect_webhook_secret,
                                                       "platform_webhook_secret": self.platform_webhook_secret})

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        # The platform account: Connect calls are made with its key.
        return await stripe_check.check_call(lambda: self._api.get(ACCOUNT_PATH), "the platform account")

    # ------------------------------------------------------------------
    # PaymentProvider interface (abstract methods)
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Create checkout session on behalf of connected account with platform fee."""
        return await self._create_connect_checkout(params)

    async def verify_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieve a PaymentIntent from a connected account."""
        payment_id = self._required_param(params, "payment_id")
        stripe_account_id = params.get("stripe_account_id")
        pi = await self._api.get(f"{PAYMENT_INTENTS_PATH}/{payment_id}", account=stripe_account_id)
        return create_success_response(data={"status": pi["status"], "payment_intent": dict(pi)})

    async def refund_payment(self, params: dict[str, Any]) -> dict[str, Any]:
        """Refund a Connect payment and reverse the application fee."""
        payment_id = self._required_param(params, "payment_id")
        body: dict[str, Any] = {
            "payment_intent": payment_id,
            "reverse_transfer": True,
            "refund_application_fee": True,
        }
        if params.get("amount"):
            currency = (params.get("currency") or "usd").upper()
            body["amount"] = int(self._to_gateway_amount(int(params["amount"]), currency))
        # Protects the outbound call itself: a network-level retry of the same request must
        # not create a second refund at Stripe.
        key = self._gateway_idempotency_key("refund", payment_id, params)
        refund = await self._api.post(REFUNDS_PATH, body, idempotency_key=key)
        return create_success_response(data={"refund_id": refund["id"], "status": refund["status"]})

    async def handle_webhook(self, params: dict[str, Any]) -> dict[str, Any]:
        """Verify Stripe signature and dispatch Connect webhook events.

        Two endpoints deliver here with two different secrets (see class
        docstring); connect_webhook_secret is tried first since every instance
        configures it, platform_webhook_secret only if that fails and a
        platform secret is configured.
        """
        payload: bytes = params.get("payload", b"")
        signature: str = params.get("signature", "")

        if not self.connect_webhook_secret:
            raise KirakException("connect_webhook_secret not configured", code="CONNECT_WEBHOOK_SECRET_NOT_CONFIGURED", status_code=500)

        try:
            event = verify_webhook(payload, signature, self.connect_webhook_secret)
        except SignatureError as e:
            event = None
            if self.platform_webhook_secret:
                try:
                    event = verify_webhook(payload, signature, self.platform_webhook_secret)
                except SignatureError:
                    event = None
            if event is None:
                self.logger.warning(f"[CONNECT] Invalid webhook signature: {e}")
                raise KirakException(f"Invalid signature: {e}", code="INVALID_WEBHOOK_SIGNATURE", status_code=400)
        except Exception as e:
            raise KirakException(str(e), code="WEBHOOK_VERIFICATION_ERROR", status_code=400)

        event_id = event.get("id", "")
        # Per instance, as in StripeProvider: a stripe and a stripe_connect instance on one
        # account both receive the platform's events.
        service = f"{self.TYPE_NAME}:{self.instance_name}"
        if await self._kirak_event_already_processed(service, event_id):
            self.logger.info(f"[CONNECT] Duplicate webhook event skipped: {event_id}")
            return create_success_response(data={
                "message": "Duplicate event, already processed",
                "event_type": event["type"],
                "already_processed": True,
            })

        result = await self._dispatch_connect_event(event)
        if result.get("success") is False:
            raise KirakException(
                result.get("error", "Webhook event processing failed"),
                code="WEBHOOK_EVENT_PROCESSING_FAILED",
                status_code=500,
                details={"event_type": event["type"]},
            )
        result.setdefault("event_type", event["type"])
        result.pop("success", None)
        await self._kirak_mark_event_processed(service, event_id, event["type"])
        return create_success_response(data=result)

    # ------------------------------------------------------------------
    # Merchant onboarding
    # ------------------------------------------------------------------

    async def create_merchant_account(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Create a Stripe Express connected account for a merchant, then return the
        Stripe-hosted onboarding URL in one call.

        Express chosen over Standard because:
        - Stripe handles all KYC/identity verification
        - Platform controls payout timing
        - No need for merchant to have an existing Stripe account
        - Works well with application_fee_amount charge model
        """
        user_id = params.get("user_id")
        email = params.get("email", "")
        country = params.get("country", "US")

        if not user_id:
            raise KirakException("user_id is required", code="MISSING_USER_ID", status_code=400)

        # Idempotent: return existing account if already created
        existing = await self._get_merchant_account_by_user(user_id)
        if existing:
            link_result = await self.create_onboarding_link(
                {"stripe_account_id": existing["stripe_account_id"]}
            )
            return create_success_response(
                data={
                    "stripe_account_id": existing["stripe_account_id"],
                    "onboarding_complete": bool(existing.get("onboarding_complete")),
                    "charges_enabled": bool(existing.get("charges_enabled")),
                    "onboarding_url": link_result["data"]["url"],
                },
                message="Account already exists -- new onboarding link generated",
            )

        # Before Stripe: an invalid fee must not leave a connected account behind.
        fee_percent = self._requested_fee(params, required=False)

        try:
            account = await self._api.post(ACCOUNTS_PATH, {
                "type": "express",
                "country": country,
                "email": email or None,
                "capabilities": {
                    "card_payments": {"requested": True},
                    "transfers": {"requested": True},
                },
                "settings": {
                    "payouts": {"schedule": {"interval": "daily"}},
                },
                "metadata": {"user_id": str(user_id)},
            })
        except GatewayError as e:
            self.logger.error(f"[CONNECT] Account creation failed: {e}")
            raise

        await self._save_merchant_account({
            "user_id": user_id,
            "stripe_account_id": account["id"],
            "account_status": "pending",
            "onboarding_complete": False,
            "charges_enabled": account["charges_enabled"],
            "payouts_enabled": account["payouts_enabled"],
            "details_submitted": account["details_submitted"],
            "platform_fee_percent": fee_percent,
            "country": country,
            "account_meta": {"email": email},
        })
        self.logger.info(f"[CONNECT] Express account {account['id']} created for user {user_id}")

        link_result = await self.create_onboarding_link({"stripe_account_id": account["id"]})
        return create_success_response(data={
            "stripe_account_id": account["id"],
            "onboarding_complete": False,
            "charges_enabled": False,
            "onboarding_url": link_result["data"]["url"],
            "link_expires_at": link_result["data"]["expires_at"],
        })

    async def create_onboarding_link(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Generate a fresh Stripe-hosted onboarding link.

        Always call this to regenerate -- links expire after 1 hour.
        Use refresh_url as the endpoint that calls this again.
        """
        stripe_account_id = params.get("stripe_account_id")

        if not stripe_account_id:
            user_id = params.get("user_id")
            row = await self._get_merchant_account_by_user(user_id)
            if not row:
                raise KirakException(
                    "No connected account found. Call /connect/onboard first.",
                    code="MERCHANT_ACCOUNT_NOT_FOUND", status_code=404,
                )
            stripe_account_id = row["stripe_account_id"]

        try:
            link = await self._api.post(ACCOUNT_LINKS_PATH, {
                "account": stripe_account_id,
                "refresh_url": self.refresh_url,
                "return_url": self.return_url,
                "type": "account_onboarding",
            })
        except GatewayError as e:
            # Re-coded rather than left as STRIPE_ERROR: a caller tells a failed onboarding
            # link apart from any other Stripe refusal by this code.
            raise GatewayError("CONNECT_LINK_ERROR", str(e), e.kind, details=e.details, reason=e.reason) from e
        self.logger.info(f"[CONNECT] Onboarding link generated for {stripe_account_id}")
        return create_success_response(data={
            "url": link["url"],
            "expires_at": link["expires_at"],
            "stripe_account_id": stripe_account_id,
        })

    async def get_account_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Fetch live account status from Stripe and sync it to the DB.

        Poll this after the merchant returns from onboarding, but prefer the
        account.updated webhook for real-time updates.
        """
        user_id = params.get("user_id")
        stripe_account_id = params.get("stripe_account_id")

        if not stripe_account_id:
            row = await self._get_merchant_account_by_user(user_id)
            if not row:
                raise KirakException("No connected account found", code="MERCHANT_ACCOUNT_NOT_FOUND", status_code=404)
            stripe_account_id = row["stripe_account_id"]

        account = await self._api.get(f"{ACCOUNTS_PATH}/{stripe_account_id}")

        onboarding_complete = account["details_submitted"] and account["charges_enabled"]
        await self._update_merchant_account_status(stripe_account_id, {
            "charges_enabled": account["charges_enabled"],
            "payouts_enabled": account["payouts_enabled"],
            "details_submitted": account["details_submitted"],
            "onboarding_complete": onboarding_complete,
            "account_status": "active" if account["charges_enabled"] else "pending",
        })

        return create_success_response(data={
            "stripe_account_id": stripe_account_id,
            "charges_enabled": account["charges_enabled"],
            "payouts_enabled": account["payouts_enabled"],
            "details_submitted": account["details_submitted"],
            "onboarding_complete": onboarding_complete,
            "account_status": "active" if account["charges_enabled"] else "pending",
        })

    async def update_merchant_fee(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Persist a merchant's own platform fee rate (platform_fee_percent, 0 to 100).

        Call this whenever the app's pricing for that merchant changes, e.g. from an
        after_webhook hook on subscription_renewed / subscription_cancelled.
        """
        user_id = self._required_param(params, "user_id")

        fee_percent = self._requested_fee(params, required=True)
        if not await self._get_merchant_account_by_user(user_id):
            # An admin tool must not be told a fee was set for a merchant that does not exist.
            raise KirakException("No connected account found", code="MERCHANT_ACCOUNT_NOT_FOUND", status_code=404)

        try:
            await self._kirak_update("merchant_accounts",
                where={"user_id": user_id},
                data={"platform_fee_percent": fee_percent},
            )
            self.logger.info(f"[CONNECT] Fee updated: user={user_id} fee={fee_percent}%")
            return create_success_response(data={"user_id": user_id, "platform_fee_percent": fee_percent})
        except Exception as e:
            self.logger.error(f"[CONNECT] Fee update error: {e}", exc_info=True)
            raise KirakException("Could not update the merchant fee", code="FEE_UPDATE_ERROR", status_code=500)

    # ------------------------------------------------------------------
    # Merchant resolution and platform fee -- shared by checkout and off-session
    # ------------------------------------------------------------------

    def _requested_fee(self, params: dict[str, Any], *, required: bool) -> float:
        """params' platform_fee_percent, or the instance default when it is optional and absent."""
        value = params.get("platform_fee_percent")
        if value is None and not required:
            return self.platform_fee_percent
        fee = _valid_fee_percent(value)
        if fee is None:
            raise KirakException(
                "platform_fee_percent must be a number from 0 to 100",
                code="INVALID_PLATFORM_FEE", status_code=400,
            )
        return fee

    def _merchant_fee_percent(self, merchant_row: dict[str, Any]) -> float:
        """The merchant's stored fee (a percent, e.g. 7.5), or the instance default without one."""
        stored = merchant_row.get("platform_fee_percent")
        return self.platform_fee_percent if stored is None else float(stored)

    def _application_fee(self, merchant_row: dict[str, Any], total: int) -> int:
        return round(total * self._merchant_fee_percent(merchant_row) / 100)

    async def _active_merchant(self, params: dict[str, Any]) -> dict[str, Any]:
        merchant_user_id = params.get("merchant_user_id")
        stripe_account_id = params.get("stripe_account_id")
        if not merchant_user_id and not stripe_account_id:
            raise KirakException(
                "merchant_user_id or stripe_account_id is required",
                code="MISSING_MERCHANT_IDENTIFIER", status_code=400,
            )
        merchant_row = await self._resolve_merchant(merchant_user_id, stripe_account_id)
        if not merchant_row:
            raise KirakException("Merchant has no connected account", code="MERCHANT_NOT_CONNECTED", status_code=404)
        if not merchant_row.get("charges_enabled"):
            raise KirakException(
                "Merchant account is not yet activated. Onboarding must be completed first.",
                code="MERCHANT_NOT_ACTIVATED", status_code=403,
            )
        return merchant_row

    # ------------------------------------------------------------------
    # Off-session charges (destination charge with the merchant's platform fee)
    # ------------------------------------------------------------------

    async def charge_off_session(self, params: dict[str, Any]) -> dict[str, Any]:
        # Resolve the merchant and compute the destination-charge fee before calling
        # super() (which writes the PENDING row first): an unknown/inactive merchant,
        # or a merchant row with no stripe_account_id, must not leave a row behind.
        merchant_row = await self._active_merchant(params)
        # The fee is a percentage of Kirak's own amount, like every other amount in
        # the API; only the value sent to Stripe (gateway_fee) is converted (F1c).
        currency = params["currency"].upper()
        application_fee = self._application_fee(merchant_row, params["amount"])
        gateway_fee = int(self._to_gateway_amount(application_fee, currency))
        connect_extra = {
            "application_fee_amount": gateway_fee,
            "transfer_data": {"destination": merchant_row["stripe_account_id"]},
        }
        return await super().charge_off_session(dict(params, _connect_extra=connect_extra))

    async def _off_session_extra(self, params: dict[str, Any]) -> dict[str, Any]:
        return params["_connect_extra"]

    # ------------------------------------------------------------------
    # Connect checkout with platform fee
    # ------------------------------------------------------------------

    async def _create_connect_checkout(self, params: dict[str, Any]) -> dict[str, Any]:
        """
        Create a Stripe Checkout Session using destination charges.

        Session is created on the PLATFORM account (no stripe_account= param).
        Stripe routes the net amount to the merchant via transfer_data.destination.
        application_fee_amount stays on the platform.

        Money flow:
            Customer pays -> lands on platform account
            application_fee_amount -> kept by platform (the merchant's platform_fee_percent)
            transfer_data.destination -> net moves to merchant's Express account
        """
        user_id = params.get("user_id")
        customer_email = params.get("customer_email", "")

        # Before the merchant lookup and the PENDING row: a refused URL must leave nothing behind.
        success_to = self._absolute_redirect(self.success_url, "success_url")
        cancel_to = self._absolute_redirect(self.cancel_url, "cancel_url")

        # Resolve merchant account -- merchant_user_id identifies the connected
        # merchant; user_id stays the customer identity used on the transaction.
        merchant_row = await self._active_merchant(params)
        stripe_account_id = merchant_row["stripe_account_id"]

        db_tid = None
        try:
            currency = params.get("currency", "usd").lower()
            # amount/total and application_fee stay in Kirak's ISO minor units for the
            # stored row, ipn_dump and the response, like every other amount in the API;
            # only the values Stripe itself receives (gateway_amount, gateway_fee) are
            # converted (F1c).
            amount = int(params["amount"])
            gateway_amount = int(self._to_gateway_amount(amount, currency.upper()))
            quantity = int(params.get("quantity", 1))
            total = amount * quantity

            # A ratio here for the metadata/logging below; stored as a percent.
            fee_percent = self._merchant_fee_percent(merchant_row) / 100
            application_fee = self._application_fee(merchant_row, total)
            gateway_fee = int(self._to_gateway_amount(application_fee, currency.upper()))

            # Persist pending transaction before creating Stripe session, with the random
            # reference the session's idempotency key is derived from
            ref = self._new_kirak_ref()
            saved = await self._save_transaction({
                "user_id": user_id,
                "payment_email": customer_email,
                "payment_status": "pending",
                "transaction_type": params.get("type", "one_time"),
                "quantity": quantity,
                # The unit amount, next to quantity, as every provider stores it: the
                # amount check and refund totals take amount x quantity.
                "amount": amount,
                "net_amount": amount,
                "currency": currency.upper(),
                "transaction_id": None,
                # e.g. recovers_transaction_id on a recovery checkout for an off-session charge
                "payment_meta": {**(params.get("payment_meta") or {}), KIRAK_REF_KEY: ref},
                "ipn_dump": {
                    "stripe_account_id": stripe_account_id,
                    "application_fee_amount": application_fee,
                    "fee_percent": fee_percent,
                },
            })
            if not saved["success"]:
                raise KirakException("Failed to save transaction", code="TRANSACTION_SAVE_FAILED", status_code=500)
            db_tid = saved["transaction_id"]

            separator = "&" if "?" in success_to else "?"
            checkout_params: dict[str, Any] = {
                "payment_method_types": ["card"],
                "line_items": [{
                    "price_data": {
                        "currency": currency,
                        "unit_amount": gateway_amount,
                        "product_data": {
                            "name": params["name"],
                            **( {"description": desc} if (desc := params.get("description", "")) else {} ),
                        },
                    },
                    "quantity": quantity,
                }],
                "mode": "payment",
                "payment_intent_data": {
                    "application_fee_amount": gateway_fee,
                    "transfer_data": {"destination": stripe_account_id},
                },
                "success_url": f"{success_to}{separator}tid={db_tid}",
                "cancel_url": cancel_to,
                "metadata": {
                    "user_id": str(user_id),
                    "db_transaction_id": str(db_tid),
                    "stripe_account_id": stripe_account_id,
                    "application_fee_amount": str(application_fee),
                    "fee_percent": str(round(fee_percent * 100, 1)),
                    "payment_type": "connect_checkout",
                },
            }
            # Complements Payments.connect_checkout's own idempotency_key replay (which only
            # short-circuits before the provider is called at all) by also protecting this
            # outbound call from a network-level retry.
            key = self._gateway_idempotency_key("checkout", ref, params)
            session = await self._api.post(CHECKOUT_SESSIONS_PATH, checkout_params, idempotency_key=key)

            # Raises on failure, so the URL is never returned: the webhook completes only
            # the row holding this session's id.
            await self._kirak_update("transactions", where={"id": db_tid}, data={
                "transaction_id": session["id"],
                "payment_status": "pending",
                "ipn_dump": {
                    "session_id": session["id"],
                    "checkout_url": session["url"],
                    "stripe_account_id": stripe_account_id,
                    "application_fee_amount": application_fee,
                    "fee_percent": fee_percent,
                },
            })

            self.logger.info(
                f"[CONNECT] Checkout {session['id']} | account={stripe_account_id} "
                f"| total={total} | fee={application_fee} ({fee_percent * 100:.1f}%)"
            )
            return create_success_response(data={
                "url": session["url"],
                "session_id": session["id"],
                "transaction_id": db_tid,
                "reference": ref,
                "application_fee_amount": application_fee,
                "fee_percent": round(fee_percent * 100, 1),
            })
        except GatewayError as e:
            # Before the KirakException arm: a GatewayError is one, and letting it through
            # there would leave the row PENDING for good. The buyer never got a checkout URL,
            # so nothing can be paid on this row.
            await self._fail_initiate(db_tid, e)
            raise
        except KirakException:
            raise
        except Exception as e:
            await self._fail_initiate(db_tid, e)
            raise self._gateway_error("CHECKOUT_ERROR", e)

    # ------------------------------------------------------------------
    # Webhook dispatch
    # ------------------------------------------------------------------

    async def _dispatch_connect_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_type: str = event["type"]
        event_data: dict = event["data"]["object"]
        self.logger.debug(f"[CONNECT] Event: {event_type}")

        handlers = {
            "account.updated": self._on_account_updated,
            "account.application.deauthorized": self._on_account_deauthorized,
            "checkout.session.completed": self._on_connect_checkout_completed,
            "checkout.session.async_payment_succeeded": self._on_connect_checkout_completed,
            "checkout.session.async_payment_failed": self._on_connect_checkout_async_failed,
            "charge.refunded": self._on_charge_refunded,
            **self._saved_method_handlers(),
        }
        handler = handlers.get(event_type)
        if not handler:
            self.logger.info(f"[CONNECT] No handler for: {event_type}")
            return {"success": True, "message": f"Unhandled event: {event_type}"}
        if event_type == "account.application.deauthorized":
            # data.object is the Application (ca_...); the connected account is event.account.
            return await handler(event)
        return await handler(event_data)

    async def _on_account_updated(self, account: dict[str, Any]) -> dict[str, Any]:
        """
        Primary signal that a merchant completed (or lost) onboarding.
        Fires whenever ANY field on the connected account changes.
        Check charges_enabled to determine if the merchant is live.
        """
        try:
            stripe_account_id: str = account["id"]
            charges_enabled: bool = account.get("charges_enabled", False)
            payouts_enabled: bool = account.get("payouts_enabled", False)
            details_submitted: bool = account.get("details_submitted", False)
            onboarding_complete: bool = details_submitted and charges_enabled

            await self._update_merchant_account_status(stripe_account_id, {
                "charges_enabled": charges_enabled,
                "payouts_enabled": payouts_enabled,
                "details_submitted": details_submitted,
                "onboarding_complete": onboarding_complete,
                "account_status": "active" if charges_enabled else "pending",
            })

            self.logger.info(
                f"[CONNECT] account.updated {stripe_account_id} | "
                f"charges={charges_enabled} | complete={onboarding_complete}"
            )
            return {
                "success": True,
                "message": "Merchant account status updated",
                "stripe_account_id": stripe_account_id,
                "charges_enabled": charges_enabled,
                "onboarding_complete": onboarding_complete,
            }
        except Exception as e:
            self.logger.error(f"[CONNECT] account.updated handler error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_connect_checkout_completed(self, session: dict[str, Any]) -> dict[str, Any]:
        """Handle checkout.session.completed of a platform-account session (a
        connect_checkout destination charge, or a saved-method setup)."""
        try:
            if session.get("mode") == "setup":
                if (session.get("metadata") or {}).get(SETUP_METADATA_KEY) != "1":
                    return {"success": True, "message": "Setup session not started by Kirak"}
                return await self._on_setup_session_completed(session)

            metadata = session.get("metadata", {})
            db_tid = parse_uuid(metadata.get("db_transaction_id"))

            # Only process sessions created by this platform (have our metadata); any
            # other is acknowledged without an event.
            if not db_tid:
                return dict(FOREIGN_RESULT)

            row = await self._own_checkout_row(db_tid, session.get("id"))
            if row is None:
                return dict(OTHER_INSTANCE_RESULT)
            stripe_account_id = metadata.get("stripe_account_id", "")
            email = (
                session.get("customer_details", {}).get("email")
                or session.get("customer_email")
                or ""
            )
            payment_intent = session.get("payment_intent")

            status_map = {"paid": "completed", "unpaid": "pending", "no_payment_required": "completed"}
            payment_status = status_map.get(session.get("payment_status", ""), "processing")

            ipn_dump = {
                "session_id": session.get("id"),
                "stripe_transaction_id": payment_intent,
                "stripe_account_id": stripe_account_id,
                "customer_email": email,
                "amount_total": session.get("amount_total"),
                "currency": session.get("currency"),
                "application_fee_amount": metadata.get("application_fee_amount"),
                "fee_percent": metadata.get("fee_percent"),
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            if session.get("payment_status") == "paid":
                currency = (session.get("currency") or "").upper() or None
                mismatch = await self._amount_mismatch(
                    row, self._from_gateway_amount_lenient(session.get("amount_subtotal"), currency), currency,
                    {"transaction_id": payment_intent, "ipn_dump": ipn_dump},
                )
                if mismatch:
                    return mismatch
            recorded = await self._update_transaction_complete(db_tid, {
                "stripe_transaction_id": payment_intent,
                "payment_status": payment_status,
                "ipn_dump": ipn_dump,
            }, email, once=payment_status == "completed")
            if not recorded["success"]:
                return recorded

            self.logger.info(
                f"[CONNECT] Checkout completed | tid={db_tid} | "
                f"status={payment_status} | account={stripe_account_id}"
            )
            result: dict[str, Any] = {
                "success": True,
                "message": "Connect checkout completed",
                "transaction_id": db_tid,
                "payment_status": payment_status,
                "user_id": row.get("user_id"),
            }
            if payment_status == "completed" and session.get("currency"):
                result["currency"] = session["currency"].upper()
            if recorded.get("first") is False:
                result["already_processed"] = True
            if payment_status != "completed":
                # Not paid yet (e.g. a bank debit): the money arrives later as async_payment_succeeded
                # or async_payment_failed, so this event must not run the completed hook.
                result["event_type"] = "checkout.session.awaiting_payment"
            return result
        except Exception as e:
            self.logger.error(f"[CONNECT] checkout.completed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_connect_checkout_async_failed(self, session: dict[str, Any]) -> dict[str, Any]:
        """A delayed payment method (e.g. a bank debit) was declined after checkout."""
        try:
            db_tid = parse_uuid(session.get("metadata", {}).get("db_transaction_id"))
            if not db_tid:
                return dict(FOREIGN_RESULT)
            if await self._own_checkout_row(db_tid, session.get("id")) is None:
                return dict(OTHER_INSTANCE_RESULT)
            await self.update_unless_settled(db_tid, {
                "payment_status": "failed",
                "ipn_dump": {"session_id": session.get("id"), "failed_at": datetime.now(timezone.utc).isoformat()},
            })
            return {"success": True, "message": "Asynchronous payment failed", "transaction_id": db_tid, "payment_status": "failed"}
        except Exception as e:
            self.logger.error(f"[CONNECT] checkout.async_payment_failed error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _on_account_deauthorized(self, event: dict[str, Any]) -> dict[str, Any]:
        """Merchant disconnected from the platform -- disable their account. The event
        (not its data.object, an Application) names the connected account."""
        try:
            stripe_account_id = event.get("account") or ""
            if not stripe_account_id:
                raise ValueError("account.application.deauthorized without an account")
            await self._kirak_update("merchant_accounts",
                where={"stripe_account_id": stripe_account_id},
                data={
                    "account_status":      "DEAUTHORIZED",
                    "charges_enabled":     False,
                    "onboarding_complete": False,
                },
            )
            self.logger.info(f"[CONNECT] Account deauthorized: {stripe_account_id}")
            return {
                "success": True,
                "message": "Merchant account deauthorized",
                "stripe_account_id": stripe_account_id,
            }
        except Exception as e:
            self.logger.error(f"[CONNECT] deauthorized error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    # ------------------------------------------------------------------
    # DB helpers -- all routed through CRUD engine so hooks fire
    # ------------------------------------------------------------------

    async def _resolve_merchant(
        self, merchant_user_id: Any, stripe_account_id: Optional[str]
    ) -> Optional[dict[str, Any]]:
        if stripe_account_id:
            return await self._get_merchant_account_by_stripe_id(stripe_account_id)
        if merchant_user_id:
            return await self._get_merchant_account_by_user(merchant_user_id)
        return None

    async def _save_merchant_account(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await self._kirak_create("merchant_accounts", {
                "user_id":              data["user_id"],
                "stripe_account_id":    data["stripe_account_id"],
                "account_status":       data["account_status"],
                "onboarding_complete":  data["onboarding_complete"],
                "charges_enabled":      data["charges_enabled"],
                "payouts_enabled":      data["payouts_enabled"],
                "details_submitted":    data["details_submitted"],
                "platform_fee_percent": data["platform_fee_percent"],
                "country":              data["country"],
                "account_meta":         data.get("account_meta", {}),
            })
            mid = result.get("data", {}).get("id")
            return {"success": True, "id": mid}
        except Exception as e:
            self.logger.error(f"[CONNECT] Save merchant error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _get_merchant_account_by_user(self, user_id: Any) -> Optional[dict[str, Any]]:
        if not user_id:
            return None
        try:
            rows = await self._kirak_fetch("merchant_accounts", {"user_id": user_id}, 1)
            return rows[0] if rows else None
        except Exception as e:
            self.logger.error(f"[CONNECT] Get merchant by user error: {e}", exc_info=True)
            return None

    async def _get_merchant_account_by_stripe_id(
        self, stripe_account_id: str
    ) -> Optional[dict[str, Any]]:
        try:
            rows = await self._kirak_fetch("merchant_accounts", {"stripe_account_id": stripe_account_id}, 1)
            return rows[0] if rows else None
        except Exception as e:
            self.logger.error(f"[CONNECT] Get merchant by stripe ID error: {e}", exc_info=True)
            return None

    async def _update_merchant_account_status(
        self, stripe_account_id: str, data: dict[str, Any]
    ) -> None:
        try:
            await self._kirak_update("merchant_accounts",
                where={"stripe_account_id": stripe_account_id},
                data={
                    "charges_enabled":     data.get("charges_enabled", False),
                    "payouts_enabled":     data.get("payouts_enabled", False),
                    "details_submitted":   data.get("details_submitted", False),
                    "onboarding_complete": data.get("onboarding_complete", False),
                    "account_status":      data.get("account_status", "pending"),
                },
            )
        except Exception as e:
            self.logger.error(f"[CONNECT] Update merchant status error: {e}", exc_info=True)

    async def _save_transaction(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await self._kirak_create("transactions", {
                "user_id":          data["user_id"],
                "payment_email":    data.get("payment_email", ""),
                "payment_status":   data["payment_status"],
                "transaction_id":   data.get("transaction_id"),
                "transaction_type": data["transaction_type"],
                "subscription_id":  data.get("subscription_id"),
                "quantity":         data.get("quantity", 1),
                "amount":           data["amount"],
                "net_amount":       data["net_amount"],
                "currency":         data.get("currency"),
                "payment_service":  self.instance_name,
                "payment_meta":     data.get("payment_meta", {}),
                "ipn_dump":         data.get("ipn_dump", {}),
            })
            tid = result.get("data", {}).get("id")
            self.logger.info(f"[CONNECT] Transaction saved id={tid}")
            return {"success": True, "transaction_id": tid}
        except Exception as e:
            self.logger.error(f"[CONNECT] Save transaction error: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    async def _update_transaction(self, tid: str, data: dict[str, Any]) -> None:
        try:
            await self._kirak_update("transactions",
                where={"id": tid},
                data={
                    "transaction_id": data.get("stripe_transaction_id", ""),
                    "payment_status": data.get("payment_status", "pending"),
                    "ipn_dump":       data.get("ipn_dump", {}),
                },
            )
        except Exception as e:
            self.logger.error(f"[CONNECT] Update transaction error id={tid}: {e}", exc_info=True)

    async def _update_transaction_complete(
        self, tid: str, data: dict[str, Any], email: str = "", once: bool = False
    ) -> dict[str, Any]:
        """Write the transaction. With once=True the write only happens if the payment was
        not already completed, and the result carries "first" (see claim_completion)."""
        try:
            update_data: dict[str, Any] = {
                "payment_status": data.get("payment_status", "completed"),
                "ipn_dump":       data.get("ipn_dump", {}),
            }
            if email:
                update_data["payment_email"] = email
            if data.get("stripe_transaction_id"):
                # See StripeProvider._update_transaction_complete: the row is created
                # with the checkout session id in transaction_id, and needs the real
                # payment_intent for a later refund/dispute lookup to find it.
                update_data["transaction_id"] = data["stripe_transaction_id"]
            if once:
                return {"success": True, "first": await self.claim_completion(tid, update_data)}
            await self._kirak_update("transactions", where={"id": tid}, data=update_data)
            return {"success": True}
        except Exception as e:
            self.logger.error(f"[CONNECT] Complete transaction error id={tid}: {e}", exc_info=True)
            return {"success": False, "error": str(e)}
