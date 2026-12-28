# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""refund_payment as an operation: the amount is validated, what is left is
checked before any gateway call, and idempotency_key protects every provider
through a payments_refunds request row."""
from types import SimpleNamespace

import pytest

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.refund_payment import _refund_payment
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.core.http import GatewayUnavailable
from tests.test_payments.conftest import FakeCrud

ADMIN = {"role": "admin", "user_id": "1"}


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    def __init__(self, refund_idempotent: bool = True):
        super().__init__({"name": "main"})
        self.REFUND_IDEMPOTENT_AT_GATEWAY = refund_idempotent
        self.refunds = []
        self.fail_with = None

    async def initiate_payment(self, params): ...
    async def verify_payment(self, params): ...
    async def handle_webhook(self, params): ...

    async def refund_payment(self, params):
        if self.fail_with is not None:
            raise self.fail_with
        self.refunds.append(dict(params))
        return create_success_response(data={"refund_id": f"re_{len(self.refunds)}", "status": "pending"})


def _module(provider):
    crud = FakeCrud()
    crud.rows("transactions").append({
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "transaction_id": "pay_1", "payment_service": "main", "payment_status": "completed",
        "amount": 1000, "quantity": 2, "currency": "USD", "user_id": "42",
    })
    manifest = SimpleNamespace(payments=PaymentsManifest(require_auth=True))
    module = Payments(kirak=crud, kirak_instance=SimpleNamespace(manifest=manifest))
    provider.payments = module
    module._get_provider = lambda name=None: provider
    return module, crud


async def _refund(module, **params):
    return await _refund_payment(module, "payments", {"payment_id": "pay_1", **params}, ADMIN)


class TestAmount:
    @pytest.mark.parametrize("amount", [0, -5, 9.99, "500", True])
    async def test_anything_but_a_whole_number_of_at_least_1_is_refused(self, amount):
        """0 was a full refund: providers test `if params.get("amount")`."""
        provider = _Provider()
        module, _ = _module(provider)
        with pytest.raises(KirakException) as ei:
            await _refund(module, amount=amount)
        assert (ei.value.code, ei.value.status_code) == ("INVALID_PARAMS", 400)
        assert provider.refunds == []

    async def test_no_amount_is_a_full_refund(self):
        provider = _Provider()
        module, _ = _module(provider)
        await _refund(module)
        assert "amount" not in provider.refunds[0]


class TestRemaining:
    async def test_more_than_what_is_left_is_refused_before_the_gateway(self):
        provider = _Provider()
        module, crud = _module(provider)
        await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_old", 1500, {})
        with pytest.raises(KirakException) as ei:
            await _refund(module, amount=600)
        assert (ei.value.code, ei.value.details) == ("REFUND_EXCEEDS_REMAINING", {"remaining": 500})
        assert provider.refunds == []

    async def test_refunds_in_flight_count(self):
        provider = _Provider()
        module, _ = _module(provider)
        await _refund(module, amount=1500, idempotency_key="k1")
        with pytest.raises(KirakException) as ei:
            await _refund(module, amount=600, idempotency_key="k2")
        assert ei.value.code == "REFUND_EXCEEDS_REMAINING"

    async def test_a_fully_refunded_payment_has_nothing_left(self):
        provider = _Provider()
        module, _ = _module(provider)
        await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_old", 2000, {})
        with pytest.raises(KirakException) as ei:
            await _refund(module)
        assert ei.value.code == "REFUND_EXCEEDS_REMAINING"


class TestIdempotencyKey:
    async def test_a_retry_replays_the_first_refund(self):
        provider = _Provider(refund_idempotent=False)
        module, _ = _module(provider)
        first = await _refund(module, amount=500, idempotency_key="k1")
        again = await _refund(module, amount=500, idempotency_key="k1")
        assert len(provider.refunds) == 1
        assert again["data"]["refund_id"] == first["data"]["refund_id"]
        assert again["data"]["idempotent_replay"] is True

    async def test_an_unknown_outcome_is_not_retried_where_the_gateway_has_no_key(self):
        """Paystack, Flutterwave, Omise, Paddle: a second call could refund twice."""
        provider = _Provider(refund_idempotent=False)
        module, _ = _module(provider)
        provider.fail_with = GatewayUnavailable("FAKE", "timed out")
        with pytest.raises(GatewayUnavailable):
            await _refund(module, amount=500, idempotency_key="k1")
        provider.fail_with = None
        with pytest.raises(KirakException) as ei:
            await _refund(module, amount=500, idempotency_key="k1")
        assert (ei.value.code, ei.value.status_code) == ("REFUND_IN_PROGRESS", 409)
        assert provider.refunds == []

    async def test_an_unknown_outcome_is_retried_where_the_gateway_dedups_the_key(self):
        provider = _Provider(refund_idempotent=True)
        module, _ = _module(provider)
        provider.fail_with = GatewayUnavailable("FAKE", "timed out")
        with pytest.raises(GatewayUnavailable):
            await _refund(module, amount=500, idempotency_key="k1")
        provider.fail_with = None
        result = await _refund(module, amount=500, idempotency_key="k1")
        assert result["data"]["refund_id"] == "re_1"

    async def test_a_refused_refund_may_be_tried_again(self):
        provider = _Provider(refund_idempotent=False)
        module, _ = _module(provider)
        provider.fail_with = KirakException("refused", code="FAKE_ERROR", status_code=400)
        with pytest.raises(KirakException):
            await _refund(module, amount=500, idempotency_key="k1")
        provider.fail_with = None
        await _refund(module, amount=500, idempotency_key="k1")
        assert len(provider.refunds) == 1

    async def test_the_webhook_of_a_requested_refund_still_reports_it(self):
        """The request row must not make the refund's own webhook look like a repeat."""
        provider = _Provider()
        module, crud = _module(provider)
        await _refund(module, amount=500, idempotency_key="k1")
        assert await provider._record_refund("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "re_1", 500, {}) is True
        statuses = sorted(r["status"] for r in crud.rows("refunds"))
        assert statuses == ["merged", "succeeded"]
        assert await provider._refundable(crud.rows("transactions")[0]) == 1500
