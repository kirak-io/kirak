"""Multi-root GraphQL mutations are atomic (all commit or all roll back).

Requires ``KIRAK_INTEGRATION=1`` and live MySQL + Postgres
(``tests/docker-compose.yml``); SQLite is a temporary file. The whole module is skipped otherwise.
"""
from __future__ import annotations

import os

import pytest

from kirak.core.context import set_user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)


_ADMIN = {"id": 999, "role": "admin", "token": "admin-token", "status_code": 200}


async def _run_graphql(kirak, query: str):
    """Return (status_code, payload). `_graphql` raises on any operation error."""
    set_user_context(_ADMIN)
    try:
        res = await kirak.graphql({"query": query})
        return res.get("statusCode", 200), res
    except KirakException as exc:
        return getattr(exc, "status_code", 500), None


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ENGINES)
async def test_multi_root_mutation_rolls_back_on_failure(engine, kirak_app_factory):
    kirak = await kirak_app_factory(engine)
    query = """
    mutation {
      createPost(input: { title: "keep or roll back" })
      createComment(input: { post_id: 999999, body: "orphan" })
    }
    """
    status_code, _ = await _run_graphql(kirak, query)
    assert status_code >= 400

    set_user_context(_ADMIN)
    check = await kirak.fetch("post", {"title": "keep or roll back"})
    assert not check["data"]  # first field's write was rolled back (no rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ENGINES)
async def test_multi_root_mutation_commits_all_on_success(engine, kirak_app_factory):
    kirak = await kirak_app_factory(engine)
    query = """
    mutation {
      a: createPost(input: { title: "alpha" })
      b: createPost(input: { title: "beta" })
    }
    """
    status_code, payload = await _run_graphql(kirak, query)
    assert status_code == 200
    assert payload["status"] == "success"

    set_user_context(_ADMIN)
    got = await kirak.fetch("post", {"title__in": ["alpha", "beta"]})
    assert len(got["data"]) == 2
