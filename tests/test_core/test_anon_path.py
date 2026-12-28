# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Anonymous / public access path (SP-0a / SP-0.1).

A model whose `access` rule for an operation includes {"role": "*"} is
reachable with no credential (guest principal). Rate limiting still applies
and is keyed by client IP -- never rejected for a missing principal.
"""
import pytest

from kirak.core.operations.fetch import _fetch
from tests.test_core._contract_helpers import fake_kirak

_PUBLIC_MODEL = {
    "table_name": "public_notes",
    "fields": {"title": {"type": "string"}, "body": {"type": "text"}},
    "access": {"fetch": [{"role": "*"}]},
}


@pytest.mark.asyncio
async def test_guest_can_read_public_model():
    k = fake_kirak({"public_notes": _PUBLIC_MODEL})
    result = await _fetch(k, "public_notes", {}, {"role": "guest", "token": None})
    assert result["status"] == "success"
    assert result["data"] == []


@pytest.mark.asyncio
async def test_rate_limit_key_for_guest_is_ip_based(monkeypatch):
    """check_rate_limit builds an IP-keyed key for an unauthenticated request
    and never touches a principal. A 429 uses the canonical envelope."""
    from kirak.core.utils import crud_rate_limit
    from kirak.core.utils.crud_rate_limit import check_rate_limit
    from starlette.requests import Request

    captured = {}

    async def _fake_enforce(key, max_requests, window_seconds, db=None, logger=None):
        captured["key"] = key
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=429,
            content={"statusCode": 429, "status": "error",
                     "error": "RATE_LIMIT_EXCEEDED", "message": "slow down", "data": None},
            headers={"Retry-After": "42"},
        ), {}

    monkeypatch.setattr(crud_rate_limit, "enforce_rate_limit", _fake_enforce)

    scope = {
        "type": "http", "method": "GET", "path": "/throttled/fetch",
        "headers": [], "query_string": b"", "client": ("203.0.113.9", 12345),
    }
    request = Request(scope)

    k = fake_kirak({"throttled": {
        "table_name": "throttled",
        "fields": {"x": {"type": "string"}},
        "access": {"fetch": [{"role": "*"}]},
        "rate_limit": {"max_requests": 3, "window_seconds": 60, "per": "ip"},
    }})

    resp, hdrs = await check_rate_limit(k, "throttled", "fetch", request)
    assert resp is not None
    assert resp.status_code == 429
    assert captured["key"] == "crud:throttled:fetch:ip:203.0.113.9"
    assert resp.headers.get("Retry-After") == "42"
