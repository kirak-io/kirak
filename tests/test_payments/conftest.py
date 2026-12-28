# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Shared fixtures for the payments tests."""
import inspect
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kirak.catalog.specs.payments import OPERATIONS
from kirak.core.exceptions import ValidationError
from tests.operation_results import answers_match_their_results, wrap_methods, wrap_operations

# Every successful answer a payments test gets must match its operation's declared result. These
# operations answer with the provider's answer unchanged, and their tests call the providers.
_PROVIDER_ANSWERS = {
    "cancel_subscription": "cancel_subscription", "update_subscription": "update_subscription",
    "pause_subscription": "pause_subscription", "resume_subscription": "resume_subscription",
    "get_dispute": "get_dispute", "submit_dispute_evidence": "submit_dispute_evidence",
    "get_billing_portal": "get_billing_portal", "attach_payment_method": "attach_payment_method",
    "create_merchant_account": "onboard_merchant", "create_onboarding_link": "create_onboarding_link",
    "get_account_status": "get_merchant_status", "update_merchant_fee": "update_merchant_fee",
}
wrap_operations("kirak.payments.payments", OPERATIONS, "kirak.payments.operations")
wrap_methods("kirak.payments.services", OPERATIONS, _PROVIDER_ANSWERS)

CONTROL_KEYS = {"limit", "order_by", "offset"}
NOT_IN = "__not_in"
ILIKE = "__ilike"
IS_NULL = "__is_null"
IN = "__in"
# The CRUD engine's fetch returns 10 rows when no limit is given (core/operations/fetch.py).
DEFAULT_FETCH_LIMIT = 10
# Unique columns (payments_models.json): transactions.idempotency_scope, refunds.refund_key.
UNIQUE_COLUMNS = ("idempotency_scope", "refund_key")
FIXTURES_DIR = Path(__file__).parent / "fixtures"


def fake_id(n):
    """The UUID row id FakeCrud gives a table's nth row."""
    return f"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f{n:04x}"


class FakeCrud:
    """In-memory stand-in for the CRUD engine: equality filters, __not_in, __in, __ilike
    (case-insensitive contains, as query_builder wraps the value in %...%), __is_null,
    limit (10 when not given, as the engine), order_by="-created_at" (newest first =
    reverse insertion order), and the unique UNIQUE_COLUMNS on create."""

    def __init__(self):
        self.tables = {}
        self._ids = {}

    def rows(self, model):
        return self.tables.setdefault(model, [])

    @staticmethod
    def _refuse_none(where):
        """As the engine: a None filter value is an error, not "no rows"."""
        for key, value in where.items():
            if value is None and not key.endswith(IS_NULL):
                raise ValidationError(f"Filter value for {key} cannot be null")

    @staticmethod
    def _matches(row, where):
        for key, value in where.items():
            if key.endswith(NOT_IN):
                if row.get(key[: -len(NOT_IN)]) in value:
                    return False
                continue
            if key.endswith(IN):
                if row.get(key[: -len(IN)]) not in value:
                    return False
                continue
            if key.endswith(ILIKE):
                if str(value).lower() not in str(row.get(key[: -len(ILIKE)]) or "").lower():
                    return False
                continue
            if key.endswith(IS_NULL):
                if row.get(key[: -len(IS_NULL)]) is not None:
                    return False
                continue
            if str(row.get(key)) != str(value):
                return False
        return True

    @staticmethod
    def _as_fetched(row):
        """A row as the CRUD fetch returns it: datetime columns (no zone in the
        database) as naive ISO strings (core/utils/serializer.py)."""
        fetched = {}
        for key, value in row.items():
            if isinstance(value, datetime):
                if value.tzinfo:
                    value = value.astimezone(timezone.utc).replace(tzinfo=None)
                value = value.isoformat()
            fetched[key] = value
        return fetched

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        where = {k: v for k, v in params.items() if k not in CONTROL_KEYS}
        self._refuse_none(where)
        found = [self._as_fetched(r) for r in self.rows(model) if self._matches(r, where)]
        if params.get("order_by") == "-created_at":
            found.reverse()
        found = found[: params.get("limit", DEFAULT_FETCH_LIMIT)]
        return {"data": found}

    async def create(self, model, data, **options):
        payload = {"data": data, **options}
        data = dict(payload["data"])
        for column in UNIQUE_COLUMNS:
            value = data.get(column)
            if value is not None and any(r.get(column) == value for r in self.rows(model)):
                raise RuntimeError(f"Duplicate {column} {value!r}")
        self._ids[model] = self._ids.get(model, 0) + 1
        data["id"] = fake_id(self._ids[model])
        self.rows(model).append(data)
        return {"data": dict(data)}

    async def update(self, model, where=None, data=None, **options):
        payload = {"where": where or {}, "data": data, **options}
        self._refuse_none(payload["where"])
        count = 0
        for row in self.rows(model):
            if self._matches(row, payload["where"]):
                row.update(payload["data"])
                count += 1
        return {"data": {"updated_count": count}}



class FakePayments:
    """The Payments module as a provider sees it: the CRUD engine and a logger."""

    def __init__(self, engine):
        self._kirak = engine

    @property
    def logger(self):
        return logging.getLogger("test")


