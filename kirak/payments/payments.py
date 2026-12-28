# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Payments module - named, lazily created provider instances."""

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..core.base_module import BaseModule
from ..core.providers import ProviderSet
from kirak.core.context import as_system
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.http import GatewayError
from .providers.base import PaymentProvider
from .providers.capabilities import SupportsPaymentMethods
from .providers.registry import create_payments_registry
from .router import get_router
from .utils.constants import (
    DEFAULT_CANCEL_URL, DEFAULT_CONNECT_REFRESH_URL, DEFAULT_CONNECT_RETURN_URL, DEFAULT_SUCCESS_URL,
    RETURN_URL_SETTINGS, SUBSCRIPTION_ACTIVE, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_PAUSED,
    SUBSCRIPTION_TRIALING, SUBSCRIPTION_UNPAID,
)

CONNECT_PROVIDER_TYPE = "stripe_connect"
ENV_PREFIX = "KIRAK_PAYMENT"
# Webhook dedup records: kept this long by default, and never less than the minimum,
# which is well past the longest gateway retry window (a few days).
WEBHOOK_EVENT_RETENTION_DAYS = 30
MIN_WEBHOOK_EVENT_RETENTION_DAYS = 7
# The hook where an app sets prices on the server; startup warns when none is registered.
PRICE_HOOK = "before_initiate_payment"
# Subscription statuses that can still charge the user; they block an account close.
BILLING_SUBSCRIPTION_STATUSES = (
    SUBSCRIPTION_ACTIVE, SUBSCRIPTION_TRIALING, SUBSCRIPTION_PAST_DUE, SUBSCRIPTION_UNPAID, SUBSCRIPTION_PAUSED,
)
ACCOUNT_ROW_LIMIT = 1000


def _with_connect_defaults(config: dict[str, Any]) -> dict[str, Any]:
    """A stripe_connect config with its onboarding URLs, so they are made absolute like the rest."""
    if str(config.get("type", "")).strip().lower() != CONNECT_PROVIDER_TYPE:
        return config
    return {"refresh_url": DEFAULT_CONNECT_REFRESH_URL, "return_url": DEFAULT_CONNECT_RETURN_URL, **config}


def _absolute_return_urls(config: dict[str, Any], base_url: str) -> dict[str, Any]:
    """config with each return URL that is a path ("/payment/success") prefixed with base_url.
    Without base_url a path stays as it is, and a gateway that needs an absolute URL refuses it."""
    if not base_url:
        return config
    for key in RETURN_URL_SETTINGS:
        url = config.get(key)
        if isinstance(url, str) and url.startswith("/") and not url.startswith("//"):
            config[key] = f"{base_url.rstrip('/')}{url}"
    return config


