"""Single-use social sign-in codes and ID token nonces on live MySQL, Postgres and SQLite.

They are recorded in auth_token_blacklist (use_once), created here from
kirak/auth/auth_models.json by the same DDL generator as `kirak db`.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml; skipped otherwise.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from kirak.auth.social import redirect
from kirak.auth.utils.token_blacklist import use_once
from kirak.cli.ddl import generate_create_table
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

_MODEL = json.loads(
    (Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())["auth_token_blacklist"]
KEY = Fernet.generate_key().decode()
APP_URL = "com.example.app://auth"
VERIFIER = "v" * 43


@pytest.fixture(params=ENGINES)
async def kirak(request, tmp_path_factory, monkeypatch):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=6))
    await db.connect()

    async def run(sql):
        async with db.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql)

    await run("DROP TABLE IF EXISTS auth_token_blacklist")
    for statement in generate_create_table("auth_token_blacklist", _MODEL, request.param).split(";\n"):
        await run(statement)
    try:
        yield CrudEngine(models={"auth_token_blacklist": _MODEL}, db_pool=db, auth=None)
    finally:
        await run("DROP TABLE IF EXISTS auth_token_blacklist")
        await db.disconnect()


def _soon():
    return datetime.now(timezone.utc) + timedelta(seconds=60)


async def test_use_once_succeeds_once(kirak):
    assert await use_once(kirak, "nonce:n1", _soon()) is True
    assert await use_once(kirak, "nonce:n1", _soon()) is False


async def test_concurrent_uses_succeed_once(kirak):
    results = await asyncio.gather(*(use_once(kirak, "nonce:race", _soon()) for _ in range(5)))
    assert sorted(results) == [False, False, False, False, True]


async def test_code_redeems_once_even_when_raced(kirak):
    code = redirect.issue_code(KEY, 7, APP_URL, redirect._challenge_of(VERIFIER), "login", "ios")
    outcomes = await asyncio.gather(
        *(redirect.redeem_code(kirak, KEY, code, VERIFIER, APP_URL) for _ in range(5)),
        return_exceptions=True)
    wins = [o for o in outcomes if isinstance(o, dict)]
    assert len(wins) == 1 and wins[0]["user_id"] == 7
    assert all(isinstance(o, KirakException) and o.code == "INVALID_GRANT"
               for o in outcomes if not isinstance(o, dict))
