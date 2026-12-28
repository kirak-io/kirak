# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Optional capability mixins for payment providers.

A provider implements a capability by also subclassing the relevant mixin
here and implementing its abstract methods. PaymentProvider.capabilities
introspects which mixins a given instance implements via isinstance checks.

Only capabilities with a concrete consumer are defined here.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict

from kirak.core.exceptions import KirakException


class SupportsCancelSubscription(ABC):
    """Optional capability: cancel an existing subscription."""

    @abstractmethod
    async def cancel_subscription(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"subscription_id": ..., "at_period_end": bool (optional, default False)}"""


class SupportsUpdateSubscription(ABC):
    """Optional capability: change plan/quantity on an existing subscription."""

    @abstractmethod
    async def update_subscription(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"subscription_id": ..., "new_plan_id": ..., "quantity": (optional)}"""


class SupportsSubscriptionLifecycle(SupportsCancelSubscription, SupportsUpdateSubscription):
    """Optional capability: both cancel and change plan/quantity on a subscription.

    Some gateways (Paystack, Flutterwave, Omise) can cancel a subscription but not
    change its plan -- implement the granular mixin they actually support instead.
    """


class SupportsPause(ABC):
    """Optional capability: temporarily pause and resume billing on a subscription."""

    @abstractmethod
    async def pause_subscription(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"subscription_id": ...}"""

    @abstractmethod
    async def resume_subscription(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"subscription_id": ...}"""


def _not_supported(provider: Any, capability: str) -> KirakException:
    return KirakException(
        f"{provider.__class__.__name__} does not support {capability}",
        code="NOT_SUPPORTED",
        status_code=501,
    )


class SupportsPaymentMethods(ABC):
    """Optional capability: keep a customer's payment methods with the gateway for later use.

    The gateway holds the card; the provider records only the gateway ids through
    utils/method_store. detach/set_default act on the gateway, and the payments
    operation then updates the local row. Setup without paying and attaching a
    client-side token are optional: gateways without them keep these defaults (501).
    """

    # True when initiate_payment honours save_payment_method; otherwise the flag is a 501.
    SAVES_DURING_PAYMENT: bool = False

    @abstractmethod
    async def detach_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"method": <payment_methods row>}"""

    @abstractmethod
    async def set_default_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"method": <payment_methods row>}"""

    async def start_payment_method_setup(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"user_id", "consent", "return_url"?, "currency"?, "payment_email"?}
        -> data {"url": <hosted page that saves a method without charging>, ...}"""
        raise _not_supported(self, "saving a payment method without a payment")

    async def attach_payment_method(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"user_id", "payment_method_token", "consent", "payment_email"?}
        -> data {"payment_method_id": <payment_methods.id>, "gateway_method_id"}"""
        raise _not_supported(self, "attaching a payment method token")


class SupportsOffSessionCharge(ABC):
    """Optional capability: charge a saved payment method with no customer present."""

    @abstractmethod
    async def charge_off_session(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: user_id, amount (int minor units), currency, name, idempotency_key,
        description?, payment_meta?, initiated_by, method (<payment_methods row>).

        A provider that implements this but not SupportsPaymentMethods is charged with
        method=None when the caller names it in "provider": no saved method is looked up,
        and it charges from its own params instead (e.g. Paddle's subscription_id). It
        must validate those params itself (NOT_SUPPORTED, 501, when it cannot charge).

        Saves a PENDING off_session transaction via _save_off_session_transaction,
        charges the gateway and returns data {"transaction_id",
        "status": COMPLETED|PROCESSING|REQUIRES_ACTION|FAILED, "gateway_payment_id",
        "decline_code"?, "action_url"?}. action_url is for REQUIRES_ACTION when the
        gateway gives its own page to authorize this charge; without it the operation
        makes a recovery checkout. Never marks the row COMPLETED: the gateway webhook
        does, so payment_completed is reported exactly once.

        _save_off_session_transaction puts idempotency_key on the PENDING row before
        the gateway is ever called, so a retry is replayed by that row even when the
        gateway call itself fails or times out -- implementations must also forward
        idempotency_key to the gateway's own idempotency mechanism where the gateway
        has one, so a network-level retry of the outbound call itself does not create
        a second charge at the gateway.
        """


class SupportsDisputeRead(ABC):
    """Optional capability: retrieve a gateway-side dispute/chargeback."""

    @abstractmethod
    async def get_dispute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"dispute_id": ...}"""


class SupportsDisputeEvidence(ABC):
    """Optional capability: respond to a gateway-side dispute/chargeback with evidence."""

    @abstractmethod
    async def submit_dispute_evidence(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """params: {"dispute_id": ..., "evidence": {...}}"""


class SupportsDisputes(SupportsDisputeRead, SupportsDisputeEvidence):
    """Optional capability: both retrieve and respond to gateway-side disputes/chargebacks."""


class SupportsPlanCatalog(ABC):
    """Optional capability: create the gateway-side subscription plan a checkout charges.

    initiate_payment charges the plan named by subscription_plan_id and never an amount the
    request carries, so a paid plan needs its gateway object before it can be bought.
    """

    @abstractmethod
    async def ensure_plan(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Find-or-create one recurring plan; answers {"plan_id", "created"}.

        params: {"key": ..., "name": ..., "amount": ..., "currency": ..., "interval": ...,
                 "interval_count": 1, "product_key": ..., "metadata": {...}}

        The contract is that the same `key` resolves to the same gateway plan permanently, so
        running it again creates nothing. That must come from a durable identity the gateway
        stores (Stripe's lookup_key), never from an idempotency key: those expire -- Stripe
        keeps one 24 hours - and a later run would then make a duplicate plan.

        `amount` is in Kirak's ISO minor units, converted for the gateway like any other amount.
        `product_key` names the gateway object grouping the prices of one plan, where the gateway
        splits them that way (Stripe, Paddle); it defaults to `key` and others ignore it. A
        gateway that cannot promise permanent find-or-create must not implement this.
        """