def fake_http(provider, seam, routes, *, answer_arg="json", sequences=True, unrecorded=None):
    """Replace the provider's HTTP method `seam` (e.g. "_paystack_http"). routes maps
    (method, path) to a response, an exception, a function of the request's `answer_arg`
    keyword, or a list of those (consumed in order, the last one repeats; with sequences=False
    a list is itself the response); routes added later are seen too. unrecorded(method, path) may answer a call itself (anything but None),
    which is then not recorded: a lookup the tests do not look at.
    Each call is checked against the real method's signature and recorded as a
    SimpleNamespace of method, path and its keywords (json, params, content, headers and
    allow_no_data / envelope default to None / False). Returns the recorded calls."""
    signature = inspect.signature(getattr(type(provider), seam))
    calls = []

    async def fake(method, path, **kwargs):
        signature.bind(provider, method, path, **kwargs)
        answer = unrecorded(method, path) if unrecorded else None
        if answer is None:
            calls.append(SimpleNamespace(**{
                "json": None, "params": None, "content": None, "headers": None,
                "allow_no_data": False, "envelope": False, **kwargs, "method": method, "path": path,
            }))
            answer = routes[(method, path)]
        if sequences and isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer):
            answer = answer(kwargs.get(answer_arg))
        if isinstance(answer, Exception):
            raise answer
        return answer

    setattr(provider, seam, AsyncMock(side_effect=fake))
    return calls

def stripe_refusal(status, body=None):
    """The error a Stripe response with this status raises, built by the code that builds it in
    production (core.http.classify), so a test never has to guess the class, the code or the kind."""
    import httpx

    from kirak.core import http

    if body is None:
        body = {"error": {"type": "invalid_request_error", "message": f"Stripe said no ({status})"}}
    try:
        http.classify(httpx.Response(status, json=body), "STRIPE")
    except Exception as error:
        return error
    raise AssertionError(f"HTTP {status} is not an error")


def fake_stripe(provider, routes, *, unrecorded=None):
    """Answer the provider's Stripe calls in-process, at the one seam every one of them goes
    through (StripeApi._request). routes maps (method, path) to the parsed JSON Stripe would
    answer with, an exception to raise (see stripe_refusal), a function of the request body, or
    a list of those consumed in order with the last repeating; routes added later are seen too.
    unrecorded(method, path) may answer a call itself (anything but None), which is then not
    recorded: a lookup the test does not look at.

    A path the routes do not cover is a KeyError, so a call going to the wrong endpoint fails the
    test rather than passing quietly. The bytes those paths and bodies turn into are covered by
    test_stripe_api.py and test_stripe_sdk_parity.py. Returns the recorded calls, each a
    SimpleNamespace of method, path, params, account and idempotency_key."""
    calls = []

    async def fake(method, path, params=None, *, account=None, idempotency_key=None):
        answer = unrecorded(method, path) if unrecorded else None
        if answer is None:
            calls.append(SimpleNamespace(method=method, path=path, params=params or {},
                                         account=account, idempotency_key=idempotency_key))
            answer = routes[(method, path)]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if callable(answer):
            answer = answer(params or {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    provider._api._request = AsyncMock(side_effect=fake)
    return calls


@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)


@pytest.fixture(autouse=True)
def no_real_http(monkeypatch):
    """A payments test that does not answer an outbound call must fail, not reach the internet.
    Only fills in a transport the caller left open, so check_http and any test passing its own
    still decide what the answer is."""
    import httpx

    from kirak.core import http

    real_client = http.client

    def blocked(request):
        raise AssertionError(f"unmocked outbound request in a test: {request.method} {request.url}")

    def guarded(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(blocked))
        return real_client(**kwargs)

    monkeypatch.setattr(http, "client", guarded)


REFUNDS_MODEL = "refunds"


def with_refunds_table(engine_cls):
    """engine_cls (a test's own fake engine, which knows only the models that test
    needs) plus the payments_refunds model, kept in a FakeCrud: refund recording
    inserts and reads it."""

    class Engine(engine_cls):
        def _refunds(self):
            if "_refunds_crud" not in self.__dict__:
                self._refunds_crud = FakeCrud()
            return self._refunds_crud

        async def fetch(self, model, where=None, **options):
            params = {**(where or {}), **options}
            if model == REFUNDS_MODEL:
                return await self._refunds().fetch(model, where, **options)
            return await super().fetch(model, where, **options)

        async def create(self, model, data, **options):
            payload = {"data": data, **options}
            if model == REFUNDS_MODEL:
                return await self._refunds().create(model, data, **options)
            return await super().create(model, data, **options)

        async def update(self, model, where=None, data=None, **options):
            payload = {"where": where or {}, "data": data, **options}
            if model == REFUNDS_MODEL:
                return await self._refunds().update(model, where, data, **options)
            return await super().update(model, where, data, **options)

    Engine.__name__ = engine_cls.__name__
    return Engine


@pytest.fixture
def fake_crud():
    return FakeCrud()


@pytest.fixture
def open_payments():
    """Build a Payments module whose operations need no signed-in caller
    (payments.require_auth off), for route tests that call without one."""
    from types import SimpleNamespace

    from kirak.core.manifest import PaymentsManifest
    from kirak.payments.payments import Payments

    def build():
        manifest = SimpleNamespace(payments=PaymentsManifest(require_auth=False))
        return Payments(kirak_instance=SimpleNamespace(manifest=manifest))
    return build


@pytest.fixture
def payment_fixture():
    """Load a recorded gateway payload: `payment_fixture(provider, name)`
    reads fixtures/<provider>/<name>.json, a dict with keys `headers`,
    `body` (raw string) and optional `query` (see fixtures/README.md)."""

    def _load(provider: str, name: str) -> dict:
        path = FIXTURES_DIR / provider / f"{name}.json"
        with path.open(encoding="utf-8") as f:
            return json.load(f)

    return _load
