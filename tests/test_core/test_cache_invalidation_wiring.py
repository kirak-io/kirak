# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests that the six mutation operation functions (and their bulk variants)
call invalidate_after_write correctly, and that _graphql()'s mutation path
flushes deferred invalidations only after a successful commit.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.manifest import CacheManifest
from kirak.core.operations.create import _create, _bulk_create
from kirak.core.operations.update import _update, _bulk_update
from kirak.core.operations.delete import _delete, _bulk_delete
from kirak.core.operations.destroy import _destroy, _bulk_destroy
from kirak.core.operations.upsert import _upsert
from kirak.core.operations.restore import _restore
from kirak.core.exceptions import ValidationError

_ADMIN = {"id": 1, "role": "admin", "token": "tok"}


def _make_kirak(models, cache_enabled=True):
    """cache_enabled=True mirrors a model that opted in via its own "cache"
    block or the kirak.json default - matches most of this file's tests,
    which are about invalidation *shape* (REST-immediate vs GraphQL-deferred),
    not about the opt-in gate itself (see TestInvalidationRespectsOptIn).
    Uses the real CacheManifest dataclass, not a MagicMock, so
    resolve_cache_config sees an actual bool - a bare MagicMock's
    auto-attributes are truthy regardless of what's being tested, which would
    silently hide the exact bug this gate exists to catch (invalidating
    writes for models that never opted into caching)."""
    cursor = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=[])
    cursor.fetchone = AsyncMock(return_value=None)
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)
    cursor.rowcount = 0
    cursor.lastrowid = None

    txn = AsyncMock()
    txn.__aenter__ = AsyncMock(return_value=txn)
    txn.__aexit__ = AsyncMock(return_value=None)

    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    conn.transaction = MagicMock(return_value=txn)
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)

    db = MagicMock()
    db.dialect = None
    db.acquire = MagicMock(return_value=conn)

    kirak = MagicMock()
    kirak.db = db
    kirak.models = models
    kirak.logger = MagicMock()
    kirak.manifest.cache = CacheManifest(enabled=cache_enabled)
    return kirak, cursor


def _make_injected_conn(fetchone_return=None, fetchall_return=None, rowcount=0, lastrowid=None):
    """A standalone connection object standing in for one GraphQL injected -
    conn_ctx/txn_ctx yield an injected conn unchanged (no __aenter__ needed on
    the conn itself), but the operation still calls conn.cursor()."""
    cursor = AsyncMock()
    cursor.fetchone = AsyncMock(return_value=fetchone_return)
    cursor.fetchall = AsyncMock(return_value=fetchall_return or [])
    cursor.__aenter__ = AsyncMock(return_value=cursor)
    cursor.__aexit__ = AsyncMock(return_value=None)
    cursor.rowcount = rowcount
    cursor.lastrowid = lastrowid

    conn = AsyncMock()
    conn.cursor = MagicMock(return_value=cursor)
    # AsyncMock auto-vivifies undefined attributes instead of raising, so a
    # getattr(conn, "_kirak_pending_cache_invalidations", None) done to check
    # "was anything queued" would see a phantom child mock, not None. Set it
    # explicitly so that check behaves the way it does against a real conn.
    conn._kirak_pending_cache_invalidations = None
    return conn


# ---------------------------------------------------------------------------
# Each mutation invalidates once it wrote something, and not when it wrote nothing
# ---------------------------------------------------------------------------

_CREATE_MODEL = {
    "table": "widgets", "id_type": "integer",
    "access": {"create": [{"role": "admin"}]},
    "schema": {"name": {"type": "string"}},
}
_UPDATE_MODEL = {
    "table": "widgets", "id_type": "integer",
    "access": {"update": [{"role": "admin"}]},
    "schema": {"name": {"type": "string"}},
}
_DELETE_MODEL = {
    "table": "widgets", "id_type": "integer",
    "soft_delete": True,
    "access": {"delete": [{"role": "admin"}]},
    "schema": {"name": {"type": "string"}},
}
_DESTROY_MODEL = {
    "table": "widgets", "id_type": "integer",
    "access": {"destroy": [{"role": "admin"}]},
    "schema": {"name": {"type": "string"}},
}
_UPSERT_MODEL = {
    "table": "widgets", "id_type": "integer",
    "access": {"create": [{"role": "admin"}], "upsert": [{"role": "admin"}]},
    "schema": {
        "email": {"type": "string", "unique": True},
        "name": {"type": "string"},
    },
}
_RESTORE_MODEL = {
    "table": "widgets", "id_type": "integer",
    "soft_delete": True,
    "access": {"restore": [{"role": "admin"}]},
    "schema": {"name": {"type": "string"}},
}

_CREATE = {"data": {"name": "x"}}
_UPDATE = {"data": {"name": "y"}, "where": {"id": 1}}
_UPSERT = {"where": {"email": "a@b.com"}, "data": {"name": "x"}}
_RESTORE = {"where": {"id": 1}}

