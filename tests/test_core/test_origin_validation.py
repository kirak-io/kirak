# SPDX-License-Identifier: Apache-2.0
"""REST routes are not reachable through DNS rebinding.

OriginValidationMiddleware closes the DNS rebinding vector for REST routes:
browser requests with an Origin not in the allowlist are rejected with 403;
requests without an Origin (API clients, mobile apps, curl) pass through.
"""
import json

import httpx
import pytest
from fastapi import FastAPI

from kirak.kirak_instance import create_app


def _project_app(tmp_path, monkeypatch, manifest_data):
    (tmp_path / "kirak.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    app = create_app(title="t", models_path="models")

    from fastapi import Request

    @app.get("/ping")
    async def ping(request: Request):
        return {"ok": True}

    return app


async def _get(app, origin=None):
    headers = {"origin": origin} if origin else {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/ping", headers=headers)


BASE = {"database": {"name": "x"}, "base_url": "https://api.example.com"}


@pytest.mark.parametrize("cors, origin, status", [
    ({}, None, 200),                                                     # not a browser
    ({}, "https://evil.example", 403),                                   # DNS rebinding page
    ({}, "https://api.example.com", 200),                                # base_url's own origin
    ({"origins": ["https://app.example.com/"]}, "https://app.example.com", 200),
    ({"allow_origin_regex": r"https://.*\.example\.com"}, "https://admin.example.com", 200),
    ({"allow_origin_regex": r"https://.*\.example\.com"}, "https://example.com.evil.io", 403),
    ({"enabled": False, "origins": ["https://app.example.com"]}, "https://app.example.com", 403),
])
async def test_a_browser_origin_must_be_base_url_or_a_cors_origin(tmp_path, monkeypatch,
                                                                    cors, origin, status):
    app = _project_app(tmp_path, monkeypatch, {**BASE, "cors": cors})
    response = await _get(app, origin)
    assert response.status_code == status
    if status == 403:
        body = response.json()
        assert body["error"] == "PERMISSION_DENIED"
        assert body["statusCode"] == 403 and body["status"] == "error"
        assert response.headers.get("x-content-type-options") == "nosniff"


async def test_no_manifest_is_a_noop():
    """create_app() without models_path has no manifest; all requests pass through."""
    app = create_app(title="t")

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ping", headers={"origin": "https://anywhere.example"})
    assert response.status_code == 200


@pytest.mark.parametrize("factory", ["create_kirak_app", "create_auth_app"])
@pytest.mark.parametrize("origin, status", [(None, 200), ("https://evil.example", 403),
                                            ("https://api.example.com", 200)])
async def test_every_factory_checks_the_origin(tmp_path, monkeypatch, factory, origin, status):
    """create_kirak_app() and create_auth_app() added no Origin check, so their REST
    routes were open to DNS rebinding; only create_app() had it."""
    import kirak.kirak_instance as instance

    (tmp_path / "kirak.json").write_text(json.dumps(BASE), encoding="utf-8")
    (tmp_path / "models").mkdir()
    monkeypatch.chdir(tmp_path)
    app = instance.create_kirak_app(models_path="models") if factory == "create_kirak_app" else instance.create_auth_app()

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    # No lifespan: the middleware answers before any route, and /ping needs no database.
    response = await _get(app, origin)
    assert response.status_code == status
