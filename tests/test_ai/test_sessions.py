# SPDX-License-Identifier: Apache-2.0
"""ConversationStore and open_conversation: Redis and database paths, ownership."""

from datetime import datetime, timedelta, timezone

import pytest

from kirak.ai.sessions import CONVERSATION_TTL_SECONDS, ConversationStore, open_conversation
from kirak.core.context import SYSTEM_USER, get_user_context
from kirak.core.exceptions import KirakException

ALICE = {"user_id": 1, "role": "user"}
BOB = {"user_id": 2, "role": "user"}
GUEST = {"role": "guest", "token": None}


class FakeRedis:
    def __init__(self):
        self._store = {}

    async def get(self, key):
        return self._store.get(key)

    async def set(self, key, value, ex=None):
        self._store[key] = value


class FakeKirak:
    """Records the identity each call ran as, and stores rows by conversation_id."""

    def __init__(self, rows=None):
        self.db = True
        self.rows = rows or {}
        self.calls = []

    async def fetch(self, table, where=None, **options):
        params = {**(where or {}), **options}
        self.calls.append(("fetch", get_user_context()))
        row = self.rows.get(params.get("conversation_id"))
        return {"data": [row] if row else []}

    async def create(self, table, data, **options):
        params = {"data": data, **options}
        caller = get_user_context()
        self.calls.append(("create", caller))
        owner = caller.get("user_id") if caller.get("role") != "guest" else None
        self.rows[params["data"]["conversation_id"]] = {**params["data"], "user_id": owner}

    async def update(self, table, where=None, data=None, **options):
        params = {"where": where or {}, "data": data, **options}
        self.calls.append(("update", get_user_context()))
        self.rows[params["where"]["conversation_id"]].update(params["data"])


def _ai(kirak):
    from kirak.ai.ai import AI
    ai = AI()
    ai._kirak_instance = kirak
    return ai


def _messages(text="hello"):
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    return [ModelRequest(parts=[UserPromptPart(content=text)])]


def _stores(caller):
    """A Redis store and a database store for the same caller, sharing nothing."""
    return [ConversationStore(caller, redis=FakeRedis()), ConversationStore(caller, ai_module=_ai(FakeKirak()))]


class TestRoundTrip:
    @pytest.mark.parametrize("caller", [ALICE, GUEST])
    async def test_save_then_load(self, caller):
        for store in _stores(caller):
            await store.save("c1", _messages(), CONVERSATION_TTL_SECONDS)
            assert len(await store.load("c1")) == 1

    async def test_missing_is_none(self):
        for store in _stores(ALICE):
            assert await store.load("nope") is None

    async def test_redis_key_and_owner(self):
        import json
        redis = FakeRedis()
        await ConversationStore(ALICE, redis=redis).save("xyz", _messages(), CONVERSATION_TTL_SECONDS)
        assert json.loads(redis._store["kirak:ai:conv:xyz"])["owner"] == 1

    async def test_expired_row_is_none(self):
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        raw = ModelMessagesTypeAdapter.dump_json(_messages()).decode()
        kirak = FakeKirak({"old": {"conversation_id": "old", "user_id": 1, "messages": raw, "expires_at": past}})
        assert await ConversationStore(ALICE, ai_module=_ai(kirak)).load("old") is None

    async def test_no_backend(self):
        store = ConversationStore(ALICE)
        await store.save("any", _messages(), CONVERSATION_TTL_SECONDS)
        assert await store.load("any") is None


class TestOwnership:
    @pytest.mark.parametrize("backend", ["redis", "db"])
    @pytest.mark.parametrize("owner,reader,visible", [
        (ALICE, ALICE, True), (ALICE, BOB, False), (ALICE, GUEST, False),
        (GUEST, GUEST, True), (GUEST, ALICE, True),
    ])
    async def test_who_may_continue(self, backend, owner, reader, visible):
        shared = FakeRedis() if backend == "redis" else _ai(FakeKirak())
        kwargs = {"redis": shared} if backend == "redis" else {"ai_module": shared}
        await ConversationStore(owner, **kwargs).save("c1", _messages(), CONVERSATION_TTL_SECONDS)
        assert (await ConversationStore(reader, **kwargs).load("c1") is not None) is visible

    async def test_a_guest_conversation_stays_a_guest_conversation(self):
        import json
        redis = FakeRedis()
        await ConversationStore(GUEST, redis=redis).save("c1", _messages(), CONVERSATION_TTL_SECONDS)
        alice = ConversationStore(ALICE, redis=redis)
        await alice.load("c1")
        await alice.save("c1", _messages("again"), CONVERSATION_TTL_SECONDS)
        assert json.loads(redis._store["kirak:ai:conv:c1"])["owner"] is None

    @pytest.mark.parametrize("starter,writer", [(ALICE, ALICE), (GUEST, None)])
    async def test_who_the_database_calls_run_as(self, starter, writer):
        """Writes run as the owner, or as system for a guest's conversation; the load by
        exact id runs as system. None of them leaves an identity behind."""
        writer = writer or SYSTEM_USER
        kirak = FakeKirak()
        store = ConversationStore(starter, ai_module=_ai(kirak))
        await store.save("c1", _messages(), CONVERSATION_TTL_SECONDS)
        await store.load("c1")
        await store.save("c1", _messages("again"), CONVERSATION_TTL_SECONDS)
        assert kirak.calls == [("create", writer), ("fetch", SYSTEM_USER), ("update", writer)]
        assert get_user_context() is None

    async def test_a_user_continues_a_guest_conversation_as_system(self):
        kirak = FakeKirak()
        await ConversationStore(GUEST, ai_module=_ai(kirak)).save("c1", _messages(), CONVERSATION_TTL_SECONDS)
        alice = ConversationStore(ALICE, ai_module=_ai(kirak))
        await alice.load("c1")
        await alice.save("c1", _messages("again"), CONVERSATION_TTL_SECONDS)
        assert kirak.calls[-1] == ("update", SYSTEM_USER)
        assert kirak.rows["c1"]["user_id"] is None

class TestOpenConversation:
    async def test_new_conversation_gets_a_generated_id(self):
        cid, store, history = await open_conversation(_ai(FakeKirak()), True, {"new_conversation": True}, ALICE, FakeRedis())
        assert len(cid) == 36 and store is not None and history is None

    async def test_an_unknown_id_is_not_found(self):
        with pytest.raises(KirakException) as exc:
            await open_conversation(_ai(FakeKirak()), True, {"conversation_id": "made-up"}, ALICE, FakeRedis())
        assert (exc.value.code, exc.value.status_code) == ("CONVERSATION_NOT_FOUND", 404)

    async def test_another_users_conversation_is_not_found(self):
        redis = FakeRedis()
        await ConversationStore(ALICE, redis=redis).save("c1", _messages(), CONVERSATION_TTL_SECONDS)
        with pytest.raises(KirakException) as exc:
            await open_conversation(_ai(FakeKirak()), True, {"conversation_id": "c1"}, BOB, redis)
        assert exc.value.code == "CONVERSATION_NOT_FOUND"

    async def test_agent_without_conversations_ignores_them(self):
        assert await open_conversation(_ai(FakeKirak()), False, {"new_conversation": True}, ALICE, FakeRedis()) == (None, None, None)

    async def test_a_resumed_new_conversation_is_not_loaded(self):
        params = {"_conversation_id": "c9", "_conversation_new": True}
        cid, store, history = await open_conversation(_ai(FakeKirak()), True, params, ALICE, FakeRedis())
        assert (cid, history) == ("c9", None)
