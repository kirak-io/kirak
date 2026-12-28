"""Payments.initiate_payment / handle_webhook must validate input before
dispatching to a provider -- a missing field must be a clean
400, not a raw KeyError surfaced as a 500."""
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import PaymentsManifest
from kirak.payments.payments import Payments


@pytest.fixture()
def payments_module():
    # require_auth=False: this file is about validation, not authorization (covered
    # separately in test_authorize.py and test_operation_auth.py).
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=PaymentsManifest(require_auth=False)))
    return Payments(kirak=None, kirak_instance=instance)


class TestInitiatePaymentValidation:
    async def test_missing_amount_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.initiate_payment({
                "user_id": "1", "currency": "USD", "name": "Pro Plan", "type": "one_time",
            })
        # The catalog spec check (OPS-VAL) runs first
        assert ei.value.code == "VALIDATION_ERROR"
        assert [f["field"] for f in ei.value.details["fields"]] == ["amount"]
        assert ei.value.status_code == 400

    async def test_invalid_currency_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.initiate_payment({
                "user_id": "1", "amount": 1000, "currency": "US", "name": "Pro Plan",
                "type": "one_time",
            })
        assert ei.value.code == "INVALID_PARAMS"

    async def test_unknown_currency_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.initiate_payment({
                "user_id": "1", "amount": 1000, "currency": "ZZZ", "name": "Pro Plan",
                "type": "one_time",
            })
        assert ei.value.code == "INVALID_PARAMS"
        assert ei.value.status_code == 400

    async def test_invalid_type_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.initiate_payment({
                "user_id": "1", "amount": 1000, "currency": "USD", "name": "Pro Plan",
                "type": "yearly",
            })
        # The catalog spec check (OPS-VAL) runs first
        assert ei.value.code == "VALIDATION_ERROR"
        assert [f["field"] for f in ei.value.details["fields"]] == ["type"]

    async def test_non_integral_amount_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.initiate_payment({
                "user_id": "1", "amount": 29.99, "currency": "USD", "name": "Pro Plan",
                "type": "one_time",
            })
        # The catalog spec check (OPS-VAL) runs first
        assert ei.value.code == "VALIDATION_ERROR"
        assert [f["field"] for f in ei.value.details["fields"]] == ["amount"]


class TestHandleWebhookValidation:
    async def test_missing_payload_key_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.handle_webhook({"service": "stripe", "signature": "sig"})
        assert ei.value.status_code == 400

    async def test_missing_signature_key_is_a_clean_400(self, payments_module):
        with pytest.raises(KirakException) as ei:
            await payments_module.handle_webhook({"service": "stripe", "payload": b"{}"})
        assert ei.value.status_code == 400
