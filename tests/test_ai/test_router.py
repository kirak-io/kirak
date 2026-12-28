# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Router-level tests for kirak/ai/router.py.

Follows tests/test_storage/test_storage_module.py's TestStorageRouterAuth
pattern: build a real FastAPI app via create_app (so the global
KirakException handler is registered), mount the AI router on it, and drive
it with a TestClient.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from kirak.ai.router import get_router
from kirak.kirak_instance import create_app
from kirak.core.exceptions import KirakException


def _sign_in(monkeypatch, caller):
    """Every AI route resolves its caller with resolve_caller: make it return this caller."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("kirak.ai.router.resolve_caller", AsyncMock(return_value=caller))


@pytest.fixture()
def ai_test_client(monkeypatch):
    """FastAPI TestClient with the AI router mounted and an admin caller."""
    ai = MagicMock()
    ai.agent_definitions.return_value = {}

    router = get_router(ai)
    _sign_in(monkeypatch, {"role": "admin", "user_id": 1})

    app = create_app(title="t")
    app.include_router(router, prefix="/ai")

    client = TestClient(app, raise_server_exceptions=False)
    return client, ai


class TestPromptEndpointRendersGlobalHandler:
    def test_prompt_failure_renders_canonical_envelope(self, ai_test_client):
        client, ai = ai_test_client
        ai.prompt = AsyncMock(
            side_effect=KirakException("boom", code="PROMPT_FAILED", status_code=422)
        )

        response = client.post("/ai/prompt", json={"prompt": "hi"})

        assert response.status_code == 422
        body = response.json()
        assert body["status"] == "error"
        assert body["error"] == "PROMPT_FAILED"
        assert body["message"] == "boom"

    def test_prompt_success_passes_through_result(self, ai_test_client):
        client, ai = ai_test_client
        ai.prompt = AsyncMock(return_value={"statusCode": 200, "status": "success", "message": "Success", "data": {"output": "hi"}})

        response = client.post("/ai/prompt", json={"prompt": "hi"})

        assert response.status_code == 200
        assert response.json()["data"] == {"output": "hi"}


class TestRunHistoryIsMonitoringOnly:
    def test_agent_runs_route_is_removed(self, ai_test_client):
        # Run history is /monitoring/ai/runs (operator token, no prompt text); the old
        # /ai/agent/runs returned every user's prompt and output excerpts to any user.
        client, _ai = ai_test_client
        assert client.get("/ai/agent/runs").status_code == 404


class TestResume:
    @pytest.fixture()
    def ai_test_client(self, monkeypatch):
        from kirak.ai.agent_definition import AgentDefinition

        defn = AgentDefinition(
            name="a", description="", model="test", instructions="", tools=[], output_schema=None,
            input_schema=None,
        )
        ai = MagicMock()
        ai.agent_definitions.return_value = {"a": defn}

        router = get_router(ai)
        _sign_in(monkeypatch, {"role": "admin", "user_id": 1})

        app = create_app(title="t")
        app.include_router(router, prefix="/ai")
        return TestClient(app, raise_server_exceptions=False), ai

    @pytest.fixture()
    def pending(self, monkeypatch):
        state = {"user_id": 1, "agent_name": "a", "original_params": {"agent": "a"},
                 "prompt": "hi", "message_history": "[]",
                 "pending_approvals": [{"tool_call_id": "c1", "tool_name": "t", "args": {}}]}
        delete_mock = AsyncMock()
        monkeypatch.setattr("kirak.ai.agent_loop._get_approval", AsyncMock(return_value=state))
        monkeypatch.setattr("kirak.ai.agent_loop._delete_approval", delete_mock)
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client",
                            AsyncMock(side_effect=RuntimeError("no redis")))
        return delete_mock

    def test_missing_approval_id_returns_canonical_error(self, ai_test_client):
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={})
        assert response.status_code == 400
        body = response.json()
        assert body["status"] == "error"
        assert body["error"] == "MISSING_APPROVAL_ID"
        assert "success" not in body

    def test_unknown_approval_id_returns_canonical_error(self, ai_test_client, monkeypatch):
        monkeypatch.setattr("kirak.ai.agent_loop._get_approval", AsyncMock(return_value=None))
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client",
                            AsyncMock(side_effect=RuntimeError("no redis")))
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "gone"})
        assert response.status_code == 404
        body = response.json()
        assert body["status"] == "error"
        assert body["error"] == "APPROVAL_NOT_FOUND"
        assert "success" not in body

    def test_declined_resume_returns_canonical_success(self, ai_test_client, pending):
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": False})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["data"]["status"] == "cancelled"
        assert "success" not in body
        pending.assert_awaited_once()  # an authorized decline still consumes the approval

    def test_approved_resume_answers_with_the_run_status(self, ai_test_client, pending):
        # The status was read from a "success" key the envelope does not have, so an approved
        # run that succeeded answered 500.
        client, ai = ai_test_client
        ai.run_agent = AsyncMock(return_value={"statusCode": 200, "status": "success", "message": "Success",
                                               "data": {"output": "done"}})

        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": True})

        assert response.status_code == 200
        assert response.json()["data"] == {"output": "done"}
        pending.assert_awaited_once()  # an authorized approve consumes the approval


    def test_approved_resume_runs_with_the_callers_fresh_token(self, ai_test_client, pending):
        # A paused run no longer stores a bearer token: the run takes the token of this request.
        client, ai = ai_test_client
        ai.run_agent = AsyncMock(return_value={"statusCode": 200, "status": "success", "message": "Success",
                                               "data": {"output": "done"}})

        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": True},
                               headers={"Authorization": "Bearer fresh-token"})

        assert response.status_code == 200
        assert ai.run_agent.await_args.args[0]["_bearer_token"] == "fresh-token"


class TestResumeBinding:
    """Caller and agent binding checks on the resume endpoint."""

    @pytest.fixture()
    def ai_test_client(self, monkeypatch):
        from kirak.ai.agent_definition import AgentDefinition

        defn = AgentDefinition(
            name="a", description="", model="test", instructions="", tools=[], output_schema=None,
            input_schema=None,
        )
        ai = MagicMock()
        ai.agent_definitions.return_value = {"a": defn}

        router = get_router(ai)
        _sign_in(monkeypatch, {"role": "admin", "user_id": 1})

        app = create_app(title="t")
        app.include_router(router, prefix="/ai")
        return TestClient(app, raise_server_exceptions=False), ai

    def _patch_state(self, monkeypatch, state):
        delete_mock = AsyncMock()
        monkeypatch.setattr("kirak.ai.agent_loop._get_approval", AsyncMock(return_value=state))
        monkeypatch.setattr("kirak.ai.agent_loop._delete_approval", delete_mock)
        monkeypatch.setattr("kirak.core.utils.redis_client.get_redis_client",
                            AsyncMock(side_effect=RuntimeError("no redis")))
        return delete_mock

    def test_wrong_caller_returns_403(self, ai_test_client, monkeypatch):
        # Approval was created by user 999; caller is user 1.
        state = {"user_id": 999, "agent_name": "a", "original_params": {"agent": "a"},
                 "prompt": "hi", "message_history": "[]", "pending_approvals": []}
        delete_mock = self._patch_state(monkeypatch, state)
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": True})
        assert response.status_code == 403
        assert response.json()["error"] == "FORBIDDEN"
        delete_mock.assert_not_awaited()  # A rejected resume must not consume the approval

    def test_no_stored_user_id_returns_403(self, ai_test_client, monkeypatch):
        # Approval stored with no user_id (e.g. created by a guest); must be rejected.
        state = {"user_id": None, "agent_name": "a", "original_params": {"agent": "a"},
                 "prompt": "hi", "message_history": "[]", "pending_approvals": []}
        delete_mock = self._patch_state(monkeypatch, state)
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": True})
        assert response.status_code == 403
        assert response.json()["error"] == "FORBIDDEN"
        delete_mock.assert_not_awaited()

    def test_wrong_agent_returns_403(self, ai_test_client, monkeypatch):
        # Approval was created by agent "other"; endpoint is /agents/a/resume.
        state = {"user_id": 1, "agent_name": "other", "original_params": {"agent": "other"},
                 "prompt": "hi", "message_history": "[]", "pending_approvals": []}
        delete_mock = self._patch_state(monkeypatch, state)
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": True})
        assert response.status_code == 403
        assert response.json()["error"] == "FORBIDDEN"
        delete_mock.assert_not_awaited()

    def test_decline_also_enforces_binding(self, ai_test_client, monkeypatch):
        # A decline should also require the correct caller -- not just approvals.
        state = {"user_id": 999, "agent_name": "a", "original_params": {"agent": "a"},
                 "prompt": "hi", "message_history": "[]", "pending_approvals": []}
        delete_mock = self._patch_state(monkeypatch, state)
        client, _ = ai_test_client
        response = client.post("/ai/agents/a/resume", json={"approval_id": "x", "approved": False})
        assert response.status_code == 403
        assert response.json()["error"] == "FORBIDDEN"
        delete_mock.assert_not_awaited()


class TestInputSchema:
    @pytest.fixture()
    def client(self, monkeypatch):
        from kirak.ai.agent_definition import AgentDefinition

        # input_schema describes only app-specific fields; run-protocol keys
        # (prompt, message, conversation_id, etc.) are stripped before validation
        # and must not appear here.
        defn = AgentDefinition(
            name="lookup", description="", model="test", instructions="x", tools=[], output_schema=None,
            input_schema={
                "type": "object",
                "properties": {"customer_id": {"type": "string"}},
                "required": ["customer_id"],
                "additionalProperties": False,
            },
        )
        ai = MagicMock()
        ai.agent_definitions.return_value = {"lookup": defn}
        ai.run_agent = AsyncMock(return_value={"statusCode": 200, "status": "success", "message": "Success",
                                               "data": {"output": "ok"}})
        router = get_router(ai)
        app = create_app(title="t")
        app.include_router(router, prefix="/ai")
        _sign_in(monkeypatch, {"role": "user", "user_id": 1})
        return TestClient(app, raise_server_exceptions=False), ai

    def test_body_that_breaks_the_schema_is_a_400_before_the_run(self, client):
        # input_schema was loaded and listed but never checked.
        test_client, ai = client
        # missing required customer_id; also has an extra field not in properties
        response = test_client.post("/ai/agents/lookup/run", json={"message": "hi", "extra": 1})

        assert response.status_code == 400
        assert response.json()["error"] == "VALIDATION_ERROR"
        ai.run_agent.assert_not_called()

    def test_valid_body_runs_and_kirak_run_keys_are_not_checked(self, client):
        test_client, ai = client
        # prompt, message, and conversation_id are run-protocol keys; they are
        # stripped before schema validation and must not count as extra properties.
        response = test_client.post("/ai/agents/lookup/run",
                                    json={"message": "hi", "customer_id": "c1", "conversation_id": "k"})

        assert response.status_code == 200
        ai.run_agent.assert_called_once()


class TestRunParams:
    @pytest.fixture()
    def client(self, monkeypatch):
        from kirak.ai.agent_definition import AgentDefinition

        defn = AgentDefinition(name="lookup", description="", model="test", instructions="x", tools=[], input_schema={},
                               output_schema=None)
        ai = MagicMock()
        ai.agent_definitions.return_value = {"lookup": defn}
        ai._kirak_instance = None
        ai.run_agent = AsyncMock(return_value={"statusCode": 200, "status": "success", "message": "Success",
                                               "data": {"output": "ok"}})
        app = create_app(title="t")
        app.include_router(get_router(ai), prefix="/ai")
        _sign_in(monkeypatch, {"role": "user", "user_id": 1})
        return TestClient(app, raise_server_exceptions=False), ai

    def test_the_body_cannot_pick_the_agent_or_set_private_keys(self, client):
        """The body's "agent" ran another agent behind this route's access check, and its "_" keys
        reached the run (_conversation_id skipped the conversation lookup)."""
        test_client, ai = client
        response = test_client.post("/ai/agents/lookup/run", json={
            "message": "hi", "agent": "admin_only", "_conversation_id": "someone-elses",
            "_conversation_new": True, "_bearer_token": "x", "_client_ip": "1.2.3.4"})
        assert response.status_code == 200
        params = ai.run_agent.await_args.args[0]
        assert params["agent"] == "lookup" and params["message"] == "hi"
        assert "_conversation_id" not in params and "_conversation_new" not in params
        assert params["_bearer_token"] == "" and params["_client_ip"] == "testclient"


class TestAgentRoutesComeFromTheFiles:
    def test_a_tool_registered_on_one_agent_keeps_the_other_agents_routes(self, monkeypatch):
        """kirak.agent("first").tool(fn) in on_kirak_ready builds "first" before the
        routers mount; the router then mounted the built agents only, so "second" answered 404."""
        from kirak.ai.ai import AI
        from kirak.ai.agent_definition import AgentDefinition
        import kirak.ai.agent_loader as loader

        defs = [AgentDefinition(name=name, description="", model="test", instructions="", tools=[],
                                input_schema={}, output_schema=None) for name in ("first", "second")]
        monkeypatch.setattr(loader, "load_agents", lambda: defs)

        def lookup(record_id: int) -> dict:
            """Look a record up."""
            return {"id": record_id}

        ai = AI()
        ai.agent("first").tool(lookup)
        paths = {route.path for route in get_router(ai).routes}

        for name in ("first", "second"):
            assert {f"/agents/{name}/run", f"/agents/{name}/resume", f"/agents/{name}"} <= paths


class TestListAgents:
    def test_lists_each_agent_as_declared(self, monkeypatch):
        """GET /ai/agents: the conftest checks the answer against the route's declared answer."""
        from kirak.ai.agent_definition import AgentDefinition

        definitions = {
            "support": AgentDefinition(name="support", description="Answers questions about orders.",
                                       model="openai:gpt-5-mini", instructions="", tools=[], output_schema=None,
                                       input_schema={"type": "object", "properties": {"message": {"type": "string"}}}),
            "plain": AgentDefinition(name="plain", description="", model="test", instructions="", tools=[],
                                     output_schema=None, input_schema={}, conversation=False),
        }
        ai = MagicMock()
        ai.agent_definitions.return_value = definitions
        router = get_router(ai)
        app = create_app(title="t")
        app.include_router(router, prefix="/ai")

        response = TestClient(app, raise_server_exceptions=False).get("/ai/agents")

        assert response.status_code == 200
        assert [a["name"] for a in response.json()["data"]] == ["support", "plain"]
