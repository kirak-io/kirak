# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""CRUD router: slug resolves to the real model name before dispatch."""
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.crud_router import get_router
from kirak.kirak_instance import create_app


_SLUG_MODEL = {
    "blog_posts": {
        "table": "blog_posts",
        "slug": "articles",
        "schema": {"title": {"type": "string"}},
        "access": {"fetch": [{"role": "guest"}], "create": [{"role": "user"}]},
    }
}
_NO_SLUG_MODEL = {
    "widgets": {
        "table": "widgets",
        "schema": {"name": {"type": "string"}},
        "access": {"fetch": [{"role": "guest"}]},
    }
}

_SUCCESS = {"statusCode": 200, "status": "success", "message": "ok", "data": [], "pagination": None}


def _client(models, fetch_side_effect=None):
    kirak = MagicMock()
    kirak.models = models
    kirak.manifest.rate_limit.enabled = False
    kirak.dispatch = AsyncMock(return_value=_SUCCESS)
    if fetch_side_effect:
        kirak.dispatch.side_effect = fetch_side_effect
    app = create_app(title="t")
    app.include_router(get_router(kirak))
    return TestClient(app, raise_server_exceptions=False), kirak


class TestSlugRouting:
    def test_slug_path_dispatches_to_real_model_name(self):
        client, kirak = _client(_SLUG_MODEL)
        r = client.get("/articles/fetch")
        assert r.status_code == 200
        kirak.dispatch.assert_called_once()
        model_name = kirak.dispatch.call_args[0][0]
        assert model_name == "blog_posts"

    def test_model_key_path_still_returns_404_when_slug_differs(self):
        client, _ = _client(_SLUG_MODEL)
        r = client.get("/blog_posts/fetch")
        assert r.status_code == 404

    def test_no_slug_model_still_routes_by_key(self):
        client, kirak = _client(_NO_SLUG_MODEL)
        r = client.get("/widgets/fetch")
        assert r.status_code == 200
        kirak.dispatch.assert_called_once()
        model_name = kirak.dispatch.call_args[0][0]
        assert model_name == "widgets"

    def test_internal_model_behind_slug_returns_404(self):
        models = {
            "secrets": {
                "table": "secrets",
                "slug": "hidden",
                "internal": True,
                "schema": {"value": {"type": "string"}},
                "access": {},
            }
        }
        client, _ = _client(models)
        r = client.get("/hidden/fetch")
        assert r.status_code == 404

    def test_singular_name_of_a_slug_hidden_model_returns_404(self):
        client, kirak = _client(_SLUG_MODEL)
        r = client.get("/blog_post/fetch")
        assert r.status_code == 404
        kirak.dispatch.assert_not_called()
