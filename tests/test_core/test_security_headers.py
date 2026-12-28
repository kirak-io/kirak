# SPDX-License-Identifier: Apache-2.0
"""Strict-Transport-Security is opt-in through kirak.json "hsts"; the other
security headers are always sent."""
import json

import httpx
import pytest

from kirak.kirak_instance import create_app

HSTS = "strict-transport-security"
HSTS_VALUE = "max-age=31536000"


async def _get(tmp_path, monkeypatch, manifest_data):
    (tmp_path / "kirak.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    app = create_app(title="t", models_path="models")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/docs")


BASE = {"database": {"name": "x"}, "base_url": "https://api.example.com"}


async def test_hsts_is_off_by_default(tmp_path, monkeypatch):
    response = await _get(tmp_path, monkeypatch, BASE)
    assert HSTS not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_hsts_is_sent_when_enabled(tmp_path, monkeypatch):
    response = await _get(tmp_path, monkeypatch, {**BASE, "hsts": True})
    assert response.headers[HSTS] == HSTS_VALUE
    assert response.headers["x-frame-options"] == "DENY"
