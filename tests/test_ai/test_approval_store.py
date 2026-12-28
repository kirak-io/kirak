# SPDX-License-Identifier: Apache-2.0
"""Paused agent runs: stored in the database when Redis is not configured (ai_approvals), read
without claiming them (pending_approval), and resumed with a decision per tool call."""
from datetime import datetime, timedelta, timezone

import pytest

from kirak.ai.agent_loop import APPROVALS_MODEL, _delete_approval, _get_approval, _store_approval
from kirak.core.context import get_user_context, set_user_context
from kirak.core.exceptions import KirakException

ALICE = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user"}
BOB = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "role": "user"}


class FakeKirak:
    """The CRUD facade calls the store makes, on a list; records who made each call."""

    def __init__(self):
        self.db = object()
        self.rows = []
        self.callers = []

    def _seen(self):
        self.callers.append((get_user_context() or {}).get("role"))

    async def create(self, model, data, **options):
        params = {"data": data, **options}
        assert model == APPROVALS_MODEL
        self._seen()
        self.rows.append(dict(params["data"]))
        return {"status": "success", "data": params["data"]}

    async def fetch(self, model, where=None, **options):
        params = {**(where or {}), **options}
        self._seen()
        rows = [r for r in self.rows if r["approval_id"] == params["approval_id"]]
        return {"status": "success", "data": rows[: params.get("limit", len(rows))]}

    async def destroy(self, model, where, **options):
        params = dict(where)
        self._seen()
        if "approval_id" in params:
            gone = [r for r in self.rows if r["approval_id"] == params["approval_id"]]
        elif "expires_at__lt" in params:
            gone = [r for r in self.rows if r["expires_at"] < params["expires_at__lt"]]
        else:
            gone = [r for r in self.rows if r.get("user_id") == params.get("user_id")]
        self.rows = [r for r in self.rows if r not in gone]
        return {"status": "success", "data": {"deleted_count": len(gone)}}


STATE = {
    "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
    "agent_name": "helper",
    "original_params": {"agent": "helper"},
    "prompt": "refund",
    "message_history": "[]",
    "pending_approvals": [
        {"tool_call_id": "c1", "tool_name": "issue_refund", "args": {"order": 1}},
        {"tool_call_id": "c2", "tool_name": "send_email", "args": {}},
    ],
}


