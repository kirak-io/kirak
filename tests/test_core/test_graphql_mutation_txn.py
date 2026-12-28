"""A multi-root GraphQL mutation runs inside one transaction.

These are mock-level tests -- no live DB. They assert that:
  * MutationExecutor accepts a `conn`;
  * a mutation opens exactly one transaction and threads the same connection
    into every root field;
  * a query opens no transaction.
"""
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from kirak.core.operations import graphql as gql
from kirak.core.operations.graphql import MutationExecutor, _graphql
from tests.conftest import MockDialect


_MODELS = {
    "post": {
        "table": "post",
        "soft_delete": False,
        "access": {
            "create": [{"role": "admin"}],
            # "fetch" mirrors "search": GraphQL's term-less plain queries now
            # check "fetch" rules via _fetch, not "search" rules.
            "search": [{"role": "admin"}],
            "fetch":  [{"role": "admin"}],
            "fields": {"title": {"read": ["admin"]}},
        },
        "schema": {
            "id": {"type": "integer", "primary_key": True},
            "title": {"type": "string"},
        },
    },
}

_ADMIN = {"id": 1, "role": "admin", "token": "admin-tok"}


def _make_kirak():
    """kirak facade whose db.acquire() yields a conn with a transaction() CM."""
    txn = AsyncMock()
    txn.__aenter__ = AsyncMock(return_value=txn)
    txn.__aexit__ = AsyncMock(return_value=None)

    cursor = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=[])
    cursor.fetchone = AsyncMock(return_value=None)
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=txn)
    conn.cursor = MagicMock(return_value=cursor)
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)
    # AsyncMock auto-vivifies undefined attributes instead of raising, so
    # getattr(conn, "_kirak_pending_cache_invalidations", None) - which
    # flush_pending_invalidations relies on to no-op when nothing was queued -
    # would return a phantom child mock instead of None. Set it explicitly so
    # that guard behaves the way it does against a real connection.
    conn._kirak_pending_cache_invalidations = None

    db = MagicMock()
    db.dialect = MockDialect()  # transaction() reads its name
    db.acquire = MagicMock(return_value=conn)

    kirak = MagicMock()
    kirak.db = db
    kirak.models = _MODELS
    kirak.logger = MagicMock()
    # GraphQL runs the model hooks around every operation; with none registered they pass the payload through.
    kirak.run_hooks = AsyncMock(side_effect=lambda model, event, payload, user: payload)
    return kirak, conn


# ---------------------------------------------------------------------------
# Step 1 -- the review gate
# ---------------------------------------------------------------------------


def test_mutation_executor_accepts_conn():
    assert "conn" in inspect.signature(MutationExecutor.__init__).parameters


def test_mutation_executor_stores_conn():
    sentinel = object()
    ex = MutationExecutor(_make_kirak()[0], _ADMIN, conn=sentinel)
    assert ex.conn is sentinel


# ---------------------------------------------------------------------------
# Behavioural: mutation -> one transaction, shared conn on every root field
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_root_mutation_uses_one_shared_transaction(monkeypatch):
    kirak, conn = _make_kirak()
    calls = []

    async def fake_create(k, model_name, params, user, conn=None):
        calls.append(conn)
        return {"status": "success", "data": {"id": len(calls)}}

    monkeypatch.setattr(gql, "_create", fake_create)

    query = """
    mutation {
      a: createPost(input: { title: "a" })
      b: createPost(input: { title: "b" })
    }
    """
    result = await _graphql(kirak, "graphql", {"query": query}, _ADMIN)

    assert result["status"] == "success"
    # exactly one transaction opened for the whole mutation
    assert conn.transaction.call_count == 1
    # both root fields ran on the SAME connection object
    assert len(calls) == 2
    assert calls[0] is calls[1] is conn


@pytest.mark.asyncio
async def test_mutation_rolls_back_when_a_later_root_field_fails(monkeypatch):
    kirak, conn = _make_kirak()
    txn = conn.transaction.return_value
    calls = []

    async def fake_create(k, model_name, params, user, conn=None):
        calls.append(params["data"])
        if params["data"].get("title") == "boom":
            return {"status": "error", "message": "second field failed"}
        return {"status": "success", "data": {"id": 1}}

    monkeypatch.setattr(gql, "_create", fake_create)

    query = """
    mutation {
      ok: createPost(input: { title: "ok" })
      bad: createPost(input: { title: "boom" })
    }
    """
    from kirak.core.exceptions import KirakException

    with pytest.raises(KirakException):
        await _graphql(kirak, "graphql", {"query": query}, _ADMIN)

    # both fields were attempted, one transaction, and it exited via exception
    assert calls == [{"title": "ok"}, {"title": "boom"}]
    assert conn.transaction.call_count == 1
    exc = txn.__aexit__.call_args[0][0]
    assert exc is not None  # __aexit__ received an exception -> rollback


# ---------------------------------------------------------------------------
# Behavioural: query -> no transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_query_opens_no_transaction():
    kirak, conn = _make_kirak()

    query = "{ post { id title } }"
    result = await _graphql(kirak, "graphql", {"query": query}, _ADMIN)

    assert result["status"] == "success"
    conn.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_a_single_root_mutation_runs_as_a_rest_write(monkeypatch):
    """No shared transaction: the operation opens its own, so after_* hooks run after its commit."""
    kirak, conn = _make_kirak()
    calls = []

    async def fake_create(k, model_name, params, user, conn=None):
        calls.append(conn)
        return {"status": "success", "data": {"id": 1}}

    monkeypatch.setattr(gql, "_create", fake_create)
    result = await _graphql(kirak, "graphql", {"query": 'mutation { createPost(input: { title: "a" }) }'}, _ADMIN)

    assert result["status"] == "success"
    assert calls == [None]
    conn.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_a_single_root_mutation_inside_a_transaction_block_joins_it(monkeypatch):
    from kirak.core.utils.db_conn import transaction

    kirak, conn = _make_kirak()
    calls = []

    async def fake_create(k, model_name, params, user, conn=None):
        calls.append(conn)
        return {"status": "success", "data": {"id": 1}}

    monkeypatch.setattr(gql, "_create", fake_create)
    async with transaction(kirak.db) as block_conn:
        await _graphql(kirak, "graphql", {"query": 'mutation { createPost(input: { title: "a" }) }'}, _ADMIN)

    assert calls == [block_conn]
    assert conn.transaction.call_count == 1  # the block's only
