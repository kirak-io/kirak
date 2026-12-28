"""
CRUD integration tests -- the full cycle runs against MySQL, PostgreSQL and SQLite.

Requires: KIRAK_INTEGRATION=1 + live DB containers (tests/docker-compose.yml).

Dispatch() uses the "no-request + user context" fast path: set_user_context() is
called before each operation so no HTTP auth dependency is needed. Filters are passed
at the top level of params, as the REST routes and the kirak facade pass them; a failed
operation raises a KirakException.
"""
from __future__ import annotations

import pytest

from kirak.core.context import set_user_context
from kirak.core.exceptions import KirakException

# The database fixtures are module-scoped, so the tests share their event loop.
pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _su(user: dict) -> None:
    """Set user context -- allows dispatch() to bypass HTTP auth."""
    set_user_context(user)


def _ok(result: dict, label: str = "") -> None:
    assert result.get("status") == "success", f"[{label}] expected success: {result}"
    assert result.get("statusCode", 999) < 400, f"[{label}] bad statusCode: {result}"


async def _fails(coro, status: int) -> None:
    with pytest.raises(KirakException) as exc:
        await coro
    assert exc.value.status_code == status


# ---------------------------------------------------------------------------
# CRUD tests on every database
# ---------------------------------------------------------------------------