class TestDatabaseStore:
    async def test_store_read_and_claim_once(self):
        kirak = FakeKirak()
        await _store_approval(None, "ap-1", STATE, kirak)
        row = kirak.rows[0]
        assert (row["approval_id"], row["user_id"], row["agent_name"]) == ("ap-1", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "helper")
        assert await _get_approval(None, "ap-1", kirak) == STATE
        assert await _delete_approval(None, "ap-1", kirak) is True
        assert await _delete_approval(None, "ap-1", kirak) is False  # one claim wins
        assert await _get_approval(None, "ap-1", kirak) is None

    async def test_every_call_runs_as_system(self):
        kirak = FakeKirak()
        set_user_context(ALICE)
        try:
            await _store_approval(None, "ap-1", STATE, kirak)
            await _get_approval(None, "ap-1", kirak)
            await _delete_approval(None, "ap-1", kirak)
        finally:
            set_user_context(None)
        assert set(kirak.callers) == {"system"}

    async def test_an_expired_run_is_not_read_and_is_cleared_by_the_next_one(self):
        kirak = FakeKirak()
        await _store_approval(None, "old", STATE, kirak)
        kirak.rows[0]["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        assert await _get_approval(None, "old", kirak) is None
        await _store_approval(None, "new", STATE, kirak)
        assert [r["approval_id"] for r in kirak.rows] == ["new"]

    async def test_redis_comes_first(self):
        class Redis:
            def __init__(self):
                self.data = {}

            async def set(self, key, value, ex=None):
                self.data[key] = value

            async def get(self, key):
                return self.data.get(key)

        kirak, redis = FakeKirak(), Redis()
        await _store_approval(redis, "ap-1", STATE, kirak)
        assert kirak.rows == [] and "kirak:ai:approval:ap-1" in redis.data

    async def test_the_redis_key_has_the_app_prefix(self):
        """Under the app's own prefix, so a per-tenant ACL (~<prefix>:*) allows it."""
        from kirak.core.utils import redis_keys

        class Redis:
            def __init__(self):
                self.data = {}

            async def set(self, key, value, ex=None):
                self.data[key] = value

            async def get(self, key):
                return self.data.get(key)

            async def delete(self, key):
                return 1 if self.data.pop(key, None) is not None else 0

        redis_keys.set_key_prefix("tenant-a")
        try:
            redis = Redis()
            await _store_approval(redis, "ap-1", STATE, None)
            assert list(redis.data) == ["tenant-a:ai:approval:ap-1"]
            assert await _get_approval(redis, "ap-1", None) == STATE
            assert await _delete_approval(redis, "ap-1", None) is True
        finally:
            redis_keys.set_key_prefix(redis_keys.DEFAULT_KEY_PREFIX)

    async def test_a_refused_redis_falls_back_to_the_database_and_says_so(self, caplog):
        """An ACL refusing the key (or Redis down): stored, read and claimed in the database,
        once, with a warning instead of silence."""
        from redis.exceptions import NoPermissionError

        class RefusingRedis:
            async def set(self, *args, **kwargs):
                raise NoPermissionError("No permissions to access a key")

            get = delete = set

        kirak, redis = FakeKirak(), RefusingRedis()
        with caplog.at_level("WARNING", logger="ai"):
            await _store_approval(redis, "ap-1", STATE, kirak)
            assert [r["approval_id"] for r in kirak.rows] == ["ap-1"]
            assert await _get_approval(redis, "ap-1", kirak) == STATE
            assert await _delete_approval(redis, "ap-1", kirak) is True
            assert await _delete_approval(redis, "ap-1", kirak) is False  # claimed once
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "not stored in Redis" in messages and "storing it in the database" in messages
        assert "not claimed in Redis" in messages

    async def test_without_a_database_it_stays_in_memory(self):
        await _store_approval(None, "mem-1", STATE, None)
        assert await _get_approval(None, "mem-1", None) == STATE
        assert await _delete_approval(None, "mem-1", None) is True


def _ai(kirak, monkeypatch, dispatched):
    from kirak.ai.ai import AI

    ai = AI(kirak_instance=kirak)

    async def no_redis():
        return None

    async def dispatch(model, operation, params):
        dispatched.append(params)
        return {"status": "success", "data": {"output": "done"}}

    monkeypatch.setattr("kirak.ai.ai._redis_or_none", no_redis)
    monkeypatch.setattr(ai, "dispatch", dispatch)
    return ai


async def _as(caller, call):
    set_user_context(caller)
    try:
        return await call
    finally:
        set_user_context(None)


class TestResumeDecisions:
    async def test_each_call_gets_its_own_decision(self, monkeypatch):
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        result = await _as(ALICE, ai.resume_agent("ap-1", "helper", decisions={"c1": True, "c2": False}))
        assert result["data"] == {"output": "done"}
        assert dispatched[0]["_deferred_tool_results"].approvals == {"c1": True, "c2": False}
        assert kirak.rows == []

    async def test_declining_every_call_cancels(self, monkeypatch):
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        result = await _as(ALICE, ai.resume_agent("ap-1", decisions={"c1": False}))
        assert result["data"] == {"status": "cancelled"} and dispatched == []
        assert kirak.rows == []  # used up

    async def test_approved_false_cancels(self, monkeypatch):
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        result = await _as(ALICE, ai.resume_agent("ap-1", approved=False))
        assert result["data"] == {"status": "cancelled"} and dispatched == []

    async def test_pending_approval_lists_the_calls_for_the_owner_only(self, monkeypatch):
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        calls = await _as(ALICE, ai.pending_approval("ap-1", "helper"))
        assert [c["tool_call_id"] for c in calls] == ["c1", "c2"]
        assert calls[0] == {"tool_call_id": "c1", "tool_name": "issue_refund", "args": {"order": 1}}
        for caller, agent in ((BOB, "helper"), (ALICE, "other")):
            with pytest.raises(KirakException) as exc:
                await _as(caller, ai.pending_approval("ap-1", agent))
            assert exc.value.code == "FORBIDDEN"
        assert len(kirak.rows) == 1  # reading claims nothing

    async def test_purge_account_deletes_the_users_paused_runs(self, monkeypatch):
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        await _store_approval(None, "ap-2", {**STATE, "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}, kirak)
        await ai.purge_account("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001")
        assert [r["approval_id"] for r in kirak.rows] == ["ap-2"]


class TestSignedState:
    """A paused run that was changed in its store (the tool calls the person approves) is
    treated as not found, so it cannot be resumed with other arguments."""

    class Redis:
        def __init__(self):
            self.data = {}

        async def set(self, key, value, ex=None):
            self.data[key] = value

        async def get(self, key):
            return self.data.get(key)

        async def delete(self, key):
            return 1 if self.data.pop(key, None) is not None else 0

    async def test_changed_tool_arguments_in_redis(self):
        import json
        redis = self.Redis()
        await _store_approval(redis, "ap-1", STATE, None)
        (key, raw), = redis.data.items()
        stored = json.loads(raw)
        stored["pending_approvals"][0]["args"] = {"order": 1, "amount": 99999}
        redis.data[key] = json.dumps(stored)
        assert await _get_approval(redis, "ap-1", None) is None

    async def test_changed_state_in_the_database(self):
        import json
        kirak = FakeKirak()
        await _store_approval(None, "ap-1", STATE, kirak)
        state = json.loads(kirak.rows[0]["state"])
        state["user_id"] = 2   # hand the run to another user
        kirak.rows[0]["state"] = json.dumps(state)
        assert await _get_approval(None, "ap-1", kirak) is None

    async def test_a_state_moved_to_another_approval_id(self):
        redis = self.Redis()
        await _store_approval(redis, "ap-1", STATE, None)
        (key, raw), = redis.data.items()
        redis.data[key.replace("ap-1", "ap-2")] = raw
        assert await _get_approval(redis, "ap-2", None) is None
        assert await _get_approval(redis, "ap-1", None) == STATE

    async def test_resuming_a_changed_run_is_refused(self, monkeypatch):
        import json
        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        await _store_approval(None, "ap-1", STATE, kirak)
        state = json.loads(kirak.rows[0]["state"])
        state["pending_approvals"][0]["args"] = {"order": 2}
        kirak.rows[0]["state"] = json.dumps(state)
        with pytest.raises(KirakException) as exc:
            await _as(ALICE, ai.resume_agent("ap-1", decisions={"c1": True, "c2": True}))
        assert exc.value.code == "APPROVAL_NOT_FOUND" and dispatched == []


class TestPausedRunKeepsNoBearerToken:
    """A paused run is stored without the caller's bearer token; a resume brings a fresh one."""

    async def test_the_stored_run_has_no_bearer_token(self, monkeypatch):
        from types import SimpleNamespace
        from pydantic_ai.messages import ModelRequest, UserPromptPart
        from kirak.ai.ai import pause_run

        kirak, dispatched = FakeKirak(), []
        ai = _ai(kirak, monkeypatch, dispatched)
        params = {"agent": "helper", "prompt": "refund", "_bearer_token": "caller-token-1"}
        messages = [ModelRequest(parts=[UserPromptPart(content="refund")])]
        approvals = [SimpleNamespace(tool_call_id="c1", tool_name="issue_refund", args={})]
        await pause_run(ai, params, "helper", "refund", ALICE, None, False, messages, approvals, None)

        assert len(kirak.rows) == 1
        assert "caller-token-1" not in kirak.rows[0]["state"]
        assert "_bearer_token" not in kirak.rows[0]["state"]
