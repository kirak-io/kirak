# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak/monitoring/middleware.py -- MonitoringMiddleware."""

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from kirak.monitoring.middleware import MonitoringMiddleware


def _build_app():
    app = FastAPI()
    app.add_middleware(MonitoringMiddleware)

    @app.get("/ok")
    async def ok():
        return JSONResponse({"hello": "world"})

    @app.post("/echo")
    async def echo(payload: dict):
        return JSONResponse(payload)

    @app.get("/stream")
    async def stream():
        def gen():
            yield b"chunk1"
            yield b"chunk2"
        return StreamingResponse(gen(), media_type="text/plain")

    @app.get("/slow-stream")
    async def slow_stream():
        async def gen():
            for _ in range(3):
                await asyncio.sleep(0.1)
                yield b"data: chunk\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    @app.get("/boom-with-secret")
    async def boom_with_secret():
        raise RuntimeError("invalid token=abc123 for user@example.com")

    @app.get("/monitoring/health")
    async def monitoring_health():
        return JSONResponse({"sqlite_reachable": True})

    @app.get("/{model_name}/count")
    async def model_count(model_name: str):
        return JSONResponse({"count": 0})

    return app


class TestDisabledPath:
    def test_no_kirak_on_app_state_is_passthrough(self):
        app = _build_app()
        client = TestClient(app)
        response = client.get("/ok")
        assert response.status_code == 200
        assert response.json() == {"hello": "world"}

    def test_monitoring_not_in_enabled_modules_is_a_noop(self):
        app = _build_app()
        mock_kirak = MagicMock()
        app.state.kirak = mock_kirak
        app.state.enabled_modules = ("scheduler",)  # monitoring not enabled

        client = TestClient(app)
        response = client.get("/ok")

        assert response.status_code == 200
        mock_kirak.monitoring.enqueue.assert_not_called()
        mock_kirak.monitoring.enqueue_error.assert_not_called()


class TestEnabledPath:
    def _enabled_app(self):
        app = _build_app()
        mock_kirak = MagicMock()
        mock_kirak.monitoring.slug = "monitoring"
        app.state.kirak = mock_kirak
        app.state.enabled_modules = ("monitoring",)
        return app, mock_kirak

    def test_pushes_correctly_shaped_record(self):
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.post("/echo", json={"a": 1})

        assert response.status_code == 200
        mock_kirak.monitoring.enqueue.assert_called_once()
        record = mock_kirak.monitoring.enqueue.call_args[0][0]

        assert record["method"] == "POST"
        assert record["route"] == "/echo"
        assert record["path"] == "/echo"
        assert record["status_code"] == 200
        assert record["duration_ms"] >= 0
        assert isinstance(record["req_bytes"], int) and record["req_bytes"] > 0
        assert isinstance(record["resp_bytes"], int) and record["resp_bytes"] > 0

    def test_route_keeps_template_while_path_is_the_concrete_url(self):
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.get("/users/count")

        assert response.status_code == 200
        record = mock_kirak.monitoring.enqueue.call_args[0][0]
        assert record["route"] == "/{model_name}/count"
        assert record["path"] == "/users/count"

    def test_resp_bytes_is_none_for_streaming_response(self):
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.get("/stream")

        assert response.status_code == 200
        record = mock_kirak.monitoring.enqueue.call_args[0][0]
        assert record["resp_bytes"] is None

    def test_streaming_duration_covers_the_whole_body(self):
        """A streamed response (AI SSE) was timed when its headers went out, so a
        300 ms stream was recorded as ~0 ms."""
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.get("/slow-stream")

        assert response.status_code == 200
        assert response.text.count("chunk") == 3
        mock_kirak.monitoring.enqueue.assert_called_once()
        record = mock_kirak.monitoring.enqueue.call_args[0][0]
        assert record["duration_ms"] >= 250
        assert record["route"] == "/slow-stream"
        assert record["status_code"] == 200

    def test_exception_triggers_enqueue_error_and_still_propagates(self):
        app, mock_kirak = self._enabled_app()
        client = TestClient(app, raise_server_exceptions=True)

        with pytest.raises(RuntimeError, match="kaboom"):
            client.get("/boom")

        mock_kirak.monitoring.enqueue_error.assert_called_once()
        error_record = mock_kirak.monitoring.enqueue_error.call_args[0][0]
        assert error_record["exception"] == "RuntimeError"
        assert "kaboom" in error_record["traceback"]

    def test_exception_is_recorded_as_a_500_request(self):
        """The unhandled-exception handler answers 500 outside this middleware;
        without a request row the crash is missing from 5xx_rate, /summary and /metrics."""
        app, mock_kirak = self._enabled_app()
        client = TestClient(app, raise_server_exceptions=False)

        response = client.get("/boom")

        assert response.status_code == 500
        mock_kirak.monitoring.enqueue.assert_called_once()
        record = mock_kirak.monitoring.enqueue.call_args[0][0]
        assert record["status_code"] == 500
        assert record["route"] == "/boom"
        assert record["method"] == "GET"
        assert record["duration_ms"] >= 0
        assert record["resp_bytes"] is None
        error_record = mock_kirak.monitoring.enqueue_error.call_args[0][0]
        assert record["request_id"] == error_record["request_id"]

    def test_exception_message_is_redacted_in_traceback(self):
        """The exception message never passes through a logger, so it
        bypasses RedactionFilter -- middleware.py must redact it directly."""
        app, mock_kirak = self._enabled_app()
        client = TestClient(app, raise_server_exceptions=True)

        with pytest.raises(RuntimeError):
            client.get("/boom-with-secret")

        error_record = mock_kirak.monitoring.enqueue_error.call_args[0][0]
        assert "abc123" not in error_record["traceback"]
        assert "user@example.com" not in error_record["traceback"]

    def test_unmatched_path_is_not_recorded(self):
        """A path that matches no registered route (bot/scanner probes like
        /wp-includes/wlwmanifest.xml) must not create a throwaway route row --
        route is None in the ASGI scope for these, unlike a real 404 returned
        by a matched handler."""
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.get("/wp-includes/wlwmanifest.xml")

        assert response.status_code == 404
        mock_kirak.monitoring.enqueue.assert_not_called()

    def test_monitoring_routes_are_not_self_instrumented(self):
        app, mock_kirak = self._enabled_app()
        client = TestClient(app)

        response = client.get("/monitoring/health")

        assert response.status_code == 200
        mock_kirak.monitoring.enqueue.assert_not_called()
