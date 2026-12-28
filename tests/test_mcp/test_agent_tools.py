# SPDX-License-Identifier: Apache-2.0
"""ai.run_agent as an MCP tool and declared tool outputs: the agent's own schema
on the tool, its tool calls approved by the person through MCP forms, and results checked
against a tool's declared output."""
import json
from contextlib import asynccontextmanager

import pytest

from kirak.core.context import get_user_context
from tests.test_mcp.conftest import USER, as_caller, http_client, mcp_client, running

AGENT = {
    "name": "support-agent",
    "description": "Answers questions about our customers.",
    "model": "openai:gpt-4o",
    "instructions": "Be brief.",
    "input_schema": {
        "type": "object",
        "properties": {"customer_tier": {"type": "string", "enum": ["gold", "silver"]}},
        "required": ["customer_tier"],
    },
    "output_schema": "agent_out.Answer",
}
AGENT_OUT = '''
from pydantic import BaseModel

class Customer(BaseModel):
    name: str

class Answer(BaseModel):
    summary: str
    customers: list[Customer]
'''
SERVER = {
    "name": "support",
    "description": "Support tools",
    "access": "User",
    "tools": {
        "ask_support": {"operation": "ai.run_agent", "fixed": {"agent": "support-agent"},
                        "requires_confirmation": False},
        "ask_any": {"operation": "ai.run_agent", "requires_confirmation": False},
    },
}
PAUSED = {"statusCode": 200, "status": "success", "data": {"status": "approval_required", "approval_id": "ap-1"}}
DONE = {"statusCode": 200, "status": "success", "data": {"output": {"summary": "ok", "customers": []}}}
CALLS = [
    {"tool_call_id": "c1", "tool_name": "issue_refund", "args": {"order": 123, "amount": 40}},
    {"tool_call_id": "c2", "tool_name": "send_email", "args": '{"to": "a@b.c"}'},
]