class Payments(BaseModule):
    """
    Payments module with named, lazily created provider instances.

    kirak.json declares the active instances and the default:

        "payments": {
            "default_provider": "stripe",
            "providers": {
                "stripe":   {"type": "stripe"},
                "razorpay": {"type": "razorpay"}
            }
        }

    Provider packages (stripe, razorpay, square) are imported only when an
    instance is first used. Secrets come from KIRAK_PAYMENT_<INSTANCE>_<FIELD>.

    Usage:
        result = await payments.initiate_payment({
            'user_id': '123',
            'amount': 1000,
            'currency': 'USD',
            'name': 'Pro Plan',
            'type': 'one_time',
            'provider': 'razorpay',   # optional - omitted means default_provider
        })
    """

    def __init__(self, db_pool: Any = None, auth: Any = None, kirak: Any = None, kirak_instance: Any = None):
        super().__init__(db_pool=db_pool, auth=auth, slug="payments")
        self._kirak = kirak  # CrudEngine -- use this for all domain data operations
        self._kirak_instance = kirak_instance  # Full Kirak instance -- for manifest access
        self._registry = create_payments_registry()
        self._providers = self._build_provider_set()

    def _setup_module(self) -> None:
        self.model_name = "payments"
        self.slug = "payments"
        self._default_model = "payments"

        from .operations.billing_portal import _get_billing_portal
        from .operations.capabilities import (
            _cancel_subscription,
            _get_dispute,
            _list_providers,
            _pause_subscription,
            _resume_subscription,
            _submit_dispute_evidence,
            _update_subscription,
        )
        from .operations.plan_catalog import _ensure_plan
        from .operations.connect import (
            _connect_checkout,
            _create_onboarding_link,
            _get_merchant_status,
            _onboard_merchant,
            _update_merchant_fee,
        )
        from .operations.initiate_payment import _initiate_payment
        from .operations.payment_methods import (
            _attach_payment_method,
            _charge_off_session,
            _detach_payment_method,
            _list_payment_methods,
            _set_default_payment_method,
            _setup_payment_method,
        )
        from .operations.refund_payment import _refund_payment
        from .operations.verify_payment import _verify_payment
        from .operations.webhook import _webhook

        self.operations = {
            "_initiate_payment": _initiate_payment,
            "_verify_payment": _verify_payment,
            "_refund_payment": _refund_payment,
            "_get_billing_portal": _get_billing_portal,
            "_onboard_merchant": _onboard_merchant,
            "_create_onboarding_link": _create_onboarding_link,
            "_get_merchant_status": _get_merchant_status,
            "_connect_checkout": _connect_checkout,
            "_update_merchant_fee": _update_merchant_fee,
            "_webhook": _webhook,
            "_cancel_subscription": _cancel_subscription,
            "_update_subscription": _update_subscription,
            "_pause_subscription": _pause_subscription,
            "_resume_subscription": _resume_subscription,
            "_get_dispute": _get_dispute,
            "_submit_dispute_evidence": _submit_dispute_evidence,
            "_ensure_plan": _ensure_plan,
            "_setup_payment_method": _setup_payment_method,
            "_attach_payment_method": _attach_payment_method,
            "_list_payment_methods": _list_payment_methods,
            "_detach_payment_method": _detach_payment_method,
            "_set_default_payment_method": _set_default_payment_method,
            "_charge_off_session": _charge_off_session,
            "_list_providers": _list_providers,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_provider_set(self) -> ProviderSet:
        from kirak.core.manifest import PaymentsManifest
        has_manifest = self._kirak_instance and hasattr(self._kirak_instance, "manifest")
        manifest = self._kirak_instance.manifest.payments if has_manifest else PaymentsManifest()
        base_url = (getattr(self._kirak_instance.manifest, "base_url", "") or "") if has_manifest else ""
        # Module-level redirect URLs are defaults; an instance entry overrides them.
        defaults = {
            "success_url": manifest.success_url or DEFAULT_SUCCESS_URL,
            "cancel_url": manifest.cancel_url or DEFAULT_CANCEL_URL,
        }
        configs = {
            name: _absolute_return_urls(_with_connect_defaults({**defaults, **cfg}), base_url)
            for name, cfg in manifest.providers.items()
        }
        return ProviderSet(
            self._registry,
            manifest.default_provider,
            configs,
            module=self,
            env_prefix=ENV_PREFIX,
        )

    def provider_sets(self) -> list:
        return [self._providers]

    def register_provider(self, type_name: str, cls: Optional[type] = None) -> Any:
        """
        Register a custom PaymentProvider subclass under a type name, usable as
        "type" in kirak.json. Call from on_kirak_ready. Omit cls to use as a decorator.
        """
        return self._registry.register(type_name, cls)

    def _get_provider(self, name: Optional[str] = None) -> Any:
        """Return the named provider instance, or the default when name is None."""
        return self._providers.get(name)

    def list_provider_capabilities(self) -> dict[str, Any]:
        """Each configured instance's name, type, and capability names -- so a
        caller/UI can check what's available before calling a capability-gated
        operation instead of finding out from a 501.

        Includes "billing_portal", "connect", "payment_method_setup" and
        "payment_method_attach", none of which is one of the ABC mixins in
        providers/capabilities.py: billing_portal is detected by an override of
        PaymentProvider's default, connect by the provider's own stripe_connect
        TYPE_NAME, and payment_method_setup/payment_method_attach by an override
        of SupportsPaymentMethods' optional defaults.
        """
        providers = []
        for name in self._providers.names:
            try:
                provider = self._get_provider(name)
            except KirakException as e:
                # One instance that cannot load (its SDK extra not installed, a missing
                # secret) must not hide the ones that work.
                self.logger.error(f"[PAYMENTS] provider '{name}' cannot be loaded: {e.message}")
                providers.append({"name": name, "type": None, "capabilities": [], "error": e.code})
                continue
            caps = set(provider.capabilities)
            if type(provider).get_billing_portal is not PaymentProvider.get_billing_portal:
                caps.add("billing_portal")
            if provider.TYPE_NAME == CONNECT_PROVIDER_TYPE:
                caps.add("connect")
            if isinstance(provider, SupportsPaymentMethods):
                if type(provider).start_payment_method_setup is not SupportsPaymentMethods.start_payment_method_setup:
                    caps.add("payment_method_setup")
                if type(provider).attach_payment_method is not SupportsPaymentMethods.attach_payment_method:
                    caps.add("payment_method_attach")
            providers.append({"name": name, "type": provider.TYPE_NAME, "capabilities": sorted(caps)})
        return create_success_response(data={"providers": providers})

    @property
    def require_auth(self) -> bool:
        """True when the operations enforce caller ownership (kirak.json payments.require_auth)."""
        if self._kirak_instance and hasattr(self._kirak_instance, "manifest"):
            return bool(self._kirak_instance.manifest.payments.require_auth)
        return True

    @property
    def plan_catalog(self) -> bool:
        """True when ensure_plan may create gateway plans (kirak.json payments.plan_catalog)."""
        if self._kirak_instance and hasattr(self._kirak_instance, "manifest"):
            return bool(getattr(self._kirak_instance.manifest.payments, "plan_catalog", False))
        return False

    async def prune_webhook_events(self, older_than_days: int = WEBHOOK_EVENT_RETENTION_DAYS) -> int:
        """Delete the webhook dedup records older than older_than_days and return how many
        went. Each processed webhook leaves one row in payments_webhook_events so a
        redelivery is recognized; nothing else removes them. Gateways retry for up to a
        few days, so fewer than MIN_WEBHOOK_EVENT_RETENTION_DAYS is refused: a pruned
        event that is redelivered is processed again (completions and refunds are still
        recorded once, but after_webhook runs again). Call it from a scheduled job."""
        if older_than_days < MIN_WEBHOOK_EVENT_RETENTION_DAYS:
            raise KirakException(
                f"older_than_days must be at least {MIN_WEBHOOK_EVENT_RETENTION_DAYS}",
                code="INVALID_PARAMS", status_code=400,
            )
        # Naive UTC: created_at is TIMESTAMP/DATETIME without a time zone, and asyncpg
        # refuses a timezone-aware value for it (MySQL accepts either).
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).replace(tzinfo=None)
        with as_system():
            result = await self._kirak.destroy("webhook_events", {"created_at__lt": cutoff})
        return int(((result or {}).get("data") or {}).get("deleted_count") or 0)

    async def check_account_close(self, user_id: Any) -> None:
        """A subscription that can still bill, or a merchant account (payouts owed), keeps the
        account open: the app cancels or settles them first. Kirak does not cancel at the
        providers itself; a cancel that half failed would leave a deleted user being billed."""
        with as_system():
            subscriptions = (await self._kirak.fetch("subscriptions", {"user_id": user_id}, limit=ACCOUNT_ROW_LIMIT)).get("data") or []
            merchants = (await self._kirak.fetch("merchant_accounts", {"user_id": user_id}, limit=1)).get("data") or []
        billing = [s["subscription_id"] for s in subscriptions if str(s.get("status") or "").lower() in BILLING_SUBSCRIPTION_STATUSES]
        # The messages are meant to be shown to the user as they are.
        if billing:
            raise KirakException("You have active subscriptions. Cancel them first, then close your account again.",
                                 code="ACTIVE_SUBSCRIPTION", status_code=409, details={"subscription_ids": billing})
        if merchants:
            raise KirakException("You have a merchant account. Settle and remove it first, then close your account again.",
                                 code="ACTIVE_MERCHANT_ACCOUNT", status_code=409)

    async def purge_account(self, user_id: Any) -> None:
        """Customer and payment method records go. Transactions, refunds and subscriptions stay:
        they are financial records the law requires to be kept, and evidence in disputes."""
        with as_system():
            await self._kirak.destroy("payment_methods", {"user_id": user_id})
            await self._kirak.destroy("payment_customers", {"user_id": user_id})

    def validate_startup(self) -> None:
        if not self.hooks.get(self.model_name, {}).get(PRICE_HOOK):
            # Not enforced, an app may take prices from the client on purpose.
            self._logger.warning(
                f"No {PRICE_HOOK} hook is registered: a one-time payment's amount, currency and "
                "quantity, and the plan a subscription names, are what the client sent. Set them "
                "in that hook (docs/modules/payments.md, \"Set the price on the server\")."
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def initiate_payment(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return await self.dispatch(self.model_name, "initiate_payment", params)

    async def verify_payment(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return await self.dispatch(self.model_name, "verify_payment", params)

    async def refund_payment(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return await self.dispatch(self.model_name, "refund_payment", params)

    async def get_billing_portal(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """
        Create a Stripe Customer Portal session URL.
        The subscriber can view invoices, update payment method, or cancel
        their subscription from the portal. Cancellation triggers the
        customer.subscription.deleted webhook, reported to after_webhook hooks as
        the subscription_cancelled event.
        """
        return await self.dispatch(self.model_name, "get_billing_portal", params)

    async def list_providers(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """list_provider_capabilities for an identified caller (GET /payments/providers)."""
        return await self.dispatch(self.model_name, "list_providers", params or {})

    async def handle_webhook(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """
        Verify and process a gateway webhook. Fires before_webhook (raw, unverified params)
        and after_webhook; the result's data carries the provider-neutral "event" name.
        """
        return await self.dispatch(self.model_name, "webhook", params)

    # ------------------------------------------------------------------
    # Capability-gated: subscription lifecycle, pause, disputes
    # ------------------------------------------------------------------

    async def cancel_subscription(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Cancel an existing subscription. Raises NOT_SUPPORTED (501) unless the resolved
        provider implements SupportsCancelSubscription."""
        return await self.dispatch(self.model_name, "cancel_subscription", params)

    async def update_subscription(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Change an existing subscription's plan or quantity. Raises NOT_SUPPORTED (501)
        unless the resolved provider implements SupportsUpdateSubscription."""
        return await self.dispatch(self.model_name, "update_subscription", params)

    async def pause_subscription(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Pause billing on an existing subscription. Raises NOT_SUPPORTED (501) unless the
        resolved provider implements SupportsPause."""
        return await self.dispatch(self.model_name, "pause_subscription", params)

    async def resume_subscription(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Resume a paused subscription. Raises NOT_SUPPORTED (501) unless the resolved
        provider implements SupportsPause."""
        return await self.dispatch(self.model_name, "resume_subscription", params)

    async def get_dispute(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Retrieve a gateway-side dispute/chargeback. Admin/system only. Raises
        NOT_SUPPORTED (501) unless the resolved provider implements SupportsDisputes."""
        return await self.dispatch(self.model_name, "get_dispute", params)

    async def submit_dispute_evidence(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Submit evidence for a gateway-side dispute. Admin/system only. Raises
        NOT_SUPPORTED (501) unless the resolved provider implements SupportsDisputes."""
        return await self.dispatch(self.model_name, "submit_dispute_evidence", params)

    async def ensure_plan(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Find-or-create the gateway plan a subscription checkout charges, so the same key always
        resolves to the same plan. Admin/system only, and off unless kirak.json sets
        payments.plan_catalog. Raises NOT_SUPPORTED (501) unless the resolved provider implements
        SupportsPlanCatalog."""
        return await self.dispatch(self.model_name, "ensure_plan", params)

    # ------------------------------------------------------------------
    # Saved payment methods and off-session charges
    # ------------------------------------------------------------------

    async def setup_payment_method(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Hosted page that saves a payment method without charging. Needs consent."""
        return await self.dispatch(self.model_name, "setup_payment_method", params)

    async def attach_payment_method(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Save a method from a gateway client-side token. Needs consent."""
        return await self.dispatch(self.model_name, "attach_payment_method", params)

    async def list_payment_methods(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """A user's active saved methods (display fields only)."""
        return await self.dispatch(self.model_name, "list_payment_methods", params)

    async def detach_payment_method(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Remove a saved method at the gateway and mark it REVOKED."""
        return await self.dispatch(self.model_name, "detach_payment_method", params)

    async def set_default_payment_method(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Make a saved method the one charge_off_session uses by default."""
        return await self.dispatch(self.model_name, "set_default_payment_method", params)

    async def charge_off_session(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Charge a saved method with no customer present. Admin/system only;
        idempotency_key is required."""
        return await self.dispatch(self.model_name, "charge_off_session", params)

    # ------------------------------------------------------------------
    # Stripe Connect public API
    # ------------------------------------------------------------------

    def _get_connect_provider(self, params: dict[str, Any]) -> Any:
        """The instance named by params["provider"], else the first stripe_connect instance."""
        name = params.get("provider")
        if name is None:
            candidates = self._providers.names_of_type(CONNECT_PROVIDER_TYPE)
            if not candidates:
                raise KirakException(
                    f"No '{CONNECT_PROVIDER_TYPE}' provider is configured in kirak.json",
                    code="PROVIDER_NOT_CONFIGURED",
                    status_code=400,
                )
            name = candidates[0]
        provider = self._get_provider(name)
        if provider.TYPE_NAME != CONNECT_PROVIDER_TYPE:
            # A plain Stripe instance here ran an ordinary checkout: no destination
            # account, no platform fee, nothing for the merchant.
            raise KirakException(
                f"Provider '{name}' is not a {CONNECT_PROVIDER_TYPE} instance",
                code="NOT_A_CONNECT_PROVIDER", status_code=400,
            )
        return provider

    async def onboard_merchant(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Create an Express connected account and return the Stripe onboarding URL."""
        return await self.dispatch(self.model_name, "onboard_merchant", params)

    async def create_onboarding_link(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Regenerate an expired Stripe onboarding link for an existing connected account."""
        return await self.dispatch(self.model_name, "create_onboarding_link", params)

    async def get_merchant_status(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Fetch live account status from Stripe and sync it to merchant_accounts."""
        return await self.dispatch(self.model_name, "get_merchant_status", params)

    async def connect_checkout(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """
        Create a Stripe Checkout session with platform fee for a connected merchant.
        Fee rate is read from merchant_accounts.platform_fee_percent.
        """
        return await self.dispatch(self.model_name, "connect_checkout", params)

    async def update_merchant_fee(self, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """
        Set a merchant's platform fee rate (platform_fee_percent, 0 to 100).
        For example from an after_webhook hook when the event is subscription_renewed or
        subscription_cancelled.
        """
        return await self.dispatch(self.model_name, "update_merchant_fee", params)

    async def dispatch(self, model_name: Any = None, operation: Any = None, payload: Any = None) -> Any:
        """BaseModule.dispatch, with a failed gateway call answered in its public form
        (fixed message, 400 / 502 / 500 by kind, details.kind): the gateway's own text
        and response body stay in the log."""
        try:
            return await super().dispatch(model_name, operation, payload)
        except GatewayError as e:
            raise e.public() from e

    def router(self) -> Any:
        return get_router(self)
