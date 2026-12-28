# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""refund_payment operation (F1c fix round 2): a partial-refund amount given
without a currency is converted using the original transaction's currency,
not the provider's own hardcoded default -- otherwise an ISK/UGX-style
override never applies and the refund sent to the gateway is 1/100 of the
intended amount."""
import logging
from types import SimpleNamespace

from kirak.core.context import SYSTEM_USER, get_user_context, set_user_context
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.refund_payment import _refund_payment as _refund_operation
from kirak.payments.payments import Payments
from kirak.payments.services.stripe_api import StripeApi

from .conftest import fake_stripe


async def _refund_payment(payments, model_name, params):
    """The refund operation as system: these tests are about the currency lookup, not
    the refund's authorization (admin only, see test_operation_auth.py)."""
    return await _refund_operation(payments, model_name, params, dict(SYSTEM_USER))


REFUND = ("POST", "refunds")
REFUNDED = {"id": "re_1", "status": "succeeded"}


class _FakeKirak:
    """One transactions table, matched by transaction_id (+ payment_service)."""

    def __init__(self, rows=None):
        self.rows = rows or []

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model != "transactions":
            return {"data": []}
        matches = [r for r in self.rows if r.get("transaction_id") == params.get("transaction_id")]
        if "payment_service" in params:
            matches = [r for r in matches if r.get("payment_service") == params["payment_service"]]
        return {"data": matches[: params.get("limit", len(matches))]}


def _module(rows, provider):
    manifest = PaymentsManifest(require_auth=False)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak_instance=instance)
    module._kirak = _FakeKirak(rows)
    module._get_provider = lambda name=None: provider
    return module


def _stripe():
    from kirak.payments.services.stripe import StripeProvider
    provider = StripeProvider.__new__(StripeProvider)
    provider.payments = SimpleNamespace(_kirak=_FakeKirak(), logger=logging.getLogger("kirak.test"))
    provider.config = {"name": "stripe"}
    provider._api_key = "sk_test_fake"
    provider._api = StripeApi("sk_test_fake", timeout=10.0)
    return provider


ROW_ISK = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "pi_1", "payment_service": "stripe", "currency": "ISK"}
ROW_USD = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "pi_1", "payment_service": "stripe", "currency": "USD"}


class TestRefundCurrencyFromTransaction:
    async def test_isk_partial_refund_without_currency_converts(self):
        provider = _stripe()
        module = _module([ROW_ISK], provider)
        calls = fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500})
        assert calls[-1].params["amount"] == 50000

    async def test_usd_partial_refund_without_currency_is_unchanged(self):
        provider = _stripe()
        module = _module([ROW_USD], provider)
        calls = fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500})
        assert calls[-1].params["amount"] == 500

    async def test_no_matching_row_falls_back_to_the_provider_default(self):
        """Old default behaviour: with no row and no currency, the provider's own
        hardcoded default currency applies (usd for Stripe), same as before this fix."""
        provider = _stripe()
        module = _module([], provider)
        calls = fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500})
        assert calls[-1].params["amount"] == 500

    async def test_caller_supplied_currency_is_not_overridden(self):
        provider = _stripe()
        module = _module([ROW_ISK], provider)
        calls = fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500, "currency": "usd"})
        assert calls[-1].params["amount"] == 500

    async def test_no_amount_skips_the_lookup(self):
        """A full refund (no amount) never needs a currency at all."""
        provider = _stripe()
        seen = []

        class _RecordingKirak(_FakeKirak):
            async def fetch(self, model, where=None, **options):
                params = {**(where or {}), **options}
                seen.append(params)
                return await super().fetch(model, where, **options)

        module = _module([ROW_ISK], provider)
        module._kirak = _RecordingKirak([ROW_ISK])
        fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1"})
        assert seen == []

    async def test_prefers_a_row_of_the_resolved_provider_instance(self):
        provider = _stripe()
        rows = [
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "pi_1", "payment_service": "square", "currency": "GBP"},
            {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "transaction_id": "pi_1", "payment_service": "stripe", "currency": "ISK"},
        ]
        module = _module(rows, provider)
        calls = fake_stripe(provider, {REFUND: REFUNDED})
        await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500})
        assert calls[-1].params["amount"] == 50000

    async def test_the_lookup_runs_as_system_and_restores_the_caller(self):
        provider = _stripe()
        seen = []

        class _RecordingKirak(_FakeKirak):
            async def fetch(self, model, where=None, **options):
                params = {**(where or {}), **options}
                seen.append(get_user_context())
                return await super().fetch(model, where, **options)

        module = _module([], provider)
        module._kirak = _RecordingKirak([ROW_ISK])
        fake_stripe(provider, {REFUND: REFUNDED})
        set_user_context({"role": "user", "user_id": "1"})
        try:
                await _refund_payment(module, "payments", {"payment_id": "pi_1", "amount": 500})
        finally:
            caller_after = get_user_context()
            set_user_context(None)
        assert seen[0]["role"] == "system"
        assert caller_after == {"role": "user", "user_id": "1"}
