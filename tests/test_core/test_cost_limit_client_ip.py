"""The AI, storage, payments and integrations limits key on the real client IP behind a trusted proxy."""
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from kirak.core.utils.crud_rate_limit import request_client_ip

_PROXY = "10.0.0.5"
_CLIENT = "203.0.113.7"


def _request(trusted, client_ip_header="", headers=None):
    rate_limit = SimpleNamespace(trusted_proxy_ips=trusted, client_ip_header=client_ip_header)
    kirak = SimpleNamespace(manifest=SimpleNamespace(rate_limit=rate_limit))
    app = SimpleNamespace(state=SimpleNamespace(kirak=kirak, db=None))
    raw = [(b"x-forwarded-for", _CLIENT.encode()), *((k.encode(), v.encode()) for k, v in (headers or {}).items())]
    scope = {"type": "http", "method": "POST", "path": "/", "headers": raw, "client": (_PROXY, 1234), "app": app}
    return Request(scope)


def test_forwarded_ip_from_a_trusted_proxy():
    assert request_client_ip(_request(["10.0.0.0/8"])) == _CLIENT


def test_client_ip_header_from_the_manifest():
    request = _request(["10.0.0.0/8"], "cf-connecting-ip", {"cf-connecting-ip": "198.51.100.4"})
    assert request_client_ip(request) == "198.51.100.4"


def test_direct_ip_without_trusted_proxies():
    assert request_client_ip(_request([])) == _PROXY


def test_direct_ip_when_the_app_has_no_kirak():
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "client": (_PROXY, 1),
             "app": SimpleNamespace(state=SimpleNamespace())}
    assert request_client_ip(Request(scope)) == _PROXY


@pytest.fixture
def keys(monkeypatch):
    seen = []

    async def fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
        seen.append(key)
        return None, {}

    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.enforce_rate_limit", fake_enforce)
    return seen


async def test_ai_guest_limit(keys):
    from kirak.ai.router import _check_ai_rate_limit
    await _check_ai_rate_limit(_request(["10.0.0.0/8"]), "run_agent", 10, 60, current_user=None)
    assert keys == [f"ai:run_agent:ip:{_CLIENT}"]


async def test_storage_upload_limit_is_per_user(keys):
    """Both upload routes need a signed-in caller, so the limit is per user, never per IP."""
    from kirak.storage.router import _check_upload_rate_limit
    await _check_upload_rate_limit(_request(["10.0.0.0/8"]), {"user_id": 7})
    assert keys == ["storage:upload:user:7"]


async def test_payments_cost_limit(keys):
    from kirak.payments.router import _check_payment_cost_rate_limit
    await _check_payment_cost_rate_limit(_request(["10.0.0.0/8"]), "initiate")
    assert keys == [f"payments:initiate:ip:{_CLIENT}"]


def test_integrations_limit_ip():
    from kirak.integrations.router import _client_ip
    assert _client_ip(_request(["10.0.0.0/8"])) == _CLIENT
