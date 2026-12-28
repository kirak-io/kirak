# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Square's subscription.created does not mark the initiate_payment row 'active'.
That is not a payment status; the first payment (payment.updated) completes the row."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("square")


def _square(fake_crud):
    from kirak.payments.services.square import SquareProvider
    provider = SquareProvider.__new__(SquareProvider)
    provider.payments = SimpleNamespace(_kirak=fake_crud, logger=MagicMock())
    provider.config = {"name": "square"}
    provider.client = MagicMock()
    provider.location_id = "L1"
    provider.webhook_signature_key = "key"
    return provider


async def test_subscription_created_leaves_the_first_payment_pending(fake_crud):
    provider = _square(fake_crud)
    fake_crud.rows("transactions").append({
        "id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": 7, "payment_status": "pending", "transaction_id": "order_1",
        "currency": "GBP", "payment_service": "square",
    })

    await provider._on_subscription_created({"id": "sub_1", "order_id": "order_1", "plan_id": "sqplan_pro", "status": "active"})

    row = fake_crud.rows("transactions")[0]
    assert row["payment_status"] == "pending"
    assert row["subscription_id"] == "sub_1"
