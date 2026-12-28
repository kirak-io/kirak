# SPDX-License-Identifier: Apache-2.0
"""Client ID metadata documents: what is fetched, from where, and what is accepted."""
import asyncio
import json
import socket

import httpx
import pytest

from kirak.auth.oauth_server import clients
from kirak.auth.oauth_server.protocol import OAuthError

URL = "https://client.example.net/oauth/client.json"
DOCUMENT = {"client_id": URL, "client_name": "Desk App", "client_uri": "https://client.example.net",
            "redirect_uris": ["http://127.0.0.1:3000/callback", "https://client.example.net/cb"],
            "token_endpoint_auth_method": "none"}


class Web:
    """A web with one document; addresses is what its host resolves to."""

    def __init__(self):
        self.addresses = ["93.184.216.34"]
        self.answer = {"status_code": 200, "json": DOCUMENT}
        self.requests = []

    def respond(self, request):
        self.requests.append(request)
        return httpx.Response(**self.answer)

    async def getaddrinfo(self, host, port, **_):
        if not self.addresses:
            raise socket.gaierror()
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in self.addresses]


@pytest.fixture
async def web(monkeypatch):
    web = Web()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", web.getaddrinfo)
    make = clients.http.client
    monkeypatch.setattr(clients.http, "client",
                        lambda **options: make(**options, transport=httpx.MockTransport(web.respond)))
    return web


def directory(open_registration=True):
    return clients.ClientDirectory(None, open_registration)


async def test_a_document_is_a_client_with_a_checked_host(web):
    client = await directory().find(URL)
    assert (client.name, client.verified_host) == ("Desk App", "client.example.net")
    assert client.uri == "https://client.example.net"
    assert client.allows("http://127.0.0.1:60000/callback") and not client.allows("https://evil.example/cb")


async def test_it_connects_to_the_address_it_checked(web):
    await directory().find(URL)
    request = web.requests[0]
    assert request.url.host == "93.184.216.34" and request.headers["host"] == "client.example.net"
    assert request.extensions["sni_hostname"] == "client.example.net"


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["10.0.0.8"], ["169.254.169.254"], ["::1"], ["::ffff:10.0.0.1"], ["93.184.216.34", "192.168.1.1"],
    [],
])
async def test_private_addresses_are_never_called(web, addresses):
    web.addresses = addresses
    with pytest.raises(OAuthError) as caught:
        await directory().find(URL)
    assert caught.value.code == "invalid_client" and web.requests == []


@pytest.mark.parametrize("url", ["https://client.example.net", "https://client.example.net/", "https://a.example/../x",
                                 "https://u:p@a.example/x", "https://a.example/x#f", "https://a.example/" + "x" * 600])
async def test_urls_that_cannot_be_a_client_id(web, url):
    with pytest.raises(OAuthError):
        await directory().find(url)
    assert web.requests == []


@pytest.mark.parametrize("changes", [
    {"client_id": "https://client.example.net/other.json"}, {"client_name": ""}, {"redirect_uris": None},
    {"token_endpoint_auth_method": "private_key_jwt"},
])
async def test_documents_that_are_refused(web, changes):
    web.answer = {"status_code": 200, "json": {**DOCUMENT, **changes}}
    with pytest.raises(OAuthError) as caught:
        await directory().find(URL)
    assert caught.value.code == "invalid_client"


@pytest.mark.parametrize("answer", [
    {"status_code": 302, "headers": {"location": "https://client.example.net/2"}}, {"status_code": 404},
    {"status_code": 200, "text": "<html>"}, {"status_code": 200, "text": "x" * (clients.MAX_DOCUMENT_BYTES + 1)},
    {"status_code": 200, "text": json.dumps([1])},
])
async def test_answers_that_are_refused(web, answer):
    web.answer = answer
    with pytest.raises(OAuthError):
        await directory().find(URL)
    assert len(web.requests) == 1


async def test_a_document_is_kept_as_its_headers_allow(web):
    kept, fresh = directory(), directory()
    await kept.find(URL)
    await kept.find(URL)
    assert len(web.requests) == 1
    web.answer = {"status_code": 200, "json": DOCUMENT, "headers": {"cache-control": "no-store"}}
    await fresh.find(URL)
    await fresh.find(URL)
    assert len(web.requests) == 3


async def test_not_when_registration_is_closed(web):
    with pytest.raises(OAuthError):
        await directory(open_registration=False).find(URL)
    assert web.requests == []
