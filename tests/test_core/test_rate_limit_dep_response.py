# SPDX-License-Identifier: Apache-2.0
"""A custom route limited by rate_limit_dep answers 429 like a CRUD route:
error RATE_LIMIT_EXCEEDED and a Retry-After with the limiter's seconds."""
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.utils import crud_rate_limit
from kirak.core.utils.crud_rate_limit import rate_limit_dep
from kirak.kirak_instance import _register_exception_handlers

RETRY_AFTER = 17


def _client():
    app = FastAPI()
    _register_exception_handlers(app)

    @app.get("/search", dependencies=[Depends(rate_limit_dep("search:global", 10, 60))])
    async def search():
        return {"ok": True}

    return TestClient(app)


def test_custom_route_429_matches_crud_429(monkeypatch):
    async def limited(key, max_requests, window_seconds, db=None, logger=None):
        return JSONResponse(status_code=429, content={}, headers={"Retry-After": str(RETRY_AFTER)}), {}

    monkeypatch.setattr(crud_rate_limit, "enforce_rate_limit", limited)
    response = _client().get("/search")
    assert response.status_code == 429
    assert response.json()["error"] == "RATE_LIMIT_EXCEEDED"
    assert response.headers.get("retry-after") == str(RETRY_AFTER)
