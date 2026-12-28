# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Lock the request shape for delete / destroy: the filters in the query string, handed to the
operation as {"where": {...}}. Some clients and proxies drop a DELETE body, so there is none.
"""
from fastapi.testclient import TestClient

from kirak.core.crud_router import get_router
from kirak.kirak_instance import create_app


class _RecordingKirak:
    def __init__(self):
        self.models = {"widgets": {}}
        self.db = None
        self.calls = []

    async def dispatch(self, model, operation, params):
        self.calls.append((operation, model, params))
        return {"statusCode": 200, "status": "success",
                "message": "ok", "data": {"deleted_count": 1}, "pagination": None}


def _client():
    k = _RecordingKirak()
    app = create_app(title="t")
    app.include_router(get_router(k))
    return TestClient(app, raise_server_exceptions=False), k


def test_delete_forwards_the_query_string_as_where():
    client, k = _client()
    r = client.request("DELETE", "/widgets/delete?status__ne=old")
    assert r.status_code == 200
    assert r.json()["status"] == "success"
    assert k.calls == [("delete", "widgets", {"where": {"status__ne": "old"}})]


def test_destroy_forwards_the_query_string_as_where():
    client, k = _client()
    r = client.request("DELETE", "/widgets/destroy?id=9")
    assert r.status_code == 200
    assert k.calls == [("destroy", "widgets", {"where": {"id": "9"}})]


def test_chunk_size_is_an_option_not_a_filter():
    client, k = _client()
    client.request("DELETE", "/widgets/delete?id__in=1,2,3&chunk_size=2")
    assert k.calls == [("delete", "widgets", {"chunk_size": "2", "where": {"id__in": "1,2,3"}})]


def test_a_read_takes_the_query_string_or_a_body():
    client, k = _client()
    client.get("/widgets/fetch?status=open&limit=5")
    client.post("/widgets/fetch", json={"where": {"limit": 3}, "limit": 5})
    assert k.calls == [
        ("fetch", "widgets", {"limit": "5", "where": {"status": "open"}}),
        ("fetch", "widgets", {"where": {"limit": 3}, "limit": 5}),
    ]


def test_a_delete_body_is_not_read():
    client, k = _client()
    client.request("DELETE", "/widgets/delete", json={"where": {"id": 1}})
    assert k.calls == [("delete", "widgets", {})]