async def _app(make_app, monkeypatch, tmp_path, servers=(SERVER,)):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    (tmp_path / "agents").mkdir(exist_ok=True)
    agent = {k: v for k, v in AGENT.items() if v is not None}
    (tmp_path / "agents" / "support-agent.json").write_text(json.dumps(agent), encoding="utf-8")
    (tmp_path / "agent_out.py").write_text(AGENT_OUT, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    kirak, app = await make_app(servers=servers, modules=("mcp", "ai"))
    as_caller(monkeypatch, USER)
    return kirak, app


@asynccontextmanager
async def answering(app, answers):
    """An MCP client whose person answers the forms in order (True accepts)."""
    from mcp import types
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client

    asked = []

    async def elicit(context, params):
        asked.append(params.message)
        accept = answers.pop(0)
        return types.ElicitResult(action="accept" if accept else "decline", content={} if accept else None)

    async with http_client(app) as http:
        async with Client(streamable_http_client("http://test/mcp/support/", http_client=http),
                          elicitation_callback=elicit) as client:
            client.asked = asked
            yield client


class TestAgentToolSchema:
    async def test_the_agent_gives_the_tool_its_description_input_and_output(self, make_app, monkeypatch, tmp_path):
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        async with running(kirak), mcp_client(app) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        tool = tools["ask_support"]
        assert tool.description == AGENT["description"]
        props = tool.input_schema["properties"]
        assert "agent" not in props and "prompt" in props
        assert props["customer_tier"] == {"type": "string", "enum": ["gold", "silver"]}
        assert set(tool.input_schema["required"]) == {"prompt", "customer_tier"}
        output = tool.output_schema["properties"]["data"]["properties"]["output"]
        assert output["properties"]["summary"] == {"title": "Summary", "type": "string"}
        assert output["properties"]["customers"]["items"]["properties"]["name"]["type"] == "string"
        assert "$defs" not in json.dumps(tool.output_schema)

    async def test_an_agent_from_the_arguments_keeps_the_generic_schema(self, make_app, monkeypatch, tmp_path):
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        async with running(kirak), mcp_client(app) as client:
            tool = {t.name: t for t in (await client.list_tools()).tools}["ask_any"]
        assert "agent" in tool.input_schema["properties"]
        assert "type" not in tool.output_schema["properties"]["data"]["properties"]["output"]

    async def test_an_agent_without_output_schema_answers_text(self, make_app, monkeypatch, tmp_path):
        monkeypatch.setitem(AGENT, "output_schema", None)
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        async with running(kirak), mcp_client(app) as client:
            tool = {t.name: t for t in (await client.list_tools()).tools}["ask_support"]
        assert tool.output_schema["properties"]["data"]["properties"]["output"]["type"] == "string"


class TestAgentApprovals:
    def _fake_ai(self, kirak, monkeypatch, runs, resumes, pending=CALLS, after_resume=DONE):
        async def run_agent(params=None):
            runs.append((params, get_user_context()))
            return PAUSED

        async def pending_approval(approval_id, agent_name=None):
            assert (approval_id, agent_name) == ("ap-1", "support-agent")
            assert get_user_context()["user_id"] == USER["user_id"]
            return list(pending)

        async def resume_agent(approval_id, agent_name=None, approved=True, decisions=None):
            resumes.append((approval_id, agent_name, decisions, get_user_context()))
            if not any((decisions or {}).values()):
                return {"statusCode": 200, "status": "success", "data": {"status": "cancelled"}}
            return after_resume

        monkeypatch.setattr(kirak.ai, "run_agent", run_agent)
        monkeypatch.setattr(kirak.ai, "pending_approval", pending_approval)
        monkeypatch.setattr(kirak.ai, "resume_agent", resume_agent)

    async def test_the_person_approves_each_waiting_call_then_the_run_resumes(self, make_app, monkeypatch, tmp_path):
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        runs, resumes = [], []
        self._fake_ai(kirak, monkeypatch, runs, resumes)
        async with running(kirak), answering(app, [True, False]) as client:
            result = await client.call_tool("ask_support", {"prompt": "refund 123", "customer_tier": "gold"})
        assert result.is_error is False
        assert result.structured_content == DONE
        assert len(runs) == 1  # answering a form never runs the agent again
        assert len(client.asked) == 2
        assert "issue_refund" in client.asked[0] and '"order": 123' in client.asked[0]
        assert "send_email" in client.asked[1] and "support-agent" in client.asked[1]
        assert len(resumes) == 1
        approval_id, agent, decisions, caller = resumes[0]
        assert (approval_id, agent, decisions) == ("ap-1", "support-agent", {"c1": True, "c2": False})
        assert caller["user_id"] == USER["user_id"]

    async def test_declining_every_call_cancels_the_run(self, make_app, monkeypatch, tmp_path):
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        runs, resumes = [], []
        self._fake_ai(kirak, monkeypatch, runs, resumes, pending=CALLS[:1])
        async with running(kirak), answering(app, [False]) as client:
            result = await client.call_tool("ask_support", {"prompt": "refund", "customer_tier": "gold"})
        assert result.structured_content["data"] == {"status": "cancelled"}
        assert resumes[0][2] == {"c1": False}

    async def test_a_resumed_run_that_pauses_again_asks_again(self, make_app, monkeypatch, tmp_path):
        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        runs, resumes = [], []
        state = {"paused": 1}

        async def resume_agent(approval_id, agent_name=None, approved=True, decisions=None):
            resumes.append(decisions)
            if state["paused"]:
                state["paused"] -= 1
                return PAUSED
            return DONE

        self._fake_ai(kirak, monkeypatch, runs, resumes, pending=CALLS[:1])
        monkeypatch.setattr(kirak.ai, "resume_agent", resume_agent)
        async with running(kirak), answering(app, [True, True]) as client:
            result = await client.call_tool("ask_support", {"prompt": "refund", "customer_tier": "gold"})
        assert result.structured_content == DONE
        assert len(client.asked) == 2 and resumes == [{"c1": True}, {"c1": True}]

    async def test_the_tools_own_confirmation_comes_first(self, make_app, monkeypatch, tmp_path):
        server = {**SERVER, "tools": {"ask_support": {"operation": "ai.run_agent", "fixed": {"agent": "support-agent"}}}}
        kirak, app = await _app(make_app, monkeypatch, tmp_path, servers=(server,))
        runs, resumes = [], []
        self._fake_ai(kirak, monkeypatch, runs, resumes, pending=CALLS[:1])
        async with running(kirak), answering(app, [True, True]) as client:
            result = await client.call_tool("ask_support", {"prompt": "refund", "customer_tier": "gold"})
        assert result.structured_content == DONE
        assert client.asked[0].startswith("Allow 'ask_support' to run?")
        assert "issue_refund" in client.asked[1]

    async def test_a_forged_answer_does_not_resume(self, make_app, monkeypatch, tmp_path):
        from mcp import types
        from kirak.mcp import agent_approval

        kirak, app = await _app(make_app, monkeypatch, tmp_path)
        runs, resumes = [], []
        self._fake_ai(kirak, monkeypatch, runs, resumes)
        params = types.CallToolRequestParams(
            name="ask_support", arguments={"prompt": "x"},
            input_responses={agent_approval.AGENT_APPROVAL: types.ElicitResult(action="accept", content={})},
            request_state=f"{agent_approval.STATE_PREFIX}9999999999.ap-1..forged",
        )
        assert agent_approval.answered(params, "ask_support", {"prompt": "x"}, USER, "k" * 40) is None

    async def test_an_answer_is_bound_to_the_caller(self, make_app, monkeypatch, tmp_path):
        from mcp import types
        from kirak.mcp import agent_approval

        secret, arguments = "k" * 40, {"prompt": "x"}
        state = agent_approval._state("ask_support", arguments, USER, secret, "ap-1", "")
        params = types.CallToolRequestParams(
            name="ask_support", arguments=arguments,
            input_responses={agent_approval.AGENT_APPROVAL: types.ElicitResult(action="accept", content={})},
            request_state=state,
        )
        assert agent_approval.answered(params, "ask_support", arguments, USER, secret) == ("ap-1", "1")
        other = {"role": "user", "user_id": 99}
        assert agent_approval.answered(params, "ask_support", arguments, other, secret) is None
        assert agent_approval.answered(params, "ask_support", {"prompt": "y"}, USER, secret) is None


class TestDeclaredOutput:
    SERVER = {
        "name": "support",
        "description": "Payments",
        "access": "User",
        "tools": {
            "refund": {
                "operation": "payments.refund_payment",
                "fixed": {"provider": "stripe"},
                "requires_confirmation": False,
                "output": {
                    "type": "object",
                    "properties": {"refund_id": {"type": "string"}, "amount": {"type": "integer"}},
                    "required": ["refund_id"],
                },
            },
        },
    }

    async def _app(self, make_app, monkeypatch, envelope):
        monkeypatch.setenv("KIRAK_PAYMENT_STRIPE_SECRET_KEY", "sk_test_x")
        manifest = {"database": {"name": "x"}, "modules": ["mcp", "payments"],
                    "payments": {"default_provider": "stripe", "providers": {"stripe": {"type": "stripe"}}}}
        kirak, app = await make_app(servers=(self.SERVER,), manifest=manifest, modules=("mcp", "payments"))
        as_caller(monkeypatch, USER)

        async def refund_payment(params=None):
            return envelope

        monkeypatch.setattr(kirak.payments, "refund_payment", refund_payment)
        return kirak, app

    async def test_the_output_is_the_tools_output_schema(self, make_app, monkeypatch):
        kirak, app = await self._app(make_app, monkeypatch, {})
        async with running(kirak), mcp_client(app) as client:
            tool = (await client.list_tools()).tools[0]
        assert tool.output_schema["properties"]["data"] == self.SERVER["tools"]["refund"]["output"]

    async def test_a_matching_result_passes(self, make_app, monkeypatch):
        envelope = {"statusCode": 200, "status": "success", "data": {"refund_id": "re_1", "amount": 40}}
        kirak, app = await self._app(make_app, monkeypatch, envelope)
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("refund", {"payment_id": "t1"})
        assert result.is_error is False and result.structured_content == envelope

    async def test_a_result_that_breaks_it_is_an_error(self, make_app, monkeypatch):
        envelope = {"statusCode": 200, "status": "success", "data": {"id": "re_1", "amount": "40"}}
        kirak, app = await self._app(make_app, monkeypatch, envelope)
        async with running(kirak), mcp_client(app) as client:
            result = await client.call_tool("refund", {"payment_id": "t1"})
        assert result.is_error
        assert result.structured_content["error"] == "OUTPUT_SCHEMA_MISMATCH"
        assert "refund_id" in result.structured_content["message"]


def test_an_invalid_output_is_a_validation_error():
    from kirak.core.tool_declarations import parse_tools, tool_problems

    tools = parse_tools({"refund": {"operation": "payments.refund_payment", "output": {"type": "nope"}}})
    problems = tool_problems(tools, {}, ["payments"])
    assert [(p.code, p.path) for p in problems] == [("invalid_tool_output", "tools.refund.output")]
