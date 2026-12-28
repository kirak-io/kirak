# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the Redis-backed generational query cache (query_cache.py)."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kirak.core.utils.query_cache import (
    flush_pending_invalidations,
    get_cached,
    invalidate_model,
    queue_invalidation,
    resolve_cache_config,
    set_cached,
)

_PATCH = "kirak.core.utils.query_cache.get_redis_client"


def _make_client(get_return=None, incr_return=1):
    client = AsyncMock()
    client.get = AsyncMock(return_value=get_return)
    client.set = AsyncMock(return_value=True)
    client.incr = AsyncMock(return_value=incr_return)
    return client


# ---------------------------------------------------------------------------
# get_cached
# ---------------------------------------------------------------------------


class TestGetCached:
    async def test_fail_open_when_no_redis(self):
        with patch(_PATCH, new=AsyncMock(return_value=None)):
            result = await get_cached("posts", "SELECT * FROM posts", ())
        assert result is None

    async def test_miss_returns_none(self):
        client = _make_client(get_return=None)
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            result = await get_cached("posts", "SELECT * FROM posts", ())
        assert result is None

    async def test_hit_returns_parsed_json(self):
        payload = {"status": "success", "data": [{"id": 1}]}
        client = _make_client()
        # First .get() call reads the generation counter, second reads the entry.
        client.get = AsyncMock(side_effect=["3", json.dumps(payload)])
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            result = await get_cached("posts", "SELECT * FROM posts", (1,))
        assert result == payload

    async def test_reads_generation_before_entry(self):
        client = _make_client(get_return=None)
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await get_cached("posts", "SELECT * FROM posts", ())
        first_key = client.get.call_args_list[0].args[0]
        assert first_key == "kirak:cache:gen:posts"

    async def test_fail_open_on_redis_exception(self):
        client = AsyncMock()
        client.get = AsyncMock(side_effect=ConnectionError("boom"))
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            result = await get_cached("posts", "SELECT * FROM posts", ())
        assert result is None

    async def test_different_params_produce_different_keys(self):
        client = _make_client(get_return=None)
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await get_cached("posts", "SELECT * FROM posts WHERE id = %s", (1,))
            key_a = client.get.call_args_list[-1].args[0]
            await get_cached("posts", "SELECT * FROM posts WHERE id = %s", (2,))
            key_b = client.get.call_args_list[-1].args[0]
        assert key_a != key_b


# ---------------------------------------------------------------------------
# set_cached
# ---------------------------------------------------------------------------


class TestSetCached:
    async def test_noop_when_no_redis(self):
        with patch(_PATCH, new=AsyncMock(return_value=None)):
            await set_cached("posts", "SELECT 1", (), {"data": []}, ttl=60)
        # no exception raised is the assertion

    async def test_sets_with_ttl(self):
        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await set_cached("posts", "SELECT 1", (), {"data": []}, ttl=45)
        _, kwargs = client.set.call_args
        assert kwargs.get("ex") == 45

    async def test_value_is_json_encoded_response(self):
        client = _make_client()
        response = {"status": "success", "data": [{"id": 1}]}
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await set_cached("posts", "SELECT 1", (), response, ttl=60)
        stored_value = client.set.call_args.args[1]
        assert json.loads(stored_value) == response

    async def test_fail_open_on_redis_exception(self):
        client = AsyncMock()
        client.get = AsyncMock(return_value=None)
        client.set = AsyncMock(side_effect=ConnectionError("boom"))
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await set_cached("posts", "SELECT 1", (), {"data": []}, ttl=60)
        # no exception raised is the assertion


# ---------------------------------------------------------------------------
# invalidate_model
# ---------------------------------------------------------------------------


class TestInvalidateModel:
    async def test_incrs_generation_key(self):
        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await invalidate_model("posts")
        client.incr.assert_awaited_once_with("kirak:cache:gen:posts")

    async def test_noop_when_no_redis(self):
        with patch(_PATCH, new=AsyncMock(return_value=None)):
            await invalidate_model("posts")

    async def test_fail_open_on_redis_exception(self):
        client = AsyncMock()
        client.incr = AsyncMock(side_effect=ConnectionError("boom"))
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await invalidate_model("posts")


