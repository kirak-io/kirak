# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PaymentProvider._gateway_idempotency_key: the caller's key is never sent as it is."""
from kirak.payments.providers.base import PaymentProvider

KEY = {"idempotency_key": "order-77"}
derive = PaymentProvider._gateway_idempotency_key


class TestGatewayIdempotencyKey:
    def test_no_caller_key_sends_none(self):
        assert derive("refund", "pi_1", {}) is None

    def test_a_retry_sends_the_same_key(self):
        assert derive("refund", "pi_1", KEY) == derive("refund", "pi_1", dict(KEY))

    def test_one_caller_key_gives_each_operation_its_own(self):
        """An order id used for a checkout and then for its refund: the gateway, whose
        keys span the whole account, must not see one key reused."""
        assert derive("checkout", "kirak-ref", KEY) != derive("refund", "pi_1", KEY)

    def test_another_databases_object_gets_another_key(self):
        assert derive("refund", "pi_1", KEY) != derive("refund", "pi_2", KEY)

    def test_the_key_fits_square_and_hides_the_callers(self):
        key = derive("payment_link", "kirak-" + "a" * 32, KEY)
        assert key.startswith("kirak-") and len(key) == 38 <= 45
        assert "order-77" not in key
