"""A write that sets a user's role or deactivates them revokes the user's access
tokens (Redis only). Reactivation does not. Runs on a real SQLite database."""
from __future__ import annotations

import pytest
import pytest_asyncio

from kirak.auth.operations.get_current_user import _authenticate_token
from kirak.auth.utils import token_revocation
from kirak.auth.utils.jwt import generate_access_token
from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.database.factory import create_database_driver
from kirak.core.engine import CrudEngine
from kirak.core.exceptions import AuthenticationError, KirakException
from tests.db_engines import connect_config
from tests.test_core.test_user_state_audit import ADMIN, USERS, _sql, _user, _as
from tests.test_auth.test_token_revocation import FakeRedis, DownRedis, _use_redis


@pytest_asyncio.fixture
async def engine(tmp_path_factory, mock_auth):
    db = create_database_driver("sqlite", connect_config("sqlite", tmp_path_factory))
    await db.connect()
    await _sql(db, "DROP TABLE IF EXISTS users")
    for statement in generate_create_table("users", USERS, "sqlite").split(";\n"):
        await _sql(db, statement)
    yield CrudEngine(models={"users": USERS}, db_pool=db, auth=mock_auth)
    await _sql(db, "DROP TABLE IF EXISTS users")
    await db.disconnect()


@pytest.fixture(autouse=True)
def _reset_context():
    yield
    set_user_context(None)


@pytest.fixture()
def redis(monkeypatch):
    client = FakeRedis()
    _use_redis(monkeypatch, client)
    return client


def _token(user_id: int) -> str:
    return generate_access_token({"id": user_id, "email": f"u{user_id}@x.io", "role": "user"})


async def _accepted(mock_auth, token) -> bool:
    try:
        await _authenticate_token(mock_auth, "auth", token)
    except AuthenticationError:
        return False
    return True


class TestUserStateWrites:
    async def test_a_role_change_revokes_the_users_access_tokens(self, engine, mock_auth, redis):
        alice = await _user(engine, "alice@x.io")
        bob = await _user(engine, "bob@x.io")
        alice_token, bob_token = _token(alice), _token(bob)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"role": "admin"})

        assert not await _accepted(mock_auth, alice_token)
        assert await _accepted(mock_auth, bob_token)

    async def test_a_deactivation_revokes_the_users_access_tokens(self, engine, mock_auth, redis):
        alice = await _user(engine, "alice@x.io")
        alice_token = _token(alice)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"is_active": False})

        assert not await _accepted(mock_auth, alice_token)

    async def test_a_deactivation_purges_the_users_api_key_cache(self, engine, mock_auth, monkeypatch):
        alice = await _user(engine, "alice@x.io")
        purged = []

        async def record(auth, user_id):
            purged.append(user_id)

        monkeypatch.setattr(token_revocation, "forget_cached_api_keys", record, raising=False)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"is_active": False})

        assert purged == [alice]

    async def test_a_reactivation_does_not_revoke(self, engine, mock_auth, redis):
        alice = await _user(engine, "alice@x.io", is_active=False)
        alice_token = _token(alice)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"is_active": True})

        assert await _accepted(mock_auth, alice_token)
        assert redis.values == {}

    async def test_a_write_that_sets_neither_field_does_not_revoke(self, engine, mock_auth, redis):
        alice = await _user(engine, "alice@x.io")
        alice_token = _token(alice)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"email": "alice2@x.io"})

        assert await _accepted(mock_auth, alice_token)

    async def test_a_write_with_redis_unreachable_is_refused_with_503(self, engine, mock_auth, monkeypatch):
        await _user(engine, "alice@x.io")
        _use_redis(monkeypatch, DownRedis())
        _as(ADMIN)

        with pytest.raises(KirakException) as ei:
            await engine.update("users", {"email": "alice@x.io"}, {"is_active": False})

        assert ei.value.code == "AUTH_UNAVAILABLE"
        assert ei.value.status_code == 503

    async def test_without_redis_nothing_is_recorded(self, engine, mock_auth, monkeypatch):
        alice = await _user(engine, "alice@x.io")
        _use_redis(monkeypatch, None)
        _as(ADMIN)

        await engine.update("users", {"email": "alice@x.io"}, {"role": "admin"})

        assert await _accepted(mock_auth, _token(alice))
