# SPDX-License-Identifier: Apache-2.0
"""query-string filters are converted by the field's declared type, so MySQL and
PostgreSQL return the same rows. Before, PostgreSQL answered 500 for list filters and any
value that did not fit, MySQL cast silently ("abc" -> 0, "yes" -> 1), and the router turned
"1" into True and "007" into 7 even on string fields.

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres (``tests/docker-compose.yml``); SQLite is a temporary file.
"""
from __future__ import annotations

import os

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.kirak_instance import _register_exception_handlers
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODELS = {"filter_items": {
    "table": "filter_items", "id_type": "integer",
    "schema": {
        "qty": {"type": "integer"},
        "price": {"type": "decimal", "precision": 10, "scale": 2},
        "ratio": {"type": "float"},
        "active": {"type": "boolean"},
        "code": {"type": "string", "searchable": True},
        "due": {"type": "date"},
    },
    "access": {"fetch": [{"role": "*"}], "search": [{"role": "*"}], "count": [{"role": "*"}],
               "exists": [{"role": "*"}], "create": [{"role": "*"}]},
}}
ROWS = [
    {"qty": 1, "price": "9.50", "ratio": 0.5, "active": True, "code": "1", "due": "2026-01-01"},
    {"qty": 2, "price": "20.00", "ratio": 1.5, "active": False, "code": "007", "due": "2026-02-01"},
    {"qty": 3, "price": "35.25", "ratio": 2.5, "active": True, "code": "yes", "due": "2026-03-01"},
]


@pytest_asyncio.fixture(params=ENGINES)
async def client(request, tmp_path_factory):
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()

    async def execute(*statements):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    await execute("DROP TABLE IF EXISTS filter_items",
                  generate_create_table("filter_items", MODELS["filter_items"], request.param))
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    set_user_context({"role": "admin", "user_id": 1, "token": None})
    for row in ROWS:
        await engine.create("filter_items", row)
    app = FastAPI()
    _register_exception_handlers(app)
    app.include_router(engine.router())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        await execute("DROP TABLE IF EXISTS filter_items")
        await db.disconnect()


async def _ids(client, query):
    response = await client.get(f"/filter_items/fetch?{query}&order_by=id")
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()["data"]]


@pytest.mark.parametrize("query, ids", [
    ("qty=2", [2]),
    ("qty__gt=1", [2, 3]),
    ("qty__in=1,3", [1, 3]),
    ("qty__in=[1,3]", [1, 3]),
    ("qty__not_in=1,3", [2]),
    ("qty__between=2,3", [2, 3]),
    ("qty__between=[1,3]", [1, 2, 3]),  # The array form http-api.md documents
    ("due__between=[2026-01-15,2026-02-15]", [2]),
    ("price__gte=20", [2, 3]),
    ("price=9.5", [1]),
    ("ratio__lt=2", [1, 2]),
    ("active=true", [1, 3]),
    ("active=0", [2]),
    ("code=1", [1]),
    ("code=007", [2]),
    ("code=yes", [3]),
    ("code__in=1,yes", [1, 3]),
    ("due__gte=2026-02-01", [2, 3]),
    ("qty__ne=2", [1, 3]),
    ("qty__gte=2", [2, 3]),
    ("qty__lte=2", [1, 2]),
    ("qty__lt=2", [1]),
    ("code__like=0", [2]),
    ("code__ilike=YES", [3]),
    ("due__is_null=true", []),
    ("due__is_not_null=true", [1, 2, 3]),
])
async def test_filters_match_the_same_rows_on_every_database(client, query, ids):
    assert await _ids(client, query) == ids


@pytest.mark.parametrize("query, field", [
    ("qty__gt=abc", "qty"),
    ("qty__in=1) OR (1=1", "qty"),
    ("qty=1.5", "qty"),
    ("price__gte=cheap", "price"),
    ("active=yes", "active"),
    ("due=tomorrow", "due"),
])
async def test_a_value_that_does_not_fit_the_field_is_a_400(client, query, field):
    response = await client.get(f"/filter_items/fetch?{query}")
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"] == "VALIDATION_ERROR" and f"Invalid filter value for {field}" in body["message"]


@pytest.mark.parametrize("where", [{"qty": None}, {"code__ne": None}, {"due__gte": None}, {"qty__not_in": [1, None]}])
async def test_a_null_value_is_a_400(client, where):
    """In SQL "qty = NULL" is true for no row, so it answered an empty list."""
    response = await client.post("/filter_items/fetch", json={"where": where})
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"] == "VALIDATION_ERROR" and "cannot be null" in body["message"]


async def test_a_null_graphql_filter_is_a_400(client):
    response = await client.post("/graphql", json={"query": "{ filter_items(qty: null) { id } }"})
    assert response.status_code == 400, response.text
    assert "cannot be null" in response.text


@pytest.mark.parametrize("query", ["qty__between=[2]", "qty__between=1,2,3", "qty__between=[]"])
async def test_between_needs_exactly_two_values(client, query):
    response = await client.get(f"/filter_items/fetch?{query}")
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"] == "VALIDATION_ERROR" and "BETWEEN" in body["message"]


@pytest.mark.parametrize("route", ["count", "exists", "search"])
async def test_the_other_read_routes_convert_too(client, route):
    response = await client.get(f"/filter_items/{route}?qty__in=1,3")
    assert response.status_code == 200, response.text