# (operation, model, params, cursor state after the write, invalidates)
_WRITES = {
    "create": (_create, _CREATE_MODEL, _CREATE, {"lastrowid": 1}, True),
    "create-nothing-inserted": (_create, _CREATE_MODEL, _CREATE, {"lastrowid": None}, False),
    # fetchone: MySQL's auto_increment_increment
    "bulk-create": (_bulk_create, _CREATE_MODEL, [{"name": "a"}, {"name": "b"}],
                    {"fetchall": [{"id": 1}, {"id": 2}], "fetchone": {"step": 1}, "lastrowid": 1}, True),
    "update": (_update, _UPDATE_MODEL, _UPDATE, {"rowcount": 1, "fetchall": [{"id": 1}]}, True),
    "update-nothing-matched": (_update, _UPDATE_MODEL, _UPDATE, {"rowcount": 0}, False),
    "bulk-update": (_bulk_update, _UPDATE_MODEL, [{"id": 1, "name": "y"}],
                    {"rowcount": 1, "fetchall": [{"id": 1}]}, True),
    "delete": (_delete, _DELETE_MODEL, {"where": {"id": 1}}, {"rowcount": 1}, True),
    "delete-nothing-matched": (_delete, _DELETE_MODEL, {"where": {"id": 1}}, {"rowcount": 0}, False),
    "bulk-delete": (_delete, _DELETE_MODEL, {"where": {"id__in": [1, 2]}}, {"rowcount": 1}, True),
    "bulk-delete-nothing-matched": (_delete, _DELETE_MODEL, {"where": {"id__in": [1, 2]}}, {"rowcount": 0}, False),
    "destroy": (_destroy, _DESTROY_MODEL, {"where": {"id": 1}}, {"rowcount": 1}, True),
    "destroy-nothing-matched": (_destroy, _DESTROY_MODEL, {"where": {"id": 1}}, {"rowcount": 0}, False),
    # No dialect: the MySQL path, whose id is LAST_INSERT_ID(id) (lastrowid).
    "upsert": (_upsert, _UPSERT_MODEL, _UPSERT, {"lastrowid": 5}, True),
    "restore": (_restore, _RESTORE_MODEL, _RESTORE, {"rowcount": 1}, True),
    "restore-nothing-matched": (_restore, _RESTORE_MODEL, _RESTORE, {"rowcount": 0}, False),
}


def _set_cursor(cursor, state):
    for key, value in state.items():
        if key in ("fetchall", "fetchone"):
            setattr(cursor, key, AsyncMock(return_value=value))
        else:
            setattr(cursor, key, value)


def _patched(operation):
    return patch(f"{operation.__module__}.invalidate_after_write", new=AsyncMock())


@pytest.mark.parametrize("case", list(_WRITES))
async def test_rest_write_invalidates_immediately_only_when_it_wrote(case):
    operation, model, params, state, invalidates = _WRITES[case]
    kirak, cursor = _make_kirak({"widgets": model})
    _set_cursor(cursor, state)
    with _patched(operation) as mock_inv:
        await operation(kirak, "widgets", params, _ADMIN, conn=None)
    if invalidates:
        mock_inv.assert_awaited_once_with(kirak, None, "widgets")
    else:
        mock_inv.assert_not_awaited()


@pytest.mark.parametrize("case", ["create", "update", "upsert"])
async def test_graphql_write_queues_on_the_injected_conn(case):
    operation, model, params, state, _ = _WRITES[case]
    kirak, _ = _make_kirak({"widgets": model})
    injected_conn = _make_injected_conn(
        fetchone_return=state.get("fetchone"), fetchall_return=state.get("fetchall"),
        rowcount=state.get("rowcount", 0), lastrowid=state.get("lastrowid"),
    )
    with _patched(operation) as mock_inv:
        await operation(kirak, "widgets", params, _ADMIN, conn=injected_conn)
    mock_inv.assert_awaited_once_with(kirak, injected_conn, "widgets")


async def test_upsert_without_a_key_is_refused_and_invalidates_nothing():
    """An upsert names its row's key in where; without one it is refused before any write."""
    kirak, cursor = _make_kirak({"widgets": _UPSERT_MODEL})
    with _patched(_upsert) as mock_inv, pytest.raises(ValidationError, match="where"):
        await _upsert(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=None)
    mock_inv.assert_not_awaited()


# ---------------------------------------------------------------------------
# invalidate_after_write's own opt-in gate - the real function, not mocked out
# ---------------------------------------------------------------------------
#
# The tests above patch invalidate_after_write itself, so none of them
# exercise its internal resolve_cache_config() gate. Without that
# gate, writes to models that never opted into caching would still INCR
# kirak:cache:gen:* in Redis whenever KIRAK_REDIS_URL is set. These tests call the real invalidate_after_write
# and assert on the Redis client it would talk to, not on invalidate_after_write
# itself.


