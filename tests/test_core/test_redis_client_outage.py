# SPDX-License-Identifier: Apache-2.0
"""With Redis down, a request must not wait seconds for it on every call. The shared
client had no connect or command timeout (a host that drops packets cost the OS timeout,
21 s on Linux, on each call) and retried the connection on every call. Now each call is
bounded, and after a failed connect the next ones fail at once for a few seconds."""
import asyncio
import socket
import time

import pytest

pytest.importorskip("redis")
import redis.asyncio.connection as redis_connection  # noqa: E402
from redis.exceptions import ConnectionError as RedisConnectionError  # noqa: E402
from redis.exceptions import TimeoutError as RedisTimeoutError  # noqa: E402

from kirak.core.utils import redis_client  # noqa: E402

_FAILURES = (RedisConnectionError, RedisTimeoutError)


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(redis_client, "_down_until", 0.0, raising=False)
    monkeypatch.setattr(redis_client, "_SOCKET_TIMEOUT", 0.3, raising=False)
    monkeypatch.setattr(redis_client, "_CONNECT_TIMEOUT", 0.3, raising=False)
    yield
    redis_client._client = None


def _closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def silent_redis(monkeypatch):
    """A server that accepts connections and never answers, like a hung Redis."""
    held = []

    async def accept(reader, writer):
        held.append(writer)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("KIRAK_REDIS_URL", f"redis://127.0.0.1:{port}/0")
    yield
    for writer in held:
        writer.close()
    server.close()


@pytest.fixture
async def redis_that_hangs_later():
    """A fakeredis TCP server behind a proxy; once hang() is called the proxy stops passing
    replies back, so connections already open stop getting answers."""
    import threading

    fakeredis = pytest.importorskip("fakeredis")
    if not hasattr(fakeredis, "TcpFakeServer"):
        pytest.skip("fakeredis without TcpFakeServer")
    backend = fakeredis.TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    threading.Thread(target=backend.serve_forever, daemon=True).start()
    backend_port = backend.server_address[1]
    state = {"hung": False}
    writers = []  # both sides of every proxied connection

    async def pipe(reader, writer, replies):
        while data := await reader.read(4096):
            if not (replies and state["hung"]):
                writer.write(data)
                await writer.drain()
        writer.close()

    async def proxy(client_reader, client_writer):
        backend_reader, backend_writer = await asyncio.open_connection("127.0.0.1", backend_port)
        writers.extend([client_writer, backend_writer])
        await asyncio.gather(pipe(client_reader, backend_writer, False),
                             pipe(backend_reader, client_writer, True), return_exceptions=True)

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1], lambda: state.update(hung=True)
    # Closing the server leaves its connections open, and server_close() joins fakeredis's
    # handler threads, which block reading them: close every connection first.
    for writer in writers:
        writer.close()
    await asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True)
    server.close()
    backend.shutdown()
    backend.server_close()


async def _timed_failure():
    """Seconds one get_redis_client() call takes to fail (bounded, so old code fails, not hangs)."""
    start = time.monotonic()
    with pytest.raises(_FAILURES):
        await asyncio.wait_for(redis_client.get_redis_client(), 5)
    return time.monotonic() - start


@pytest.mark.asyncio
async def test_a_redis_that_never_answers_fails_within_the_timeout(silent_redis):
    assert await _timed_failure() < 2


@pytest.mark.asyncio
async def test_after_a_failure_the_next_calls_fail_at_once(silent_redis):
    await _timed_failure()
    for _ in range(5):
        assert await _timed_failure() < 0.1


@pytest.mark.asyncio
async def test_a_redis_that_hangs_after_connecting_costs_one_timeout(monkeypatch, redis_that_hangs_later):
    port, hang = redis_that_hangs_later
    monkeypatch.setenv("KIRAK_REDIS_URL", f"redis://127.0.0.1:{port}/0")
    client = await redis_client.get_redis_client()
    assert await client.ping() is True

    hang()
    start = time.monotonic()
    with pytest.raises(_FAILURES):
        await asyncio.wait_for(client.ping(), 5)
    assert time.monotonic() - start < 2
    for _ in range(5):
        start = time.monotonic()
        with pytest.raises(_FAILURES):
            await asyncio.wait_for(client.ping(), 5)
        assert time.monotonic() - start < 0.1


@pytest.mark.asyncio
async def test_an_outage_costs_one_connect_attempt_per_window(monkeypatch):
    monkeypatch.setenv("KIRAK_REDIS_URL", f"redis://127.0.0.1:{_closed_port()}/0")
    attempts = []
    real_connect = redis_connection.Connection._connect

    async def counting_connect(self):
        attempts.append(1)
        return await real_connect(self)

    monkeypatch.setattr(redis_connection.Connection, "_connect", counting_connect)
    for _ in range(5):
        await _timed_failure()
    assert len(attempts) == 1

    # Once the window is over, the next call tries Redis again (and recovers if it is back).
    monkeypatch.setattr(redis_client, "_down_until", 0.0)
    await _timed_failure()
    assert len(attempts) == 2
