"""A fetch without page or offset says whether rows were left out.

fetch returns a page of `limit` rows (10 by default). It reads one row more than the limit and
drops it, so `pagination.has_more` is right on every fetch without a COUNT query. A fetch that
left rows out with no `limit` given logs a warning naming the model, once per model.

Requires: KIRAK_INTEGRATION=1 + live DB containers (tests/docker-compose.yml).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from kirak.core.context import set_user_context
from kirak.core.operations import fetch as fetch_module

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


@pytest.fixture(autouse=True)
def _fresh_warnings():
    fetch_module._warned_cut_reads.clear()
    yield
    fetch_module._warned_cut_reads.clear()


async def _rows(engine, admin_user, name: str, count: int) -> None:
    set_user_context(admin_user)
    await engine.create("items", [{"name": name, "slug": f"{name}-{n}"} for n in range(count)])


async def _fetch(engine, admin_user, name: str, **options):
    set_user_context(admin_user)
    return await engine.fetch("items", {"name": name}, **options)


class TestHasMore:
    async def test_more_rows_than_the_default_page(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-full", 11)

        r = await _fetch(crud_engine, admin_user, "hm-full")

        assert len(r["data"]) == 10
        assert r["pagination"] == {"limit": 10, "has_more": True}

    async def test_exactly_one_page(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-exact", 10)

        r = await _fetch(crud_engine, admin_user, "hm-exact")

        assert len(r["data"]) == 10
        assert r["pagination"] == {"limit": 10, "has_more": False}

    async def test_a_short_page(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-short", 3)

        r = await _fetch(crud_engine, admin_user, "hm-short")

        assert len(r["data"]) == 3
        assert r["pagination"] == {"limit": 10, "has_more": False}

    async def test_nothing_matched(self, crud_engine, admin_user):
        r = await _fetch(crud_engine, admin_user, "hm-none")

        assert r["data"] == []
        assert r["pagination"] == {"limit": 10, "has_more": False}

    async def test_a_given_limit(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-limit", 3)

        r = await _fetch(crud_engine, admin_user, "hm-limit", limit=2)

        assert len(r["data"]) == 2
        assert r["pagination"] == {"limit": 2, "has_more": True}

    async def test_page_and_offset_are_unchanged(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-page", 3)

        paged = await _fetch(crud_engine, admin_user, "hm-page", limit=2, page=2)
        offset = await _fetch(crud_engine, admin_user, "hm-page", limit=2, offset=0)

        assert len(paged["data"]) == 1
        assert paged["pagination"] == {"limit": 2, "page": 2, "offset": 2, "total": 3,
                                       "total_pages": 2, "has_more": False}
        assert len(offset["data"]) == 2
        assert offset["pagination"]["has_more"] is True
        assert offset["pagination"]["total"] == 3


class TestWarning:
    async def test_a_cut_read_without_a_limit_warns_once(self, crud_engine, admin_user, monkeypatch):
        await _rows(crud_engine, admin_user, "hm-warn", 11)
        warning = Mock()
        monkeypatch.setattr(crud_engine.logger, "warning", warning)

        await _fetch(crud_engine, admin_user, "hm-warn")
        await _fetch(crud_engine, admin_user, "hm-warn")

        assert warning.call_count == 1
        message = warning.call_args.args[0] % warning.call_args.args[1:]
        assert "items" in message and "limit=" in message

    async def test_a_given_limit_does_not_warn(self, crud_engine, admin_user, monkeypatch):
        await _rows(crud_engine, admin_user, "hm-nowarn", 3)
        warning = Mock()
        monkeypatch.setattr(crud_engine.logger, "warning", warning)

        await _fetch(crud_engine, admin_user, "hm-nowarn", limit=2)

        warning.assert_not_called()

    async def test_a_whole_read_does_not_warn(self, crud_engine, admin_user, monkeypatch):
        await _rows(crud_engine, admin_user, "hm-whole", 3)
        warning = Mock()
        monkeypatch.setattr(crud_engine.logger, "warning", warning)

        await _fetch(crud_engine, admin_user, "hm-whole")

        warning.assert_not_called()


class TestQueryCache:
    async def test_a_cached_answer_keeps_has_more(self, crud_engine, admin_user):
        await _rows(crud_engine, admin_user, "hm-cache", 11)
        store = {}

        async def get_cached(model, sql, params):
            return store.get((model, sql, params))

        async def set_cached(model, sql, params, response, ttl):
            store[(model, sql, params)] = response

        with patch.object(fetch_module, "resolve_cache_config", return_value={"ttl_seconds": 60}), \
                patch.object(fetch_module, "get_cached", AsyncMock(side_effect=get_cached)), \
                patch.object(fetch_module, "set_cached", AsyncMock(side_effect=set_cached)):
            first = await _fetch(crud_engine, admin_user, "hm-cache")
            second = await _fetch(crud_engine, admin_user, "hm-cache")

        assert len(store) == 1
        assert second == first
        assert second["pagination"] == {"limit": 10, "has_more": True}
        assert len(second["data"]) == 10
