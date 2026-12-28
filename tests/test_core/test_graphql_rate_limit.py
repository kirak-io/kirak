"""POST /graphql counts against each queried model's rate limit, as the REST routes do."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from kirak.core.operations.graphql import rate_limit_targets

_MODELS = {
    "posts": {"table": "posts", "schema": {"title": {"type": "string"}}},
    "order_items": {"table": "order_items", "slug": "orders", "schema": {"qty": {"type": "integer"}}},
}


class TestRateLimitTargets:
    @pytest.mark.parametrize("query, expected", [
        ("{ posts { id } }", [("posts", "fetch")]),
        ('{ posts(search: "x") { id } }', [("posts", "search")]),
        ("{ posts_aggregate { count } }", [("posts", "search")]),
        ("{ orders { id } }", [("order_items", "fetch")]),
        ('mutation { createPosts(input: {title: "x"}) { id } }', [("posts", "create")]),
        ("mutation { destroyOrderItems(ids: [1]) { id } }", [("order_items", "destroy")]),
        ("{ a: posts { id } b: posts { id } order_items { id } }", [("posts", "fetch"), ("order_items", "fetch")]),
    ])
    def test_targets(self, query, expected):
        assert rate_limit_targets(_MODELS, query) == expected

    def test_search_from_a_variable(self):
        query = "query($q: String) { posts(search: $q) { id } }"
        assert rate_limit_targets(_MODELS, query, {"q": "x"}) == [("posts", "search")]
        assert rate_limit_targets(_MODELS, query, {}) == [("posts", "fetch")]

    def test_skipped_field_is_not_counted(self):
        assert rate_limit_targets(_MODELS, "{ posts @skip(if: true) { id } order_items { id } }") == [
            ("order_items", "fetch")]

    @pytest.mark.parametrize("query", ["{ nope { id } }", "not graphql", "", "{ __schema { types { name } } }"])
    def test_unknown_or_invalid_counts_nothing(self, query):
        """The translation answers these; the limits have nothing to count."""
        assert rate_limit_targets(_MODELS, query) == []


def _client(monkeypatch, refuse_model=None):
    from kirak.core import crud_router

    calls = []

    async def fake_rl(kirak, model_name, operation, request):
        calls.append((model_name, operation))
        if model_name == refuse_model:
            return JSONResponse(status_code=429, content={"error": "RATE_LIMIT_EXCEEDED"}), {}
        return None, {"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "9" if model_name == "posts" else "3",
                      "X-RateLimit-Reset": "1"}

    monkeypatch.setattr("kirak.core.utils.crud_rate_limit.check_rate_limit", fake_rl)
    kirak = MagicMock()
    kirak.models = _MODELS
    kirak.graphql = AsyncMock(return_value={"status": "success", "data": {}})
    app = FastAPI()
    app.include_router(crud_router.get_router(kirak))
    return TestClient(app), kirak, calls


class TestRoute:
    def test_every_queried_model_is_checked(self, monkeypatch):
        client, kirak, calls = _client(monkeypatch)
        response = client.post("/graphql", json={"query": "{ posts { id } order_items { id } }"})
        assert response.status_code == 200
        assert calls == [("posts", "fetch"), ("order_items", "fetch")]
        # The tightest limit is the one the caller hits first.
        assert response.headers["X-RateLimit-Remaining"] == "3"

    def test_a_limited_model_refuses_the_whole_document(self, monkeypatch):
        client, kirak, _ = _client(monkeypatch, refuse_model="order_items")
        response = client.post("/graphql", json={"query": "{ posts { id } order_items { id } }"})
        assert response.status_code == 429
        kirak.graphql.assert_not_awaited()
