# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the idempotency_key short-circuit on initiate_payment."""
from types import SimpleNamespace

from kirak.core.error_response import create_success_response
from kirak.core.manifest import PaymentsManifest
from kirak.payments.operations.initiate_payment import _initiate_payment
from kirak.payments.payments import Payments

PAYMENT = {"user_id": "1", "amount": 1000, "currency": "USD", "name": "Pro", "type": "one_time"}


class _FakeKirak:
    def __init__(self):
        self.rows = {}
        self._next_id = 1

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        if model != "transactions":
            return {"data": []}
        if "id" in params:
            return {"data": [r for r in self.rows.values() if r["id"] == params["id"]]}
        matches = [
            r for r in self.rows.values()
            if r.get("user_id") == params.get("user_id")
            and r.get("idempotency_key") == params.get("idempotency_key")
        ]
        return {"data": matches[: params.get("limit", len(matches))]}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        row = self.rows.get(payload["where"]["id"])
        if row:
            row.update(payload["data"])
        return {"data": {"updated_count": 1 if row else 0}}

    def create_row(self, user_id):
        tid = f"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f{self._next_id:04x}"
        self._next_id += 1
        self.rows[tid] = {"id": tid, "user_id": user_id, "payment_status": "pending"}
        return tid


class _FakeProvider:
    instance_name = "main"

    def __init__(self, engine):
        self.engine = engine
        self.calls = 0

    async def initiate_payment(self, params):
        self.calls += 1
        tid = self.engine.create_row(params.get("user_id"))
        return create_success_response(data={"url": "https://pay.example/1", "transaction_id": tid})


def _module():
    manifest = PaymentsManifest(require_auth=False)
    instance = SimpleNamespace(manifest=SimpleNamespace(payments=manifest))
    module = Payments(kirak_instance=instance)
    engine = _FakeKirak()
    module._kirak = engine
    provider = _FakeProvider(engine)
    module._get_provider = lambda name=None: provider
    return module, provider, engine


class TestIdempotencyKey:
    async def test_first_call_reaches_the_provider_and_records_the_key(self):
        module, provider, engine = _module()
        result = await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-1"))
        assert provider.calls == 1
        tid = result["data"]["transaction_id"]
        assert engine.rows[tid]["idempotency_key"] == "key-1"

    async def test_repeat_call_with_same_key_short_circuits(self):
        module, provider, engine = _module()
        params = dict(PAYMENT, idempotency_key="key-1")
        first = await _initiate_payment(module, "payments", dict(params))
        second = await _initiate_payment(module, "payments", dict(params))
        assert provider.calls == 1
        assert second["data"]["transaction_id"] == first["data"]["transaction_id"]
        assert "Idempotent" in second["data"]["message"]

    async def test_a_replay_returns_the_checkout_url(self):
        """The key exists for a retry after the first response was lost, so the
        retry needs the url to send the buyer to."""
        module, provider, engine = _module()
        params = dict(PAYMENT, idempotency_key="key-1")
        await _initiate_payment(module, "payments", dict(params))
        second = await _initiate_payment(module, "payments", dict(params))
        assert second["data"]["url"] == "https://pay.example/1"

    async def test_the_same_key_for_another_amount_is_refused(self):
        """As the gateways do, rather than silently replaying the first payment."""
        import pytest
        from kirak.core.exceptions import KirakException

        module, provider, engine = _module()
        await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-1"))
        with pytest.raises(KirakException) as ei:
            await _initiate_payment(module, "payments", dict(PAYMENT, amount=5000, idempotency_key="key-1"))
        assert (ei.value.code, ei.value.status_code) == ("IDEMPOTENCY_KEY_REUSED", 409)
        assert provider.calls == 1

    async def test_different_key_reaches_the_provider_again(self):
        module, provider, engine = _module()
        await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-1"))
        await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-2"))
        assert provider.calls == 2

    async def test_omitted_key_always_reaches_the_provider(self):
        module, provider, engine = _module()
        await _initiate_payment(module, "payments", dict(PAYMENT))
        await _initiate_payment(module, "payments", dict(PAYMENT))
        assert provider.calls == 2

    async def test_a_different_user_with_the_same_key_is_not_a_match(self):
        module, provider, engine = _module()
        await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-1"))
        await _initiate_payment(module, "payments", dict(PAYMENT, user_id="99", idempotency_key="key-1"))
        assert provider.calls == 2

    async def test_the_lookup_runs_as_system_and_restores_the_caller(self):
        from kirak.core.context import get_user_context, set_user_context

        seen = []

        class _RecordingKirak(_FakeKirak):
            async def fetch(self, model, where=None, **options):
                params = {**(where or {}), **options}
                seen.append(get_user_context())
                return await super().fetch(model, where, **options)

        module, provider, engine = _module()
        module._kirak = _RecordingKirak()
        set_user_context({"role": "user", "user_id": "1"})
        try:
            await _initiate_payment(module, "payments", dict(PAYMENT, idempotency_key="key-1"))
        finally:
            caller_after = get_user_context()
            set_user_context(None)
        assert seen[0]["role"] == "system"
        assert caller_after == {"role": "user", "user_id": "1"}
