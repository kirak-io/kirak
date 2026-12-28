# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""PaymentProvider helpers shared by every off-session implementation."""
import logging
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import KirakException
from kirak.payments.payments import Payments
from kirak.payments.providers.base import PaymentProvider
from kirak.payments.providers.capabilities import SupportsPaymentMethods
from kirak.payments.utils.constants import OFF_SESSION_TYPE


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    async def initiate_payment(self, params):
        return {}

    async def verify_payment(self, params):
        return {}

    async def refund_payment(self, params):
        return {}

    async def handle_webhook(self, params):
        return {}


def _provider(fake_crud):
    return _Provider(config={"name": "main"}, payments=SimpleNamespace(_kirak=fake_crud, logger=logging.getLogger("kirak.test")))


PARAMS = {
    "user_id": 42, "amount": 1500, "currency": "USD", "name": "Usage",
    "idempotency_key": "k1", "payment_meta": {"period": "2026-09"},
    "initiated_by": {"role": "system", "user_id": None},
    "method": {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007", "gateway_method_id": "pm_1"},
}


class TestSaveOffSessionTransaction:
    async def test_saves_a_pending_off_session_row(self, fake_crud):
        tid = await _provider(fake_crud)._save_off_session_transaction(dict(PARAMS))
        row = fake_crud.rows("transactions")[0]
        assert row["id"] == tid
        assert row["payment_status"] == "pending"
        assert row["transaction_type"] == OFF_SESSION_TYPE
        assert row["amount"] == 1500
        assert row["payment_service"] == "main"
        assert row["idempotency_key"] == "k1"
        assert row["payment_meta"] == {
            "period": "2026-09", "payment_method_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007",
            "initiated_by": {"role": "system", "user_id": None},
        }

    async def test_row_carries_the_idempotency_scope(self, fake_crud):
        await _provider(fake_crud)._save_off_session_transaction(dict(PARAMS))
        assert fake_crud.rows("transactions")[0]["idempotency_scope"] == "42:k1"

    async def test_insert_losing_a_race_reports_the_winning_row(self, fake_crud):
        """A concurrent call with the same key inserted first; the unique
        idempotency_scope rejects this insert, and the winner's row is reported."""
        class _Racing(type(fake_crud)):
            async def create(self, model, data, **options):
                payload = {"data": data, **options}
                await super().create(model, data, **options)
                raise RuntimeError("Duplicate entry '42:k1' for key 'idempotency_scope'")

        crud = _Racing()
        with pytest.raises(KirakException) as ei:
            await _provider(crud)._save_off_session_transaction(dict(PARAMS))
        assert ei.value.code == "IDEMPOTENT_REPLAY"
        assert ei.value.status_code == 409
        assert ei.value.details == {"transaction_id": crud.rows("transactions")[0]["id"]}

    async def test_insert_failure_without_a_scoped_row_is_re_raised(self, fake_crud):
        class _Broken(type(fake_crud)):
            async def create(self, model, data, **options):
                payload = {"data": data, **options}
                raise RuntimeError("database is down")

        with pytest.raises(RuntimeError, match="database is down"):
            await _provider(_Broken())._save_off_session_transaction(dict(PARAMS))

    async def test_missing_id_raises(self, fake_crud):
        class _NoId(type(fake_crud)):
            async def create(self, model, data, **options):
                payload = {"data": data, **options}
                return {"data": {}}

        with pytest.raises(KirakException) as ei:
            await _provider(_NoId())._save_off_session_transaction(dict(PARAMS))
        assert ei.value.code == "TRANSACTION_SAVE_FAILED"


class TestOffSessionResult:
    def test_shape(self, fake_crud):
        result = _provider(fake_crud)._off_session_result("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "FAILED", "pi_1", "insufficient_funds")
        assert result["data"] == {
            "transaction_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "status": "FAILED", "gateway_payment_id": "pi_1",
            "decline_code": "insufficient_funds",
        }

    def test_no_decline_code_key_when_none(self, fake_crud):
        result = _provider(fake_crud)._off_session_result("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0005", "PROCESSING", "pi_1")
        assert "decline_code" not in result["data"]


class TestCrudProperty:
    def test_none_without_payments(self):
        assert _Provider(config={})._crud is None


class _SetupProvider(_Provider, SupportsPaymentMethods):
    async def detach_payment_method(self, params):
        return {}

    async def set_default_payment_method(self, params):
        return {}

    async def start_payment_method_setup(self, params):
        return {}


class TestListProviderCapabilities:
    def test_setup_override_is_listed(self):
        module = Payments()
        provider = _SetupProvider(config={})
        module._providers = SimpleNamespace(names=["main"])
        module._get_provider = lambda name=None: provider
        caps = module.list_provider_capabilities()["data"]["providers"][0]["capabilities"]
        assert "payment_methods" in caps
        assert "payment_method_setup" in caps
        assert "payment_method_attach" not in caps
