# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential checks of the scheduler queue backends, with the Redis and RabbitMQ clients faked."""
from types import SimpleNamespace

import pytest

pytest.importorskip("redis", reason="redis not installed")
pytest.importorskip("aiormq", reason="aio-pika not installed")

import redis.asyncio
import redis.exceptions
from aiormq.exceptions import AMQPConnectionError, ConnectionNotAllowed, ProbableAuthenticationError

from kirak.core import provider_check as pc
from kirak.scheduler.backends.database import DatabaseBackend
from kirak.scheduler.backends.rabbitmq import RabbitMQBackend
from kirak.scheduler.backends.redis import RedisBackend

PASSWORD = "s3cr3t-pass"


class _FakeRedis:
    def __init__(self, error=None):
        self.error = error
        self.closed = False

    async def ping(self):
        if self.error:
            raise self.error
        return True

    async def aclose(self):
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch):
    made = {}

    def use(error=None):
        client = _FakeRedis(error)

        def from_url(url, **kwargs):
            made.update(url=url, kwargs=kwargs)
            return client
        monkeypatch.setattr(redis.asyncio, "from_url", from_url)
        return client, made
    return use


class TestRedis:
    async def test_ping(self, fake_redis):
        client, made = fake_redis()
        result = await RedisBackend({"url": f"redis://:{PASSWORD}@cache:6379/0", "redis_ssl": True}).check(timeout=4)
        assert result.status == pc.OK
        assert made["kwargs"] == {"decode_responses": True, "ssl": True,
                                  "socket_connect_timeout": 4, "socket_timeout": 4}
        assert client.closed
        assert PASSWORD not in result.message

    async def test_default_url_is_said(self, fake_redis):
        fake_redis()
        result = await RedisBackend({}).check()
        assert "default URL" in result.message

    @pytest.mark.parametrize("error,code", [
        (redis.exceptions.AuthenticationError("WRONGPASS"), pc.CREDENTIALS_INVALID),
        (redis.exceptions.TimeoutError("Timeout connecting"), pc.PROVIDER_TIMEOUT),
        (redis.exceptions.ConnectionError(f"Error connecting to redis://:{PASSWORD}@cache"), pc.PROVIDER_UNREACHABLE),
    ])
    async def test_failures(self, fake_redis, error, code):
        client, _ = fake_redis(error)
        result = await RedisBackend({"url": f"redis://:{PASSWORD}@cache:6379"}).check()
        assert (result.status, result.code) == (pc.FAILED, code)
        assert PASSWORD not in repr(result)
        assert client.closed


class _FakeConnection:
    def __init__(self):
        self.closed = False
        self.channels = 0

    async def channel(self):
        self.channels += 1

    async def close(self):
        self.closed = True


class TestRabbitMQ:
    async def test_connects_and_opens_a_channel(self, monkeypatch):
        import aio_pika
        connection = _FakeConnection()
        seen = {}

        async def connect(url, timeout=None):
            seen.update(url=url, timeout=timeout)
            return connection
        monkeypatch.setattr(aio_pika, "connect", connect)
        result = await RabbitMQBackend({"url": f"amqp://app:{PASSWORD}@mq/prod"}).check(timeout=3)
        assert result.status == pc.OK
        assert (seen["timeout"], connection.channels, connection.closed) == (3, 1, True)
        assert PASSWORD not in result.message

    @pytest.mark.parametrize("error,code", [
        (ProbableAuthenticationError("ACCESS_REFUSED"), pc.CREDENTIALS_INVALID),
        (ConnectionNotAllowed("vhost not allowed"), pc.PERMISSION_DENIED),
        (AMQPConnectionError("Connect call failed"), pc.PROVIDER_UNREACHABLE),
    ])
    async def test_failures(self, monkeypatch, error, code):
        import aio_pika

        async def connect(url, timeout=None):
            raise error
        monkeypatch.setattr(aio_pika, "connect", connect)
        result = await RabbitMQBackend({"url": f"amqp://app:{PASSWORD}@mq/prod"}).check()
        assert (result.status, result.code) == (pc.FAILED, code)
        assert PASSWORD not in repr(result)


class TestDatabase:
    async def test_has_no_credentials_of_its_own(self):
        backend = DatabaseBackend({}, SimpleNamespace(db=object()))
        for live in (True, False):
            result = await backend.check(live=live)
            assert (result.status, result.code) == (pc.UNVERIFIED, pc.CHECK_NOT_SUPPORTED)
