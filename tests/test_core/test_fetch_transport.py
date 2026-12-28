# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/core/fetch_transport.py. Pyodide's js and pyodide.ffi modules are faked: the
fake fetch() records what it is given and answers a scripted response."""
import sys
import types

import httpx
import pytest

from kirak.core import http as outbound
from kirak.core.fetch_transport import FetchTransport


class FakeJsException(Exception):
    def __init__(self, name, message):
        super().__init__(f"{name}: {message}")
        self.name = name


class _Buffer:
    def __init__(self, data):
        self.data = data

    def to_bytes(self):
        return self.data


class _Headers:
    def __init__(self, pairs):
        self.pairs = pairs

    def entries(self):
        return iter([list(pair) for pair in self.pairs])


class _Response:
    def __init__(self, status, headers=(), body=b""):
        self.status = status
        self.headers = _Headers(headers)
        self.body = body

    async def arrayBuffer(self):
        return _Buffer(self.body)


class _Uint8Array:
    """A buffer JS owns: set() copies into it."""

    def __init__(self, size):
        self.data = bytearray(size)

    @classmethod
    def new(cls, size):
        return cls(size)

    def set(self, source):
        self.data[:] = source


class FakeJs:
    """Answers each fetch() with the next outcome (a _Response or an exception) and records the calls.
    Like Pyodide's, to_js() gives bytes as a view of Python's memory; fetch() overwrites every view before
    it reads the body, as reused memory would, so a body sent as a view arrives changed."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.timeouts = []
        self.views = []

    def to_js(self, value, dict_converter=None):
        if isinstance(value, bytes):
            view = bytearray(value)
            self.views.append(view)
            return view
        if isinstance(value, dict):
            return {key: self.to_js(item) for key, item in value.items()}
        return value

    async def fetch(self, url, init):
        for view in self.views:
            view[:] = b"\0" * len(view)
        body = init.get("body")
        if body is not None:
            init = {**init, "body": bytes(body.data if isinstance(body, _Uint8Array) else body)}
        self.calls.append((url, init))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def install(self, monkeypatch):
        js = types.ModuleType("js")
        js.fetch = self.fetch
        js.Object = types.SimpleNamespace(fromEntries=dict)
        js.Uint8Array = _Uint8Array
        js.AbortSignal = types.SimpleNamespace(timeout=lambda ms: self.timeouts.append(ms) or f"signal:{ms}")
        ffi = types.ModuleType("pyodide.ffi")
        ffi.JsException = FakeJsException
        ffi.to_js = self.to_js
        monkeypatch.setitem(sys.modules, "js", js)
        monkeypatch.setitem(sys.modules, "pyodide", types.ModuleType("pyodide"))
        monkeypatch.setitem(sys.modules, "pyodide.ffi", ffi)
        return self


async def _send(js, method="GET", url="https://api.github.com/user", **kw):
    async with httpx.AsyncClient(transport=FetchTransport(), timeout=15) as client:
        return await client.request(method, url, **kw)


class TestRequest:
    async def test_every_header_reaches_fetch_with_the_user_agent(self, monkeypatch):
        js = FakeJs(_Response(200)).install(monkeypatch)
        await _send(js, headers={"User-Agent": "kirak-test", "Authorization": "Bearer t"})
        url, init = js.calls[0]
        headers = {name.lower(): value for name, value in init["headers"]}
        assert url == "https://api.github.com/user"
        assert headers["user-agent"] == "kirak-test" and headers["authorization"] == "Bearer t"
        assert init["method"] == "GET" and init["redirect"] == "manual"
        assert "body" not in init

    async def test_the_body_is_sent_as_bytes(self, monkeypatch):
        js = FakeJs(_Response(202)).install(monkeypatch)
        await _send(js, "POST", "https://api.sendgrid.com/v3/mail/send", json={"a": 1})
        assert js.calls[0][1]["body"] == b'{"a":1}'

    async def test_the_body_is_a_copy_js_owns(self, monkeypatch):
        """A body passed as a view of Python's memory could be reused before fetch() read it: AWS then
        answered SignatureDoesNotMatch on a Worker, 4 calls in 5, as the bytes it got were not the
        ones signed."""
        js = FakeJs(_Response(200)).install(monkeypatch)
        await _send(js, "POST", "https://sns.us-east-1.amazonaws.com/", content=b"Action=Publish&Message=hi")
        assert js.calls[0][1]["body"] == b"Action=Publish&Message=hi"

    async def test_the_longest_timeout_becomes_the_abort_signal(self, monkeypatch):
        js = FakeJs(_Response(200)).install(monkeypatch)
        await _send(js)
        assert js.timeouts == [15000] and js.calls[0][1]["signal"] == "signal:15000"


class TestResponse:
    async def test_status_headers_and_body(self, monkeypatch):
        js = FakeJs(_Response(201, [("Content-Type", "application/json"), ("X-Message-Id", "m-1")],
                              b'{"ok": true}')).install(monkeypatch)
        response = await _send(js)
        assert response.status_code == 201
        assert response.headers["x-message-id"] == "m-1"
        assert response.json() == {"ok": True}

    async def test_a_body_fetch_decoded_is_not_decoded_again(self, monkeypatch):
        js = FakeJs(_Response(200, [("Content-Encoding", "gzip"), ("Content-Length", "999")],
                              b"plain")).install(monkeypatch)
        response = await _send(js)
        assert response.text == "plain"
        assert "content-encoding" not in response.headers

    async def test_a_redirect_comes_back_to_httpx(self, monkeypatch):
        js = FakeJs(_Response(302, [("Location", "https://evil.example.net/")])).install(monkeypatch)
        async with outbound.client(allowed_hosts=["api.github.com"], transport=FetchTransport()) as client:
            response = await client.get("https://api.github.com/user")
        assert response.status_code == 302 and len(js.calls) == 1


class TestFailures:
    async def test_an_abort_on_timeout_is_a_timeout(self, monkeypatch):
        FakeJs(FakeJsException("TimeoutError", "The operation was aborted due to timeout")).install(monkeypatch)
        with pytest.raises(httpx.ReadTimeout):
            await _send(None)

    async def test_another_fetch_failure_is_a_connect_error(self, monkeypatch):
        FakeJs(FakeJsException("TypeError", "Network connection lost.")).install(monkeypatch)
        with pytest.raises(httpx.ConnectError):
            await _send(None)

    async def test_send_turns_it_into_gateway_unavailable(self, monkeypatch):
        FakeJs(FakeJsException("TypeError", "Network connection lost.")).install(monkeypatch)
        async with outbound.client(allowed_hosts=["api.github.com"]) as client:
            client._transport = FetchTransport()
            with pytest.raises(outbound.GatewayUnavailable):
                await outbound.send(client, "POST", "https://api.github.com/x", error_code="GH")


class TestChoice:
    def test_on_workers_client_and_transport_use_fetch(self, monkeypatch):
        monkeypatch.setattr(outbound, "ON_WORKERS", True)
        assert isinstance(outbound.client()._transport, FetchTransport)
        assert isinstance(outbound.transport(), FetchTransport)

    def test_a_callers_transport_is_kept_on_workers(self, monkeypatch):
        monkeypatch.setattr(outbound, "ON_WORKERS", True)
        mock = httpx.MockTransport(lambda request: httpx.Response(200))
        assert outbound.client(transport=mock)._transport is mock

    def test_elsewhere_httpx_sends(self):
        assert not isinstance(outbound.client()._transport, FetchTransport)
        assert isinstance(outbound.transport(), httpx.AsyncHTTPTransport)
