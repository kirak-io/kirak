# SPDX-License-Identifier: Apache-2.0
"""A model's rate_limit applies to its operations called as tools (MCP servers, AI
agents) through run_operation, with REST's keys, not only on the REST routes."""
import pytest
from fastapi.responses import JSONResponse

from kirak.core.operation_refs import run_operation

USER = {"role": "user", "user_id": 7}
GUEST = {"role": "guest"}


class FakeKirak:
    def __init__(self, rate_limit):
        self.manifest = None
        self.db = None
        self.models = {"orders": {"rate_limit": rate_limit}}
        self.calls = []

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        self.calls.append(model)
        return {"statusCode": 200, "status": "success", "data": []}


@pytest.fixture
def limiter(monkeypatch):
    """Records each key; refuses when `refuse` is set."""
    state = {"keys": [], "refuse": False}

    async def enforce(key, max_requests, window_seconds, db=None, logger=None):
        state["keys"].append((key, max_requests, window_seconds))
        if state["refuse"]:
            return JSONResponse({"statusCode": 429, "status": "error", "error": "RATE_LIMIT_EXCEEDED",
                                 "message": "Too many requests. Please try again later.", "data": None},
                                status_code=429), {}
        return None, {}

    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", enforce)
    return state


async def test_over_the_limit_answers_429_and_the_operation_does_not_run(limiter):
    kirak = FakeKirak({"max_requests": 5, "window_seconds": 60, "per": "user"})
    limiter["refuse"] = True
    result = await run_operation(kirak, "orders.fetch", {}, USER)
    assert result["statusCode"] == 429 and result["error"] == "RATE_LIMIT_EXCEEDED"
    assert kirak.calls == []
    assert limiter["keys"] == [("crud:orders:fetch:user:7", 5, 60)]


@pytest.mark.parametrize("per, caller, client_ip, key", [
    ("ip", USER, "9.9.9.9", "crud:orders:fetch:ip:9.9.9.9"),        # REST's key: one window for both
    ("ip", USER, None, "crud:orders:fetch:user:7"),                 # in-process: no IP to key on
    ("user", USER, "9.9.9.9", "crud:orders:fetch:user:7"),
    ("user", GUEST, "9.9.9.9", "crud:orders:fetch:user:anon:9.9.9.9"),
    ("ip", GUEST, None, "crud:orders:fetch:user:anon:anon"),
    ("model", USER, "9.9.9.9", "crud:orders:fetch"),
])
async def test_keys_match_rest(limiter, per, caller, client_ip, key):
    kirak = FakeKirak({"max_requests": 5, "window_seconds": 60, "per": per})
    await run_operation(kirak, "orders.fetch", {}, caller, client_ip)
    assert limiter["keys"][0][0] == key and kirak.calls == ["orders"]


async def test_a_model_that_turns_it_off_is_not_counted(limiter):
    kirak = FakeKirak({"enabled": False})
    await run_operation(kirak, "orders.fetch", {}, USER)
    assert limiter["keys"] == [] and kirak.calls == ["orders"]


async def test_a_backend_error_fails_open(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("redis down")

    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", broken)
    kirak = FakeKirak({"max_requests": 5, "window_seconds": 60})
    result = await run_operation(kirak, "orders.fetch", {}, USER)
    assert result["status"] == "success"