class TestCRUD:
    """Full CRUD cycle on every database, with the real drivers."""

    async def test_create_single(self, crud_engine, admin_user):
        _su(admin_user)
        r = await crud_engine.create("items", {"name": "Alpha", "slug": "alpha-m"})
        _ok(r, "create")
        assert r["data"]["id"] is not None

    async def test_create_missing_required_field_is_rejected(self, crud_engine, admin_user):
        _su(admin_user)
        await _fails(crud_engine.create("items", {"value": 5}), 400)

    async def test_create_access_denied_for_regular_user(self, crud_engine, regular_user):
        _su(regular_user)
        await _fails(crud_engine.create("items", {"name": "X", "slug": "x-deny"}), 403)

    async def test_fetch_all(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "All1", "slug": "fetch-all-1"})
        await crud_engine.create("items", {"name": "All2", "slug": "fetch-all-2"})
        r = await crud_engine.fetch("items", limit=1000)
        _ok(r, "fetch-all")
        assert {"fetch-all-1", "fetch-all-2"} <= {x["slug"] for x in r["data"]}

    async def test_fetch_with_filter(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "FilterMe", "slug": "filter-slug-m"})
        _su(admin_user)
        r = await crud_engine.fetch("items", {"slug": "filter-slug-m"})
        _ok(r, "fetch-filter")
        assert [x["slug"] for x in r["data"]] == ["filter-slug-m"]

    async def test_fetch_limit(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "L1", "slug": "limit-1"})
        await crud_engine.create("items", {"name": "L2", "slug": "limit-2"})
        r = await crud_engine.fetch("items", limit=1)
        _ok(r, "fetch-limit")
        assert len(r["data"]) == 1

    async def test_soft_deleted_not_in_fetch(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "SD", "slug": "sd-check-m"})
        _su(admin_user)
        await crud_engine.delete("items", {"slug": "sd-check-m"})
        _su(admin_user)
        r = await crud_engine.fetch("items", {"slug": "sd-check-m"})
        _ok(r, "fetch-after-soft-delete")
        assert r["data"] == []

    async def test_count(self, crud_engine, admin_user):
        _su(admin_user)
        before = (await crud_engine.count("items"))["data"]["count"]
        await crud_engine.create("items", {"name": "C", "slug": "count-me"})
        r = await crud_engine.count("items")
        _ok(r, "count")
        assert r["data"]["count"] == before + 1

    async def test_exists_true(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "Ex", "slug": "exists-yes-m"})
        _su(admin_user)
        r = await crud_engine.exists("items", {"slug": "exists-yes-m"})
        _ok(r, "exists-true")
        assert r["data"]["exists"] is True

    async def test_exists_false(self, crud_engine, admin_user):
        _su(admin_user)
        r = await crud_engine.exists("items", {"slug": "no-such-slug-xyz"})
        _ok(r, "exists-false")
        assert r["data"]["exists"] is False

    async def test_update_record(self, crud_engine, admin_user):
        _su(admin_user)
        c = await crud_engine.create("items", {"name": "UpdMe", "slug": "upd-target-m", "value": 5})
        _ok(c, "pre-update-create")

        _su(admin_user)
        r = await crud_engine.update("items", {"slug": "upd-target-m"}, {"value": 99})
        _ok(r, "update")

        _su(admin_user)
        fetched = await crud_engine.fetch("items", {"slug": "upd-target-m"})
        assert fetched["data"][0]["value"] == 99

    async def test_soft_delete_and_restore(self, crud_engine, admin_user):
        _su(admin_user)
        await crud_engine.create("items", {"name": "SDR", "slug": "sdr-slug-m"})

        _su(admin_user)
        r_del = await crud_engine.delete("items", {"slug": "sdr-slug-m"})
        _ok(r_del, "soft-delete")
        assert r_del["data"]["deleted_count"] == 1

        # Not visible after delete
        _su(admin_user)
        after_del = await crud_engine.fetch("items", {"slug": "sdr-slug-m"})
        assert after_del["data"] == []

        # Restore
        _su(admin_user)
        r_res = await crud_engine.restore("items", {"slug": "sdr-slug-m"})
        _ok(r_res, "restore")

        # Visible again
        _su(admin_user)
        after_res = await crud_engine.fetch("items", {"slug": "sdr-slug-m"})
        assert len(after_res["data"]) == 1

    async def test_destroy_blocked_when_soft_delete_enabled(self, crud_engine, admin_user):
        """Models with soft_delete=True should reject hard destroy."""
        _su(admin_user)
        await crud_engine.create("items", {"name": "HD", "slug": "hd-slug-m"})
        _su(admin_user)
        await _fails(crud_engine.destroy("items", {"slug": "hd-slug-m"}), 400)

    async def test_upsert_creates_then_updates(self, crud_engine, admin_user):
        _su(admin_user)
        r1 = await crud_engine.upsert("items", {"slug": "upsert-m"}, {"name": "U1", "value": 1})
        _ok(r1, "upsert-create")
        assert r1["data"]["id"] is not None

        _su(admin_user)
        r2 = await crud_engine.upsert("items", {"slug": "upsert-m"}, {"name": "U2", "value": 2})
        _ok(r2, "upsert-update")

        _su(admin_user)
        fetched = await crud_engine.fetch("items", {"slug": "upsert-m"})
        assert fetched["data"][0]["value"] == 2

    async def test_search_with_pagination(self, crud_engine, admin_user):
        _su(admin_user)
        for n in range(3):
            await crud_engine.create("items", {"name": f"Zqx search {n}", "slug": f"search-{n}"})
        r = await crud_engine.search("items", "zqx", limit=2, page=1)
        _ok(r, "search")
        assert len(r["data"]) == 2
        assert r["pagination"]["total"] == 3
        assert r["pagination"]["has_more"] is True

    async def test_bulk_delete(self, crud_engine, admin_user):
        _su(admin_user)
        c1 = await crud_engine.create("items", {"name": "B1", "slug": "bulk-m-1"})
        c2 = await crud_engine.create("items", {"name": "B2", "slug": "bulk-m-2"})
        ids = [c1["data"]["id"], c2["data"]["id"]]

        _su(admin_user)
        r = await crud_engine.delete("items", {"id__in": ids})
        _ok(r, "bulk-delete")
        assert r["data"]["deleted_count"] == 2

    async def test_booleans_are_true_and_false(self, crud_engine, admin_user):
        """MySQL returned 1 / 0 for a boolean field, PostgreSQL and SQLite true / false."""
        _su(admin_user)
        await crud_engine.create("items", {"name": "Off", "slug": "bool-off", "is_active": False})
        await crud_engine.create("items", {"name": "Default", "slug": "bool-default"})
        off = (await crud_engine.fetch("items", {"slug": "bool-off"}))["data"][0]
        default = (await crud_engine.fetch("items", {"slug": "bool-default"}))["data"][0]
        assert off["is_active"] is False and default["is_active"] is True
        assert isinstance(off["value"], type(None)) and isinstance(off["id"], int)  # other columns untouched

    async def test_max_limit_enforced(self, crud_engine, admin_user, monkeypatch):
        """A limit above the model's max_limit is capped."""
        _su(admin_user)
        for n in range(3):
            await crud_engine.create("items", {"name": f"M{n}", "slug": f"max-limit-{n}"})
        monkeypatch.setitem(crud_engine.models["items"], "max_limit", 2)
        r = await crud_engine.fetch("items", limit=999999)
        _ok(r, "max-limit")
        assert len(r["data"]) == 2
