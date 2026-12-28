# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Shared fixtures for the vector tests: an in-process HTTP server for the REST providers."""
import json

import httpx
import pytest

from kirak.core import http as core_http
from kirak.vector.providers import _http


class _Server:
    """Records requests and answers them from a list of responses (the last one repeats)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(request)
        return reply

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def server(monkeypatch):
    """Route every client the providers make (kirak.core.http.client) to an in-process _Server; no real waits."""
    holder = {}
    real_client = core_http.client

    def client(**kwargs):
        return real_client(**{**kwargs, "transport": httpx.MockTransport(holder["server"])})

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(core_http, "client", client)
    monkeypatch.setattr(core_http, "_sleep", fake_sleep)
    monkeypatch.setattr(_http, "_sleep", fake_sleep)

    def use(*responses):
        holder["server"] = _Server(*responses)
        holder["server"].sleeps = sleeps
        return holder["server"]

    return use