class TestInvalidationRespectsOptIn:
    async def test_caching_disabled_never_touches_redis(self):
        kirak, cursor = _make_kirak({"widgets": _CREATE_MODEL}, cache_enabled=False)
        cursor.lastrowid = 1
        redis_client = AsyncMock()
        with patch("kirak.core.utils.query_cache.get_redis_client", new=AsyncMock(return_value=redis_client)):
            await _create(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=None)
        redis_client.incr.assert_not_awaited()

    async def test_caching_enabled_via_manifest_default_invalidates(self):
        kirak, cursor = _make_kirak({"widgets": _CREATE_MODEL}, cache_enabled=True)
        cursor.lastrowid = 1
        redis_client = AsyncMock()
        with patch("kirak.core.utils.query_cache.get_redis_client", new=AsyncMock(return_value=redis_client)):
            await _create(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=None)
        redis_client.incr.assert_awaited_once_with("kirak:cache:gen:widgets")

    async def test_model_level_opt_out_wins_over_manifest_default(self):
        model = {**_CREATE_MODEL, "cache": {"enabled": False}}
        kirak, cursor = _make_kirak({"widgets": model}, cache_enabled=True)
        cursor.lastrowid = 1
        redis_client = AsyncMock()
        with patch("kirak.core.utils.query_cache.get_redis_client", new=AsyncMock(return_value=redis_client)):
            await _create(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=None)
        redis_client.incr.assert_not_awaited()

    async def test_model_level_opt_in_wins_over_manifest_default(self):
        model = {**_CREATE_MODEL, "cache": {"enabled": True}}
        kirak, cursor = _make_kirak({"widgets": model}, cache_enabled=False)
        cursor.lastrowid = 1
        redis_client = AsyncMock()
        with patch("kirak.core.utils.query_cache.get_redis_client", new=AsyncMock(return_value=redis_client)):
            await _create(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=None)
        redis_client.incr.assert_awaited_once_with("kirak:cache:gen:widgets")

    async def test_graphql_injected_conn_also_respects_opt_out(self):
        """The GraphQL path (queue_invalidation) must be gated the same way as
        the REST path (invalidate_model) - the bug wasn't protocol-specific."""
        kirak, _ = _make_kirak({"widgets": _CREATE_MODEL}, cache_enabled=False)
        injected_conn = _make_injected_conn(lastrowid=1)
        await _create(kirak, "widgets", {"data": {"name": "x"}}, _ADMIN, conn=injected_conn)
        assert not getattr(injected_conn, "_kirak_pending_cache_invalidations", None)


# ---------------------------------------------------------------------------
# Sec 6.1: _graphql()'s mutation path flushes only after a successful commit
# ---------------------------------------------------------------------------


def _make_txn_kirak():
    """kirak facade whose db.acquire() yields a conn with a transaction() CM -
    matches test_graphql_mutation_txn.py's fixture shape."""
    txn = AsyncMock()
    txn.__aenter__ = AsyncMock(return_value=txn)
    txn.__aexit__ = AsyncMock(return_value=None)

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=txn)
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=None)

    db = MagicMock()
    db.acquire = MagicMock(return_value=conn)

    kirak = MagicMock()
    kirak.db = db
    kirak.models = {"widgets": _CREATE_MODEL}
    kirak.logger = MagicMock()
    return kirak


class TestGraphqlFlushWiring:
    async def test_successful_mutation_flushes_after_commit(self):
        from kirak.core.operations import graphql as gql

        kirak = _make_txn_kirak()

        translation = {"is_mutation": True, "operations": [{"operation": "create"}, {"operation": "create"}]}  # two root fields: one shared transaction
        with patch.object(gql, "KirakGraphQLTranslator") as MockTranslator, \
             patch.object(gql, "_run_operations", new=AsyncMock(return_value={})) as mock_run, \
             patch("kirak.core.utils.db_conn.flush_pending_invalidations", new=AsyncMock()) as mock_flush:
            MockTranslator.return_value.translate_to_operations.return_value = translation
            await gql._graphql(kirak, "widgets", {"query": "mutation { createWidget(input: {}) { id } }"}, _ADMIN)

        mock_flush.assert_awaited_once()
        # flushed on the same conn _run_operations was given
        flushed_conn = mock_flush.await_args.args[0]
        assert flushed_conn is mock_run.await_args.kwargs["conn"]

    async def test_failed_root_field_never_flushes(self):
        from kirak.core.operations import graphql as gql

        kirak = _make_txn_kirak()

        translation = {"is_mutation": True, "operations": [{"operation": "create"}, {"operation": "create"}]}  # two root fields: one shared transaction
        with patch.object(gql, "KirakGraphQLTranslator") as MockTranslator, \
             patch.object(gql, "_run_operations", new=AsyncMock(side_effect=RuntimeError("boom"))), \
             patch("kirak.core.utils.db_conn.flush_pending_invalidations", new=AsyncMock()) as mock_flush:
            MockTranslator.return_value.translate_to_operations.return_value = translation
            with pytest.raises(Exception):
                await gql._graphql(kirak, "widgets", {"query": "mutation { createWidget(input: {}) { id } }"}, _ADMIN)

        mock_flush.assert_not_awaited()
