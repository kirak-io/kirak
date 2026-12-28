# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Paused agent runs in the database (ai_approvals) against live MySQL, Postgres and SQLite, with
no Redis: a real run pauses on two tools that need approval, the owner reads and resumes it with a
decision per call, and a run is claimed once.

Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running. The agent uses pydantic-ai's
"test" model, which calls every tool, so no LLM is needed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import os
import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import set_user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

ALICE = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "role": "user", "token": None}
BOB = {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "role": "user", "token": None}

MODELS = json.loads((Path(__file__).parents[2] / "kirak" / "ai" / "ai_models.json").read_text())
_DDL = {
    engine: ["DROP TABLE IF EXISTS ai_approvals",
             *(statement for statement in generate_create_table("ai_approvals", MODELS["ai_approvals"], engine).split(";\n")
               if statement.strip())]
    for engine in ENGINES
}


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)
            return await cur.fetchall() if statement.lstrip().upper().startswith("SELECT") else None


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    """(ai, db, ran): an AI module on a live database, no Redis, with an agent whose two tools
    need approval; ran lists the tools that actually ran."""
    from kirak.ai.agent_definition import AgentDefinition
    from kirak.ai.ai import AI
    from kirak.ai.kirak_agent import KirakAgent
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)

    async def no_redis():
        return None

    monkeypatch.setattr("kirak.ai.ai._redis_or_none", no_redis)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory))
    await db.connect()
    for statement in _DDL[request.param]:
        await _sql(db, statement)

    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    ai = AI(kirak_instance=engine)
    defn = AgentDefinition(name="helper", description="", model="test", instructions="",
                           tools=[], input_schema={}, output_schema=None)
    agent = KirakAgent(defn, engine)
    ran = []

    async def issue_refund() -> str:
        ran.append("issue_refund")
        return "refunded"

    async def send_email() -> str:
        ran.append("send_email")
        return "sent"

    agent.tool(issue_refund, requires_confirmation=True)
    agent.tool(send_email, requires_confirmation=True)
    ai._kirak_agents["helper"] = agent
    yield ai, db, ran
    await _sql(db, _DDL[request.param][0])
    await db.disconnect()


async def _as(caller, call):
    set_user_context(caller)
    try:
        return await call
    finally:
        set_user_context(None)


async def _paused(ai):
    data = (await _as(ALICE, ai.run_agent({"agent": "helper", "prompt": "refund order 1"})))["data"]
    assert data["status"] == "approval_required"
    return data["approval_id"]


async def _rows(db):
    return await _sql(db, "SELECT approval_id, user_id FROM ai_approvals")


@pytest.mark.asyncio
async def test_a_paused_run_is_in_the_database_and_resumes_per_call(setup):
    ai, db, ran = setup
    approval_id = await _paused(ai)
    assert [(r["approval_id"], r["user_id"]) for r in await _rows(db)] == [(approval_id, ALICE["user_id"])]

    calls = await _as(ALICE, ai.pending_approval(approval_id, "helper"))
    assert sorted(c["tool_name"] for c in calls) == ["issue_refund", "send_email"]
    with pytest.raises(KirakException) as exc:
        await _as(BOB, ai.pending_approval(approval_id))
    assert exc.value.code == "FORBIDDEN"
    assert ran == []

    decisions = {c["tool_call_id"]: c["tool_name"] == "issue_refund" for c in calls}
    result = await _as(ALICE, ai.resume_agent(approval_id, "helper", decisions=decisions))
    assert result["status"] == "success" and "output" in result["data"]
    assert ran == ["issue_refund"]
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_run_is_claimed_once(setup):
    ai, db, ran = setup
    approval_id = await _paused(ai)
    outcomes = await asyncio.gather(
        _as(ALICE, ai.resume_agent(approval_id, approved=False)),
        _as(ALICE, ai.resume_agent(approval_id, approved=False)),
        return_exceptions=True,
    )
    errors = [o for o in outcomes if isinstance(o, KirakException)]
    assert len(errors) == 1 and errors[0].code == "APPROVAL_NOT_FOUND"
    assert ran == [] and await _rows(db) == []


@pytest.mark.asyncio
async def test_declining_every_call_cancels(setup):
    ai, db, ran = setup
    approval_id = await _paused(ai)
    result = await _as(ALICE, ai.resume_agent(approval_id, decisions={}))
    assert result["data"] == {"status": "cancelled"}
    assert ran == [] and await _rows(db) == []


@pytest.mark.asyncio
async def test_an_expired_run_is_gone(setup):
    ai, db, _ = setup
    approval_id = await _paused(ai)
    await _sql(db, "UPDATE ai_approvals SET expires_at = '2000-01-01 00:00:00'")
    with pytest.raises(KirakException) as exc:
        await _as(ALICE, ai.pending_approval(approval_id))
    assert exc.value.code == "APPROVAL_NOT_FOUND"
    await _paused(ai)  # storing the next run clears the expired one
    assert [r["approval_id"] for r in await _rows(db)] != [approval_id]
    assert len(await _rows(db)) == 1
