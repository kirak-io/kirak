# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Each Stripe provider instance must use its own secret key.

The stripe SDK kept a process-global ``stripe.api_key``, so two instances shared whichever key was
set last and a request for one account could be charged to another. Each instance now holds its own
StripeApi, which puts its key in the Authorization header of every request it makes; these tests
read the key back off the wire, where the account is actually decided.
"""
import httpx
import pytest

from kirak.payments.services.stripe import StripeProvider
from kirak.payments.services.stripe_connect import StripeConnectProvider

from .test_stripe_http import mock_transport

SUCCEEDED = {"id": "pi_1", "status": "succeeded"}
REFUND = {"id": "re_1", "status": "succeeded"}


def _recorder(body):
    """A transport answering every call with `body`, keeping the requests it saw."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=body)

    return seen, handler


def _keys(seen):
    return [request.headers["Authorization"] for request in seen]


class TestEachInstanceUsesItsOwnKey:
    async def test_two_stripe_instances_refund_with_their_own_keys(self):
        seen, handler = _recorder(REFUND)
        with mock_transport(handler):
            eu = StripeProvider(config={"secret_key": "sk_test_eu"})
            us = StripeProvider(config={"secret_key": "sk_test_us"})
            await eu.refund_payment({"payment_id": "pi_1"})
            await us.refund_payment({"payment_id": "pi_2"})
            await eu.refund_payment({"payment_id": "pi_3"})
        assert _keys(seen) == ["Bearer sk_test_eu", "Bearer sk_test_us", "Bearer sk_test_eu"]

    async def test_stripe_and_connect_instances_do_not_share_a_key(self):
        seen, handler = _recorder(SUCCEEDED)
        with mock_transport(handler):
            platform = StripeProvider(config={"secret_key": "sk_test_platform"})
            connect = StripeConnectProvider(config={"secret_key": "sk_test_connect"})
            await platform.verify_payment({"payment_id": "pi_1"})
            await connect.verify_payment({"payment_id": "pi_2", "stripe_account_id": "acct_1"})
        assert _keys(seen) == ["Bearer sk_test_platform", "Bearer sk_test_connect"]
        assert "Stripe-Account" not in seen[0].headers
        assert seen[1].headers["Stripe-Account"] == "acct_1"

    async def test_connect_account_calls_carry_the_instance_key(self):
        seen, handler = _recorder({"error": {"message": "stop"}})

        def refusing(request):
            handler(request)
            return httpx.Response(400, json={"error": {"message": "stop"}})

        with mock_transport(refusing):
            connect = StripeConnectProvider(config={"secret_key": "sk_test_connect"})
            with pytest.raises(Exception):
                await connect.get_account_status({"stripe_account_id": "acct_1"})
        assert _keys(seen)[0] == "Bearer sk_test_connect"
