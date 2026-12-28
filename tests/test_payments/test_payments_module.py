# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.operations.billing_portal import _get_billing_portal
from kirak.payments.operations.initiate_payment import _initiate_payment
from kirak.payments.operations.refund_payment import _refund_payment
from kirak.payments.operations.verify_payment import _verify_payment
from kirak.payments.payments import Payments

# Its stand-in providers answer with placeholder data: these tests are about the dispatch, not the answer
pytestmark = pytest.mark.stub_answers


def _make_payments(provider=None):
    """require_auth=False: these tests are about param validation and provider
    passthrough/error propagation, not authorization (covered separately in
    test_authorize.py and test_operation_auth.py)."""
    p = Payments.__new__(Payments)
    p._logger = MagicMock()
    p._kirak = MagicMock()
    p._kirak_instance = SimpleNamespace(manifest=SimpleNamespace(payments=SimpleNamespace(require_auth=False)))
    p.auth = None
    p.model_name = "payments"
    p.hooks = defaultdict(lambda: defaultdict(list))
    p.operations = {
        "_initiate_payment": _initiate_payment,
        "_verify_payment": _verify_payment,
        "_refund_payment": _refund_payment,
        "_get_billing_portal": _get_billing_portal,
    }
    p._get_provider = MagicMock(return_value=provider or AsyncMock())
    return p


class TestInitiatePayment:
    async def test_missing_params_raises(self):
        p = _make_payments()
        with pytest.raises(KirakException) as ei:
            await p.initiate_payment(None)
        assert ei.value.code == "MISSING_PARAMS"
        assert ei.value.status_code == 400

    async def test_invalid_params_raises(self):
        p = _make_payments()
        with pytest.raises(KirakException) as ei:
            await p.initiate_payment({"user_id": "u1"})  # missing amount/currency/name/type
        assert ei.value.code == "INVALID_PARAMS"
        assert ei.value.status_code == 400

    async def test_provider_success_passthrough(self):
        provider = AsyncMock()
        provider.initiate_payment = AsyncMock(
            return_value={"statusCode": 200, "status": "success", "data": {"url": "https://pay"}}
        )
        p = _make_payments(provider=provider)
        result = await p.initiate_payment({
            "user_id": "u1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
        })
        assert result["status"] == "success"
        assert result["data"]["url"] == "https://pay"

    async def test_provider_error_raises(self):
        provider = AsyncMock()
        provider.initiate_payment = AsyncMock(
            side_effect=KirakException("card declined", code="PAYMENT_ERROR", status_code=500)
        )
        p = _make_payments(provider=provider)
        with pytest.raises(KirakException) as ei:
            await p.initiate_payment({
                "user_id": "u1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time",
            })
        assert ei.value.code == "PAYMENT_ERROR"


class TestVerifyPayment:
    async def test_missing_params_raises(self):
        p = _make_payments()
        with pytest.raises(KirakException) as ei:
            await p.verify_payment(None)
        assert ei.value.code == "MISSING_PARAMS"