# ---------------------------------------------------------------------------
# queue_invalidation / flush_pending_invalidations (Sec 6.1)
# ---------------------------------------------------------------------------


class TestQueueAndFlush:
    def test_queue_attaches_pending_set_to_conn(self):
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")
        assert conn._kirak_pending_cache_invalidations == {"posts"}

    def test_queue_multiple_models_accumulates(self):
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")
        queue_invalidation(conn, "users")
        assert conn._kirak_pending_cache_invalidations == {"posts", "users"}

    def test_queue_same_model_twice_dedupes(self):
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")
        queue_invalidation(conn, "posts")
        assert conn._kirak_pending_cache_invalidations == {"posts"}

    async def test_flush_invalidates_every_queued_model_once(self):
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")
        queue_invalidation(conn, "users")

        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await flush_pending_invalidations(conn)

        incr_keys = {call.args[0] for call in client.incr.call_args_list}
        assert incr_keys == {"kirak:cache:gen:posts", "kirak:cache:gen:users"}
        assert client.incr.await_count == 2

    async def test_flush_clears_pending_set(self):
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")

        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await flush_pending_invalidations(conn)

        assert conn._kirak_pending_cache_invalidations == set()

    async def test_flush_is_noop_when_nothing_queued(self):
        class Conn:
            pass

        conn = Conn()
        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            await flush_pending_invalidations(conn)
        client.incr.assert_not_awaited()

    async def test_rollback_means_flush_never_called_so_no_incr(self):
        """Simulates Sec 6.1's rollback path: a later root field raises before
        the caller ever reaches flush_pending_invalidations, so nothing queued
        for an earlier, now-rolled-back write is ever INCR'd."""
        class Conn:
            pass

        conn = Conn()
        queue_invalidation(conn, "posts")

        client = _make_client()
        with patch(_PATCH, new=AsyncMock(return_value=client)):
            try:
                queue_invalidation(conn, "users")
                raise RuntimeError("later root field failed")
            except RuntimeError:
                pass  # transaction rolls back here; flush_pending_invalidations is never called

        client.incr.assert_not_called()


# ---------------------------------------------------------------------------
# resolve_cache_config
# ---------------------------------------------------------------------------


def _make_kirak(models=None, cache_enabled=False, default_ttl=60):
    kirak = MagicMock()
    kirak.models = models or {}
    kirak.manifest.cache.enabled = cache_enabled
    kirak.manifest.cache.default_ttl_seconds = default_ttl
    return kirak


class TestResolveCacheConfig:
    def test_no_model_cache_block_manifest_disabled_returns_none(self):
        kirak = _make_kirak(models={"posts": {}}, cache_enabled=False)
        assert resolve_cache_config(kirak, "posts") is None

    def test_no_model_cache_block_manifest_enabled_inherits_default_ttl(self):
        kirak = _make_kirak(models={"posts": {}}, cache_enabled=True, default_ttl=90)
        result = resolve_cache_config(kirak, "posts")
        assert result == {"enabled": True, "ttl_seconds": 90}

    def test_model_explicit_enabled_false_returns_none_even_if_manifest_on(self):
        kirak = _make_kirak(
            models={"posts": {"cache": {"enabled": False}}}, cache_enabled=True
        )
        assert resolve_cache_config(kirak, "posts") is None

    def test_model_explicit_enabled_true_with_own_ttl(self):
        kirak = _make_kirak(
            models={"posts": {"cache": {"enabled": True, "ttl_seconds": 30}}},
            cache_enabled=False,
        )
        result = resolve_cache_config(kirak, "posts")
        assert result == {"enabled": True, "ttl_seconds": 30}

    def test_model_enabled_true_without_ttl_inherits_manifest_default(self):
        kirak = _make_kirak(
            models={"posts": {"cache": {"enabled": True}}},
            cache_enabled=False,
            default_ttl=120,
        )
        result = resolve_cache_config(kirak, "posts")
        assert result == {"enabled": True, "ttl_seconds": 120}

    def test_unknown_model_treated_as_empty_config(self):
        kirak = _make_kirak(models={}, cache_enabled=False)
        assert resolve_cache_config(kirak, "ghost") is None
