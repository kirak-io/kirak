# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A provider's signed delivery is checked, recorded once, matched to its
connection, and handled in the background. Forged deliveries are refused and audited."""
import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.webhooks import WebhookRejected
from kirak.integrations import store
from kirak.integrations.operations import webhook as webhook_ops
from kirak.integrations.tokens import utc_now
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    GITHUB, RETURN_TO, env, github_answers, make_module, provider, user_context, connect_github,
)

HOOK_SECRET = "hook-secret-for-tests"
URL = "https://kirak.example/integrations/github/webhooks"


@pytest.fixture
def hooks(env, monkeypatch):
    monkeypatch.setenv("KIRAK_INTEGRATION_GITHUB_WEBHOOK_SECRET", HOOK_SECRET)
    return HOOK_SECRET


def _sign(body: str, secret: str = HOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


def _body(action="opened", sender=42):
    return json.dumps({"action": action, "sender": {"id": sender}, "issue": {"number": 1}})


async def _deliver(module, body, delivery_id="d-1", event="issues", signature=None):
    return await module.handle_webhook({
        "integration": "github",
        "body": body,
        "headers": {"X-Hub-Signature-256": signature if signature is not None else _sign(body),
                    "X-GitHub-Event": event, "X-GitHub-Delivery": delivery_id},
        "method": "POST",
        "url": URL,
    })


class TestDelivery:
    async def test_a_signed_delivery_is_recorded_and_its_handler_runs_once(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        seen = []

        @module.on_webhook("github", "issues.opened")
        async def opened(event, connection):
            seen.append(event)

        result = await _deliver(module, _body())
        assert result["data"]["duplicate"] is False and result["data"]["event"] == "issues.opened"
        assert result["data"]["status"] == "processed"  # The handler ran before the answer
        await module.drain_webhooks()
        assert seen == [{"event": "issues.opened", "payload": json.loads(_body())}]
        row = module._kirak.rows("integration_webhook_events")[0]
        assert row["status"] == "processed" and row["attempts"] == 1 and row["last_error"] is None

    async def test_a_repeat_of_a_delivery_is_a_duplicate_and_runs_nothing_again(self, env, provider, hooks,
                                                                                 user_context):
        module = make_module(env, {"github": GITHUB})
        calls = []

        @module.on_webhook("github", "*")
        async def every(event, connection):
            calls.append(1)

        await _deliver(module, _body())
        again = await _deliver(module, _body())
        await module.drain_webhooks()
        assert again["data"]["duplicate"] is True
        assert len(calls) == 1 and len(module._kirak.rows("integration_webhook_events")) == 1

    async def test_a_forged_signature_is_refused_and_audited(self, env, provider, hooks, user_context, monkeypatch):
        module = make_module(env, {"github": GITHUB})
        audited = []
        monkeypatch.setattr(webhook_ops, "emit_audit_event", lambda event, **kwargs: audited.append((event, kwargs)))
        with pytest.raises(WebhookRejected) as refused:
            await _deliver(module, _body(), signature=_sign(_body(), secret="not-the-secret"))
        assert refused.value.code == "WEBHOOK_SIGNATURE_INVALID" and refused.value.status_code == 401
        assert audited and audited[0][0] == "integrations.webhook_rejected"
        assert module._kirak.rows("integration_webhook_events") == []

    async def test_the_secret_must_be_set(self, env, provider, user_context, monkeypatch):
        monkeypatch.delenv("KIRAK_INTEGRATION_GITHUB_WEBHOOK_SECRET", raising=False)
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(ConfigurationError):
            await _deliver(module, _body())

    async def test_a_handler_that_raises_marks_the_event_failed_and_answers_500(self, env, provider, hooks,
                                                                                    user_context):
        """A failure inside the budget answers 500, so the provider sends the event again."""
        module = make_module(env, {"github": GITHUB})

        @module.on_webhook("github", "issues.opened")
        async def broken(event, connection):
            raise ValueError("the body had something we did not expect")

        with pytest.raises(KirakException) as failed:
            await _deliver(module, _body())
        assert failed.value.code == "INTEGRATION_WEBHOOK_HANDLER_FAILED" and failed.value.status_code == 500
        row = module._kirak.rows("integration_webhook_events")[0]
        assert row["status"] == "failed" and row["last_error"] == "ValueError" and row["attempts"] == 1
        assert row["lease_until"] > utc_now()  # the sweep waits before retrying it

    async def test_an_event_with_no_handler_is_recorded_as_skipped(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        result = await _deliver(module, _body(action="closed"))
        assert result["data"]["status"] == "skipped"
        assert module._kirak.rows("integration_webhook_events")[0]["status"] == "skipped"

    async def test_the_event_is_matched_to_its_connection_by_account(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        await connect_github(module, provider)
        connection_id = module._kirak.rows("integration_connections")[0]["id"]
        await _deliver(module, _body(sender=42))
        await _deliver(module, _body(sender=99), delivery_id="d-2")
        rows = module._kirak.rows("integration_webhook_events")
        assert rows[0]["connection_id"] == connection_id and rows[1]["connection_id"] is None

    async def test_a_profile_without_webhooks_refuses_them(self, env, provider, user_context):
        module = make_module(env, {"hub": {"type": "oauth2", "profile": "hubspot", "client_id": "h"}})
        with pytest.raises(KirakException) as refused:
            await module.handle_webhook({"integration": "hub", "body": "{}", "headers": {}, "method": "POST",
                                         "url": "https://kirak.example/x"})
        assert refused.value.code == "INTEGRATION_WEBHOOKS_NOT_SUPPORTED"


class TestRetention:
    async def test_events_older_than_the_retention_are_deleted(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        await _deliver(module, _body())
        row = module._kirak.rows("integration_webhook_events")[0]
        row["received_at"] = row["received_at"] - timedelta(days=30)
        assert await module.prune_webhook_events(7) == 1
        assert module._kirak.rows("integration_webhook_events") == []


class TestRoute:
    async def test_the_route_answers_a_signed_delivery(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        app = FastAPI()
        app.include_router(module.router(), prefix="/integrations")
        client = TestClient(app, base_url="https://kirak.example")
        body = _body()
        response = client.post("/integrations/github/webhooks", content=body, headers={
            "Content-Type": "application/json", "X-Hub-Signature-256": _sign(body),
            "X-GitHub-Event": "issues", "X-GitHub-Delivery": "route-1"})
        assert response.status_code == 200 and response.json()["data"]["event"] == "issues.opened"

    async def test_a_forged_route_delivery_is_401(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        app = FastAPI()

        @app.exception_handler(KirakException)
        async def problem(request, exc):
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": exc.code}, status_code=exc.status_code)

        app.include_router(module.router(), prefix="/integrations")
        client = TestClient(app, base_url="https://kirak.example")
        response = client.post("/integrations/github/webhooks", content=_body(), headers={
            "X-Hub-Signature-256": "sha256=00", "X-GitHub-Event": "issues", "X-GitHub-Delivery": "route-2"})
        assert response.status_code == 401


class TestHandlerBudget:
    """Handlers run before the answer up to a budget; a lost or failed run is taken up again."""

    async def test_a_slow_handler_finishes_after_the_answer(self, env, provider, hooks, user_context, monkeypatch):
        import asyncio

        monkeypatch.setattr(webhook_ops, "HANDLER_BUDGET_SECONDS", 0.05)
        module = make_module(env, {"github": GITHUB})
        done = []

        @module.on_webhook("github", "issues.opened")
        async def slow(event, connection):
            await asyncio.sleep(0.3)
            done.append(1)

        result = await _deliver(module, _body())
        assert result["data"]["status"] == "processing" and done == []
        assert module._kirak.rows("integration_webhook_events")[0]["status"] == "processing"
        await module.drain_webhooks()
        row = module._kirak.rows("integration_webhook_events")[0]
        assert done == [1] and row["status"] == "processed" and row["attempts"] == 1

    async def test_the_provider_resending_a_failed_event_runs_it_again(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        runs = []

        @module.on_webhook("github", "issues.opened")
        async def flaky(event, connection):
            runs.append(1)
            if len(runs) == 1:
                raise ConnectionError("downstream was down")

        with pytest.raises(KirakException):
            await _deliver(module, _body())
        again = await _deliver(module, _body())
        assert again["data"]["redelivery"] is True and again["data"]["status"] == "processed"
        row = module._kirak.rows("integration_webhook_events")[0]
        assert len(runs) == 2 and row["status"] == "processed" and row["attempts"] == 2

    async def test_a_resend_while_a_run_holds_the_event_runs_nothing(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        runs = []

        @module.on_webhook("github", "issues.opened")
        async def handler(event, connection):
            runs.append(1)

        await _deliver(module, _body())
        row = module._kirak.rows("integration_webhook_events")[0]
        row.update(status="processing", lease_until=utc_now() + timedelta(minutes=5))
        again = await _deliver(module, _body())
        assert again["data"]["duplicate"] is True and len(runs) == 1

    async def test_the_sweep_runs_a_lost_event_again(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        seen = []

        @module.on_webhook("github", "issues.opened")
        async def handler(event, connection):
            seen.append(event["event"])

        await _deliver(module, _body())
        row = module._kirak.rows("integration_webhook_events")[0]
        # As if the worker stopped mid-run: still processing, its lease run out.
        row.update(status="processing", attempts=0, lease_until=utc_now() - timedelta(seconds=1))
        assert await module.retry_webhook_events() == 1
        assert seen == ["issues.opened", "issues.opened"] and row["status"] == "processed"
        assert await module.retry_webhook_events() == 0

    async def test_the_sweep_retries_a_failed_event_when_it_is_due(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        runs = []

        @module.on_webhook("github", "issues.opened")
        async def flaky(event, connection):
            runs.append(1)
            if len(runs) == 1:
                raise ConnectionError("downstream was down")

        with pytest.raises(KirakException):
            await _deliver(module, _body())
        assert await module.retry_webhook_events() == 0  # not due yet
        row = module._kirak.rows("integration_webhook_events")[0]
        row["lease_until"] = utc_now() - timedelta(seconds=1)
        assert await module.retry_webhook_events() == 1
        assert row["status"] == "processed" and row["attempts"] == 2

    async def test_the_sweep_stops_after_the_last_attempt(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})

        @module.on_webhook("github", "issues.opened")
        async def broken(event, connection):
            raise ValueError("always")

        with pytest.raises(KirakException):
            await _deliver(module, _body())
        row = module._kirak.rows("integration_webhook_events")[0]
        for _ in range(webhook_ops.MAX_ATTEMPTS + 2):
            row["lease_until"] = utc_now() - timedelta(seconds=1)
            await module.retry_webhook_events()
        assert row["status"] == "failed" and row["attempts"] == webhook_ops.MAX_ATTEMPTS

    async def test_the_sweep_skips_an_event_whose_handler_is_gone(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        await _deliver(module, _body(action="closed"))
        row = module._kirak.rows("integration_webhook_events")[0]
        row.update(status="failed", lease_until=utc_now() - timedelta(seconds=1))
        assert await module.retry_webhook_events() == 0 and row["status"] == "skipped"

    async def test_only_one_worker_claims_an_event(self, env, provider, hooks, user_context):
        module = make_module(env, {"github": GITHUB})
        await _deliver(module, _body(action="closed"))
        row = module._kirak.rows("integration_webhook_events")[0]
        row.update(status="failed", lease_until=utc_now() - timedelta(seconds=1))
        where = {"id": row["id"], "status": "failed", "lease_until__lt": utc_now()}
        assert await webhook_ops._claim(module, where) is True
        assert await webhook_ops._claim(module, where) is False

    def test_the_retry_wait_grows_and_is_capped(self):
        waits = [(webhook_ops._retry_at(n) - utc_now()).total_seconds() for n in (1, 2, 3, 10)]
        assert 55 < waits[0] < 65 and 115 < waits[1] < 125 and 235 < waits[2] < 245
        assert waits[3] <= webhook_ops.RETRY_MAX_SECONDS + 1
