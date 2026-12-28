"""Tests for kirak/auth/utils/token_blacklist.py: the store of used one-time ids, on the CRUD
engine over a SQLite file. (Access tokens are not revoked: see test_logout.py.)"""
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from kirak.auth.utils.token_blacklist import TokenBlacklist
from kirak.core.context import as_system
from tests.db_engines import sqlite_engine

MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
BLACKLIST_MODELS = {"auth_token_blacklist": MODELS["auth_token_blacklist"]}


def test_model_schema_matches_the_columns_used():
    """The auth_token_blacklist model must declare the columns TokenBlacklist writes (jti
    unique, expires_at): without the unique jti a one-time id could be used twice."""
    schema = MODELS["auth_token_blacklist"]["schema"]
    assert "jti" in schema
    assert schema["jti"].get("unique") is True
    assert "expires_at" in schema


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", BLACKLIST_MODELS)
    yield engine
    await engine.db.disconnect()


def _in_an_hour():
    return datetime.now(timezone.utc) + timedelta(hours=1)


async def test_stores_naive_utc(kirak, tmp_path):
    await TokenBlacklist(kirak).add_if_absent("id-1", datetime(2030, 1, 1, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))))
    with sqlite3.connect(tmp_path / "kirak.db") as raw:
        assert raw.execute("SELECT jti, expires_at FROM auth_token_blacklist").fetchall() == [("id-1", "2030-01-01 00:00:00")]


async def test_an_id_is_added_once(kirak):
    store = TokenBlacklist(kirak)
    assert await store.add_if_absent("id-1", _in_an_hour()) is True
    assert await store.add_if_absent("id-1", _in_an_hour()) is False
    assert await store.add_if_absent("id-2", _in_an_hour()) is True


async def test_a_db_error_propagates(kirak):
    """use_once turns it into 503 AUTH_UNAVAILABLE: an id must never read as unused."""
    kirak.db.acquire = MagicMock(side_effect=RuntimeError("DB is down"))
    with pytest.raises(Exception):
        await TokenBlacklist(kirak).add_if_absent("id-1", _in_an_hour())


async def test_hooks_run(kirak):
    """Writes go through the model operations, so the model's hooks see them."""
    seen = []

    async def after_create(result):
        seen.append(result["data"]["id"])
        return result

    kirak.on("auth_token_blacklist").hook("after_create")(after_create)
    await TokenBlacklist(kirak).add_if_absent("id-1", _in_an_hour())
    assert len(seen) == 1


async def test_rows_are_written_as_the_system_user(kirak):
    """auth_token_blacklist is system-only; the store works without a caller's context."""
    await TokenBlacklist(kirak).add_if_absent("id-1", _in_an_hour())
    with as_system():
        assert (await kirak.fetch("auth_token_blacklist", {"jti": "id-1"}))["data"]
