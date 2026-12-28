# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/scheduler/api_call.py -- the built-in api_call task.

The property that matters most here: dispatch always goes through
httpx.ASGITransport bound to this app's own FastAPI instance, so no value
stored in `path` (even a full "http://..." URL) can ever reach a real
network host -- it is always routed into the same in-process app.
"""
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from kirak.scheduler.api_call import _api_call, register


def _make_app() -> FastAPI:
    app = FastAPI()
    app.state.received = []

    @app.post("/hooks/ping")
    async def ping(request: Request):
        body = await request.json()
        app.state.received.append({"body": body, "auth": request.headers.get("x-api-key")})
        return JSONResponse({"ok": True, "echo": body, "auth": request.headers.get("x-api-key")})

    @app.get("/hooks/fail")
    async def fail():
        return JSONResponse({"error": "boom"}, status_code=500)

    return app


def _make_scheduler(app):
    scheduler = MagicMock()
    scheduler._kirak_instance = MagicMock()
    scheduler._kirak_instance.app = app
    return scheduler


class TestApiCall:
    async def test_dispatches_in_process_via_asgi_transport(self):
        app = _make_app()
        scheduler = _make_scheduler(app)
        await _api_call(scheduler, {
            "method": "POST", "path": "/hooks/ping",
            "headers": {"X-API-Key": "kk_test"}, "body": {"n": 1},
        })
        assert app.state.received == [{"body": {"n": 1}, "auth": "kk_test"}]

    async def test_absolute_url_in_path_never_leaves_the_app(self):
        """A path that looks like an external URL still resolves against
        this same in-process app, not a real network host -- there is no
        transport capable of reaching one."""
        app = _make_app()
        scheduler = _make_scheduler(app)
        # Whatever this "looks like", ASGITransport only ever knows about
        # this app's own routes -- exercising it must not raise a network
        # error (DNS/connect), only a normal 404-shaped failure at worst.
        with pytest.raises(RuntimeError) as exc_info:
            await _api_call(scheduler, {
                "method": "GET", "path": "http://evil.example.com/hooks/ping",
            })
        assert "HTTP 404" in str(exc_info.value)

    async def test_non_2xx_response_raises(self):
        app = _make_app()
        scheduler = _make_scheduler(app)
        with pytest.raises(RuntimeError, match="HTTP 500"):
            await _api_call(scheduler, {"method": "GET", "path": "/hooks/fail"})

    async def test_missing_leading_slash_is_normalized(self):
        app = _make_app()
        scheduler = _make_scheduler(app)
        await _api_call(scheduler, {"method": "POST", "path": "hooks/ping", "body": {}})
        assert app.state.received == [{"body": {}, "auth": None}]

    async def test_no_app_raises(self):
        scheduler = MagicMock()
        scheduler._kirak_instance = MagicMock()
        scheduler._kirak_instance.app = None
        with pytest.raises(RuntimeError, match="no FastAPI app"):
            await _api_call(scheduler, {"method": "GET", "path": "/x"})


class TestRegister:
    def test_registers_under_task_name(self):
        app = _make_app()
        scheduler = _make_scheduler(app)
        scheduler._registry = {}

        def fake_task_decorator(name):
            def decorator(func):
                scheduler._registry[name] = func
                return func
            return decorator
        scheduler.task = fake_task_decorator

        register(scheduler)
        assert "api_call" in scheduler._registry
