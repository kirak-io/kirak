# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""validate_payment_params: the amount rules."""
import pytest

from kirak.payments.utils.validators import validate_payment_params


def _params(**overrides):
    return {"user_id": "42", "amount": 1500, "currency": "usd", "name": "Pro", "type": "one_time", **overrides}


class TestAmount:
    async def test_a_positive_amount_is_valid(self):
        assert (await validate_payment_params(_params()))["success"] is True

    @pytest.mark.parametrize("amount", [True, False])
    async def test_a_bool_is_not_an_amount(self, amount):
        result = await validate_payment_params(_params(amount=amount))
        assert (result["success"], result["status_code"]) == (False, 400)

    async def test_a_one_time_payment_of_nothing_is_refused(self):
        result = await validate_payment_params(_params(amount=0))
        assert (result["success"], result["status_code"]) == (False, 400)

    async def test_a_subscription_may_leave_the_price_to_its_plan(self):
        assert (await validate_payment_params(_params(amount=0, type="subscription")))["success"] is True

    async def test_a_negative_amount_is_refused(self):
        assert (await validate_payment_params(_params(amount=-1)))["success"] is False
