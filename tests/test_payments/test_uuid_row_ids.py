# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Payments rows have UUIDv7 ids: how they travel through gateway fields with a length
limit, and how a row id read back from a gateway is checked."""
import uuid

import pytest

from kirak.core.utils.ids import parse_uuid, uuid7
from kirak.payments.providers.base import FOREIGN_RESULT
from kirak.payments.services.paypal import PayPalProvider
from kirak.payments.services.square import REFERENCE_ID_CHARS, SquareProvider

from .test_razorpay_off_session import PARAMS as RAZORPAY_PARAMS
from .test_razorpay_off_session import _provider as _razorpay_provider
from .test_stripe_saved_methods import _provider as _stripe_provider

ID = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"
SQUARE_REFERENCE_LIMIT = 40
RAZORPAY_RECEIPT_LIMIT = 40


class TestParseUuid:
    @pytest.mark.parametrize("value", [ID, ID.upper(), f" {ID} ", uuid.UUID(ID)])
    def test_a_uuid_comes_back_canonical(self, value):
        assert parse_uuid(value) == ID

    @pytest.mark.parametrize("value", [None, "", "7", 7, True, "kirak-1", "0193b2e4"])
    def test_anything_else_is_none(self, value):
        assert parse_uuid(value) is None


class TestSquareReference:
    def test_a_row_id_round_trips_in_26_characters(self):
        tid = str(uuid7())
        short = SquareProvider._short_id(tid)
        assert len(short) == REFERENCE_ID_CHARS and short == short.lower()
        assert SquareProvider._row_id(short) == tid

    @pytest.mark.parametrize("short", ["", "5", ID, "!" * REFERENCE_ID_CHARS, "a" * (REFERENCE_ID_CHARS + 1)])
    def test_anything_else_names_no_row(self, short):
        assert SquareProvider._row_id(short) is None

    def test_the_longest_reference_fits_squares_limit(self):
        from kirak.payments.services.square import REFERENCE_RANDOM_HEX, REFERENCE_SEPARATOR
        reference = f"{SquareProvider.REFERENCE_PREFIX}{'x' * REFERENCE_ID_CHARS}{REFERENCE_SEPARATOR}{'f' * REFERENCE_RANDOM_HEX}"
        assert len(reference) == SQUARE_REFERENCE_LIMIT


async def test_a_razorpay_receipt_fits_its_limit(fake_crud):
    from kirak.payments.utils import method_store
    provider = _razorpay_provider(fake_crud)
    await method_store.save_customer(fake_crud, "razorpay", 42, "cust_1", "a@b.c", meta={"contact": "9999999999"})
    provider.client.order.create.return_value = {"id": "order_1"}
    provider.client.payment.createRecurring.return_value = {"razorpay_payment_id": "pay_1", "razorpay_order_id": "order_1"}
    result = await provider.charge_off_session(dict(RAZORPAY_PARAMS))
    receipt = provider.client.order.create.call_args.args[0]["receipt"]
    assert receipt == "kirak-" + result["data"]["transaction_id"].replace("-", "")
    assert len(receipt) <= RAZORPAY_RECEIPT_LIMIT


class TestPayPalCustomId:
    def test_a_row_id_and_reference(self):
        assert PayPalProvider._parse_custom_id(f"{ID.upper()}:kirak-ref") == (ID, "kirak-ref")

    def test_a_row_id_alone(self):
        assert PayPalProvider._parse_custom_id(ID) == (ID, None)

    @pytest.mark.parametrize("custom_id", [None, "", "7", "7:kirak-ref", "order-77"])
    def test_anything_else_names_no_row(self, custom_id):
        assert PayPalProvider._parse_custom_id(custom_id) == (None, None)


@pytest.mark.parametrize("db_tid", ["7", "not-a-row", ""])
async def test_a_stripe_checkout_naming_no_uuid_row_is_foreign(fake_crud, db_tid):
    """Metadata from other software on the Stripe account is acknowledged, not an error."""
    provider = _stripe_provider(fake_crud)
    session = {"id": "cs_1", "mode": "payment", "metadata": {"db_transaction_id": db_tid}}
    assert await provider._on_checkout_completed(session) == FOREIGN_RESULT
