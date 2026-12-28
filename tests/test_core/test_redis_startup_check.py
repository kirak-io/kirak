# SPDX-License-Identifier: Apache-2.0
"""Startup reports a KIRAK_REDIS_URL that cannot work. A wrong or missing password
and a TLS mismatch (rediss:// to a plain Redis, redis:// to a TLS one, an untrusted
certificate) stop startup: they never fix themselves. An unreachable Redis logs an ERROR
and the app starts, as Redis may come up after it."""
import asyncio
import datetime
import logging
import ssl
from types import SimpleNamespace

import pytest

pytest.importorskip("redis")
from redis.exceptions import AuthenticationError  # noqa: E402

from kirak.core.exceptions import ConfigurationError  # noqa: E402
from kirak.core.utils import redis_client  # noqa: E402
from kirak.kirak_instance import Kirak  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(redis_client, "_down_until", 0.0)
    monkeypatch.setattr(redis_client, "_CONNECT_TIMEOUT", 0.3)
    monkeypatch.setattr(redis_client, "_SOCKET_TIMEOUT", 0.3)
    yield
    redis_client._client = None


async def _startup(monkeypatch, url):
    monkeypatch.setenv("KIRAK_REDIS_URL", url)
    app = SimpleNamespace(manifest=SimpleNamespace(base_url=None))
    await asyncio.wait_for(Kirak._claim_redis_key_prefix(app), 10)


@pytest.fixture
async def plain_redis():
    """Answers like Redis: waits for a full line, then replies. A TLS ClientHello has no
    newline, so a TLS client waits, as against a real Redis."""
    async def serve(reader, writer):
        try:
            while line := await reader.readline():
                writer.write(b"-NOAUTH Authentication required.\r\n" if b"HELLO" in line.upper() else b"+PONG\r\n")
                await writer.drain()
        except ConnectionError:
            pass

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


def _self_signed(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    (tmp_path / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
    return context


@pytest.fixture
async def tls_server(tmp_path):
    """A TLS-only server, like Redis with only tls-port: a plain-text client is reset."""
    async def serve(reader, writer):
        try:
            await reader.read(4096)
        except (ConnectionError, ssl.SSLError):
            pass
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=_self_signed(tmp_path))
    yield server.sockets[0].getsockname()[1]
    server.close()


@pytest.mark.asyncio
async def test_a_wrong_password_stops_startup(monkeypatch):
    async def refused():
        raise AuthenticationError("invalid username-password pair or user is disabled.")

    monkeypatch.setattr(redis_client, "get_redis_client", refused)
    with pytest.raises(ConfigurationError, match="credentials"):
        await _startup(monkeypatch, "redis://:wrong@127.0.0.1:6379/0")


@pytest.mark.asyncio
async def test_rediss_to_a_plain_redis_stops_startup(monkeypatch, plain_redis):
    with pytest.raises(ConfigurationError, match="redis://"):
        await _startup(monkeypatch, f"rediss://127.0.0.1:{plain_redis}/0")


@pytest.mark.asyncio
async def test_redis_to_a_tls_redis_stops_startup(monkeypatch, tls_server):
    with pytest.raises(ConfigurationError, match="rediss://"):
        await _startup(monkeypatch, f"redis://127.0.0.1:{tls_server}/0")


@pytest.mark.asyncio
async def test_an_untrusted_certificate_stops_startup(monkeypatch, tls_server):
    with pytest.raises(ConfigurationError, match="(?i)certificate"):
        await _startup(monkeypatch, f"rediss://127.0.0.1:{tls_server}/0")


@pytest.mark.asyncio
async def test_an_unreachable_redis_logs_an_error_and_starts(monkeypatch, caplog):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with caplog.at_level(logging.WARNING):
        await _startup(monkeypatch, f"redis://127.0.0.1:{port}/0")
    [record] = [r for r in caplog.records if "Redis" in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert "503" in record.getMessage() and f"127.0.0.1:{port}" in record.getMessage()


@pytest.mark.asyncio
async def test_the_password_is_not_logged(monkeypatch, caplog):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with caplog.at_level(logging.WARNING):
        await _startup(monkeypatch, f"redis://:s3cret-pw@127.0.0.1:{port}/0")
    assert "s3cret-pw" not in caplog.text
