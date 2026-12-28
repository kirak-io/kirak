# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The client's X-Request-ID is the request's id only when a trusted proxy
(rate_limit.trusted_proxy_ips) sent it. Otherwise the server's id is used, and it is logged
with the client's id."""
import logging
import uuid
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kirak.core.manifest import KirakManifest
from kirak.middleware.request_context import RequestContextMiddleware

CLIENT_ID = "client-abc-123"
PROXY_IP = "10.1.2.3"


def _client(trusted_proxy_ips, connecting_ip=PROXY_IP):
    manifest = KirakManifest()
    manifest.rate_limit.trusted_proxy_ips = trusted_proxy_ips
    app = FastAPI()
    app.state.kirak = SimpleNamespace(manifest=manifest)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/")
    async def root():
        return {}

    return TestClient(app, client=(connecting_ip, 50000))


def test_a_client_id_from_a_trusted_proxy_is_the_request_id():
    response = _client(["10.0.0.0/8"]).get("/", headers={"X-Request-ID": CLIENT_ID})
    assert response.headers["X-Request-ID"] == CLIENT_ID


def test_a_client_id_from_an_untrusted_client_is_replaced_and_logged(caplog):
    caplog.set_level(logging.INFO)
    response = _client([]).get("/", headers={"X-Request-ID": CLIENT_ID})
    server_id = response.headers["X-Request-ID"]
    assert server_id != CLIENT_ID
    assert uuid.UUID(server_id)
    assert any(CLIENT_ID in r.getMessage() and server_id in r.getMessage() for r in caplog.records)


def test_a_client_id_outside_the_trusted_ranges_is_replaced():
    response = _client(["192.168.0.0/16"]).get("/", headers={"X-Request-ID": CLIENT_ID})
    assert response.headers["X-Request-ID"] != CLIENT_ID


def test_an_invalid_client_id_from_a_trusted_proxy_is_replaced():
    response = _client(["10.0.0.0/8"]).get("/", headers={"X-Request-ID": "bad id\nwith newline"})
    assert uuid.UUID(response.headers["X-Request-ID"])


def test_no_client_id_gets_a_server_id():
    response = _client([]).get("/")
    assert uuid.UUID(response.headers["X-Request-ID"])
