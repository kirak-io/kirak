# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Conversation ownership against live MySQL, Postgres and SQLite, through ai.run_agent and the CRUD engine.

A conversation belongs to the user who started it (another user gets 404); a guest
conversation can be continued by whoever holds its Kirak-generated id.
A custom tool's Kirak calls run as the caller, never as system.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running. The agent uses pydantic-ai's
"test" model, which calls every tool, so no LLM is needed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import pytest_asyncio

from pydantic_ai import RunContext

from kirak.ai.deps import KirakDeps
from kirak.cli.ddl import generate_create_table
from kirak.core.context import get_user_context, set_user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config, placeholders

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

ALICE = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user", "token": None}
BOB = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "role": "user", "token": None}
GUEST = {"role": "guest", "token": None}

AI_MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "ai" / "ai_models.json").read_text())
MODELS = {
    **AI_MODELS,
    # Like Kirak's users table: system reads everything, a user only their own row.
    "lt138_secrets": {
        "table": "lt138_secrets", "id_type": "integer",
        "schema": {"owner_id": {"type": "uuid"}, "secret": {"type": "string"}},
        "access": {"fetch": [{"role": "system"}, {"role": "user", "condition": "owner_id = {user_id}"}]},
    },
}
_DDL = {
    engine: ["DROP TABLE IF EXISTS ai_conversations", "DROP TABLE IF EXISTS lt138_secrets",
             *(statement for name in ("ai_conversations", "lt138_secrets")
               for statement in generate_create_table(name, MODELS[name], engine).split(";\n") if statement.strip())]
    for engine in ENGINES
}

async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None

@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(ai, db, tool_log): an AI module on a live database with one agent whose tool reads
    lt138_secrets through ctx.deps.kirak and logs what it saw."""

    from kirak.ai.agent_definition import AgentDefinition
    from kirak.ai.ai import AI

    from kirak.ai.kirak_agent import KirakAgent
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)  # the database path
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    for statement in _DDL[request.param]:
        await _sql(db, statement)
    ph = placeholders(request.param, 2)
    for owner, secret in ((ALICE["user_id"], "alice-secret"), (BOB["user_id"], "bob-secret")):
        await _sql(db, f"INSERT INTO lt138_secrets (owner_id, secret) VALUES ({ph})", (owner, secret))

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    ai = AI(kirak_instance=engine)
    defn = AgentDefinition(name="helper", description="", model="test", instructions="",
                           tools=[], input_schema={}, output_schema=None)
    agent = KirakAgent(defn, engine)
    tool_log = []

    async def read_secrets(ctx: RunContext[KirakDeps]) -> str:
        try:
            rows = (await ctx.deps.kirak.fetch("lt138_secrets")).get("data") or []
            tool_log.append(sorted(r["secret"] for r in rows))
        except KirakException as exc:
            tool_log.append(exc.status_code)
        return "done"

    agent.tool(read_secrets)
    ai._kirak_agents["helper"] = agent
    yield ai, db, tool_log
    for statement in _DDL[request.param][:2]:
        await _sql(db, statement)
    await db.disconnect()

async def _run(ai, caller, **params):
    set_user_context(caller)
    try:
        return (await ai.run_agent({"agent": "helper", "prompt": "hi", **params}))["data"]
    finally:
        set_user_context(None)

async def _owner_of(db, conversation_id):
    rows = await _sql(db, f"SELECT user_id FROM ai_conversations WHERE conversation_id = '{conversation_id}'")
    return rows[0]["user_id"] if rows else "missing"

@pytest.mark.asyncio
async def test_a_users_conversation_is_theirs_alone(setup):
    ai, db, _ = setup
    cid = (await _run(ai, ALICE, new_conversation=True))["conversation_id"]
    assert await _owner_of(db, cid) == ALICE["user_id"]
    assert (await _run(ai, ALICE, conversation_id=cid))["conversation_id"] == cid
    for other in (BOB, GUEST):
        with pytest.raises(KirakException) as exc:
            await _run(ai, other, conversation_id=cid)
        assert (exc.value.code, exc.value.status_code) == ("CONVERSATION_NOT_FOUND", 404)

@pytest.mark.asyncio
async def test_a_guest_conversation_continues_with_its_id(setup):
    ai, db, _ = setup
    cid = (await _run(ai, GUEST, new_conversation=True))["conversation_id"]
    assert await _owner_of(db, cid) is None
    assert (await _run(ai, GUEST, conversation_id=cid))["conversation_id"] == cid
    assert (await _run(ai, ALICE, conversation_id=cid))["conversation_id"] == cid
    assert await _owner_of(db, cid) is None  # continuing does not claim it

async def _messages(db, conversation_id):
    rows = await _sql(db, f"SELECT messages FROM ai_conversations WHERE conversation_id = '{conversation_id}'")
    return rows[0]["messages"]

async def _call_as(caller, call):
    """What app code gets, run as this caller; None when Kirak refuses it."""
    set_user_context(caller)
    try:
        return await call()
    except KirakException:
        return None
    finally:
        set_user_context(None)

@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [GUEST, BOB])
async def test_app_code_cannot_list_or_overwrite_guest_conversations(setup, caller):
    """The row rules let every caller read and update every guest conversation."""
    ai, db, _ = setup
    kirak = ai._kirak_instance
    cid = (await _run(ai, GUEST, new_conversation=True))["conversation_id"]
    before = await _messages(db, cid)

    listed = await _call_as(caller, lambda: kirak.fetch("ai_conversations", {}))
    assert not (listed or {}).get("data")
    await _call_as(caller, lambda: kirak.update("ai_conversations", {"conversation_id": cid}, {"messages": "[]"}))
    assert await _messages(db, cid) == before

@pytest.mark.asyncio
async def test_app_code_still_reads_the_users_own_conversations(setup):
    ai, _, _ = setup
    cid = (await _run(ai, ALICE, new_conversation=True))["conversation_id"]
    await _run(ai, BOB, new_conversation=True)
    await _run(ai, GUEST, new_conversation=True)
    listed = await _call_as(ALICE, lambda: ai._kirak_instance.fetch("ai_conversations", {}))
    assert [row["conversation_id"] for row in listed["data"]] == [cid]
@pytest.mark.asyncio
async def test_an_id_the_caller_made_up_is_not_found(setup):
    ai, db, _ = setup
    with pytest.raises(KirakException) as exc:
        await _run(ai, ALICE, conversation_id="chat-1")
    assert exc.value.code == "CONVERSATION_NOT_FOUND"
    assert await _owner_of(db, "chat-1") == "missing"

@pytest.mark.asyncio
@pytest.mark.parametrize("conversation", [False, True])
async def test_a_custom_tool_runs_as_the_caller(setup, conversation):
    """Before the fix, a run with a conversation gave the tool system (both secrets)."""
    ai, _, tool_log = setup
    params = {"new_conversation": True} if conversation else {}
    await _run(ai, ALICE, **params)
    await _run(ai, GUEST, **params)
    assert tool_log == [["alice-secret"], 403]
    assert get_user_context() is None
