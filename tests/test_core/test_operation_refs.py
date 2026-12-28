# SPDX-License-Identifier: Apache-2.0
"""kirak/core/operation_refs.py: running "<model>.<operation>" and "<module>.<operation>" refs."""
from types import SimpleNamespace

import pytest

from kirak.core.context import get_user_context
from kirak.core.operation_refs import OperationRefError, resolve, run_operation, split_ref


class FakePayments:
    def __init__(self):
        self.calls = []

    async def refund_payment(self, params=None):
        self.calls.append(("refund_payment", params, get_user_context()))
        return {"data": {"refund_id": "r1"}}

    async def prune_webhook_events(self, older_than_days=90):  # a method, not an operation
        return 0


def _kirak():
    calls = []

    async def fetch(model_name, where=None, **options):
        params = {**(where or {}), **options}
        calls.append(("fetch", model_name, params, get_user_context()))
        return {"data": []}

    return SimpleNamespace(models={"orders": {}}, fetch=fetch, payments=FakePayments(), calls=calls)


def test_split_ref():
    assert split_ref("orders.fetch") == ("orders", "fetch")
    for bad in ("orders", ".fetch", "orders.", ""):
        with pytest.raises(OperationRefError, match="Invalid operation ref"):
            split_ref(bad)


async def test_model_ref_runs_the_crud_operation_as_the_caller():
    kirak = _kirak()
    user = {"user_id": 7, "role": "user"}
    assert await run_operation(kirak, "orders.fetch", {"limit": 5}, user) == {"data": []}
    assert kirak.calls == [("fetch", "orders", {"limit": 5}, user)]
    assert get_user_context() != user  # restored afterwards


async def test_module_ref_runs_the_declared_operation():
    kirak = _kirak()
    await run_operation(kirak, "payments.refund_payment", {"payment_id": "p1"}, {"role": "admin"})
    assert kirak.payments.calls == [("refund_payment", {"payment_id": "p1"}, {"role": "admin"})]


async def test_missing_params_become_an_empty_dict():
    kirak = _kirak()
    await run_operation(kirak, "orders.fetch", None, {"role": "user"})
    assert kirak.calls[0][2] == {}


@pytest.mark.parametrize("ref, message", [
    ("orders.explode", "model 'orders' has no operation 'explode'"),
    ("customers.fetch", "not a model, or not a module"),
    ("payments.prune_webhook_events", "not a model, or not a module"),  # a method, not an operation
    ("vector.search", "module 'vector' is not available"),
])
def test_refs_that_name_no_runnable_operation(ref, message):
    with pytest.raises(OperationRefError, match=message):
        resolve(_kirak(), ref)


def test_a_model_wins_over_nothing_but_needs_a_crud_operation():
    kirak = _kirak()
    kirak.models["payments"] = {}
    with pytest.raises(OperationRefError, match="model 'payments' has no operation 'refund_payment'"):
        resolve(kirak, "payments.refund_payment")
