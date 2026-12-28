"""The _kirak_* helpers run as the system user and restore the previous user."""
import pytest

from kirak.core.context import get_user_context, set_user_context
from kirak.payments.providers.base import PaymentProvider


class FakeEngine:
    def __init__(self, fail=False):
        self.seen = []
        self.fail = fail

    async def _record(self):
        self.seen.append(get_user_context())
        if self.fail:
            raise RuntimeError("database is down")
        return {"data": []}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        return await self._record()

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        return await self._record()

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        return await self._record()


class FakePayments:
    def __init__(self, engine):
        self._kirak = engine


class _Provider(PaymentProvider):
    TYPE_NAME = "fake"

    async def initiate_payment(self, params): ...
    async def verify_payment(self, params): ...
    async def refund_payment(self, params): ...
    async def handle_webhook(self, params): ...


@pytest.fixture(autouse=True)
def _clean_context():
    set_user_context(None)
    yield
    set_user_context(None)


USER = {"role": "user", "user_id": "42"}


@pytest.mark.parametrize("call", ["_kirak_fetch", "_kirak_create", "_kirak_update"])
class TestSystemContext:
    async def _call(self, provider, call):
        if call == "_kirak_fetch":
            return await provider._kirak_fetch("transactions", {}, 1)
        if call == "_kirak_create":
            return await provider._kirak_create("transactions", {})
        return await provider._kirak_update("transactions", {"id": 1}, {})

    async def test_runs_as_the_system_user(self, call):
        engine = FakeEngine()
        await self._call(_Provider({}, FakePayments(engine)), call)
        assert engine.seen[0]["role"] == "system"

    async def test_restores_the_previous_user(self, call):
        set_user_context(USER)
        await self._call(_Provider({}, FakePayments(FakeEngine())), call)
        assert get_user_context() == USER

    async def test_restores_no_user_when_there_was_none(self, call):
        await self._call(_Provider({}, FakePayments(FakeEngine())), call)
        assert get_user_context() is None

    async def test_restores_the_user_when_the_engine_raises(self, call):
        set_user_context(USER)
        with pytest.raises(RuntimeError):
            await self._call(_Provider({}, FakePayments(FakeEngine(fail=True))), call)
        assert get_user_context() == USER
