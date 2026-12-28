# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""RabbitMQ backend: failed jobs are retried or parked, and waiting jobs are delayed.

A failed job used to be lost: the worker called nack(), a no-op here, then returned
normally and the consumer acknowledged the message. A message that was not due yet was
requeued at once and redelivered in a tight loop. There is no broker in these tests: a
fake channel records what the backend publishes and how it settles each message.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("aio_pika", reason="aio-pika not installed")

from aiormq.exceptions import ChannelLockedResource

from kirak.core.exceptions import ConfigurationError
from kirak.scheduler.backends.base import Job
from kirak.scheduler.backends.rabbitmq import DELAY_SUFFIX, FAILED_SUFFIX, MAX_DELAY_SECONDS, RabbitMQBackend
from kirak.scheduler.worker import Worker
from kirak.scheduler.scheduler import sign_job_payload, verified_job_payload

CONSUMER_TIMEOUT_MARGIN = 60
SLOT = 1_790_000_040  # a minute boundary


class FakeMessage:
    """The parts of aio_pika.IncomingMessage the backend uses."""

    def __init__(self, data, redelivered=False):
        self.body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.redelivered = redelivered
        self.log = []

    async def ack(self):
        self.log.append("ack")

    async def nack(self, requeue=True):
        self.log.append(f"nack requeue={requeue}")

    async def reject(self, requeue=False):
        self.log.append(f"reject requeue={requeue}")


class FakeQueue:
    def __init__(self, name):
        self.name = name
        self.callback = None

    async def consume(self, callback):
        self.callback = callback


class Published:
    def __init__(self, routing_key, message):
        self.routing_key = routing_key
        self.body = json.loads(message.body.decode())
        self.expiration = message.expiration
        self.persistent = int(message.delivery_mode) == 2


class FakeChannel:
    def __init__(self):
        self.declared = {}
        self.queues = {}
        self.published = []
        self.default_exchange = SimpleNamespace(publish=self._publish)

    async def declare_queue(self, name, durable=False, arguments=None):
        self.declared[name] = {"durable": durable, "arguments": arguments}
        return self.queues.setdefault(name, FakeQueue(name))

    async def _publish(self, message, routing_key):
        self.published.append(Published(routing_key, message))


def _backend():
    scheduler = SimpleNamespace(config=SimpleNamespace(concurrency=4, job_timeout=600, retry_backoff=60, poll_interval=1))
    backend = RabbitMQBackend({}, scheduler)
    backend._channel = FakeChannel()
    return backend


def _data(job_id="j1", task="t", attempts=0, max_attempts=3, run_at=0, queue="default"):
    return {"id": job_id, "task": task, "payload": sign_job_payload(task, {"n": 1}), "attempts": attempts,
            "max_attempts": max_attempts, "run_at": run_at, "queue": queue}


async def _consume(backend, handler, queue="default"):
    """Start consuming and return the callback RabbitMQ would call per message."""
    task = asyncio.create_task(backend.start_consuming(queue, handler))
    await asyncio.sleep(0.02)
    callback = backend._channel.queues[queue].callback
    return callback, task


def _worker(backend, task_func):
    scheduler = MagicMock()
    scheduler.config = SimpleNamespace(job_timeout=600, retry_backoff=60, poll_interval=1, concurrency=4, default_queue="default")
    scheduler._registry = {"t": task_func}
    scheduler.run_hooks = AsyncMock(side_effect=lambda model, hook, payload, user: payload)
    worker = Worker(scheduler)
    worker._semaphores["r"] = asyncio.Semaphore(4)
    return worker


async def _fail(payload):
    raise RuntimeError("task failed")


class TestSuccessfulJob:
    async def test_job_is_acked_once_and_nothing_is_published(self):
        backend = _backend()
        worker = _worker(backend, AsyncMock())
        callback, task = await _consume(backend, lambda job: worker._run_job("r", backend, job))
        message = FakeMessage(_data())
        await callback(message)
        task.cancel()
        assert message.log == ["ack"]
        assert backend._channel.published == []
        assert backend._inflight == {}


class TestFailedJobIsRetried:
    async def test_failure_publishes_a_delayed_retry_then_acks_the_original(self):
        backend = _backend()
        worker = _worker(backend, _fail)
        callback, task = await _consume(backend, lambda job: worker._run_job("r", backend, job))
        message = FakeMessage(_data())
        await callback(message)
        task.cancel()

        assert message.log == ["ack"]
        [retry] = backend._channel.published
        assert retry.routing_key == "default" + DELAY_SUFFIX
        # retry_at is rounded up to the next whole second, so the delay can be one second over the backoff
        assert 55 <= retry.expiration <= 61
        assert retry.body["attempts"] == 1
        assert retry.body["run_at"] >= int(time.time()) + 55
        assert "task failed" in retry.body["error"]
        assert verified_job_payload("t", retry.body["payload"]) == {"n": 1}
        assert retry.persistent

    async def test_a_retry_that_is_due_goes_straight_to_the_queue(self):
        backend = _backend()
        callback, task = await _consume(backend, AsyncMock())
        message = FakeMessage(_data())
        backend._inflight["j1"] = (message, _data(), "default")
        await backend.nack("j1", "boom", int(time.time()) - 5)
        task.cancel()
        [retry] = backend._channel.published
        assert retry.routing_key == "default" and retry.expiration is None

    async def test_the_last_attempt_is_parked_in_the_failed_queue_with_its_error(self):
        backend = _backend()
        worker = _worker(backend, _fail)
        callback, task = await _consume(backend, lambda job: worker._run_job("r", backend, job))
        message = FakeMessage(_data(attempts=2, max_attempts=3))
        await callback(message)
        task.cancel()

        assert message.log == ["ack"]
        [parked] = backend._channel.published
        assert parked.routing_key == "default" + FAILED_SUFFIX
        assert parked.body["attempts"] == 3
        assert "task failed" in parked.body["error"]
        assert verified_job_payload("t", parked.body["payload"]) == {"n": 1}
        assert parked.persistent

    async def test_full_lifecycle_runs_every_attempt_then_parks_the_job(self):
        backend = _backend()
        ran = []

        async def failing(payload):
            ran.append(1)
            raise RuntimeError("task failed")

        worker = _worker(backend, failing)
        callback, task = await _consume(backend, lambda job: worker._run_job("r", backend, job))
        body = _data(max_attempts=3)
        messages = []
        # Each failure republishes to the delay queue; RabbitMQ delivers it back once it expires.
        for delivery in range(3):
            message = FakeMessage(body)
            messages.append(message)
            with patch("kirak.scheduler.backends.rabbitmq.time.time", return_value=time.time() + 1000 * delivery):
                await callback(message)
            last = backend._channel.published[-1]
            body = last.body
        task.cancel()

        assert len(ran) == 3
        assert all(m.log == ["ack"] for m in messages)
        assert [p.routing_key for p in backend._channel.published] == [
            "default" + DELAY_SUFFIX, "default" + DELAY_SUFFIX, "default" + FAILED_SUFFIX,
        ]


class TestWaitingJobs:
    async def test_a_message_that_is_not_due_waits_in_the_delay_queue_instead_of_being_requeued(self):
        backend = _backend()
        handler = AsyncMock()
        callback, task = await _consume(backend, handler)
        message = FakeMessage(_data(run_at=int(time.time()) + 600))
        await callback(message)
        task.cancel()

        assert message.log == ["ack"]
        handler.assert_not_awaited()
        [waiting] = backend._channel.published
        assert waiting.routing_key == "default" + DELAY_SUFFIX
        assert 595 <= waiting.expiration <= 600

    async def test_enqueue_with_a_future_run_at_goes_to_the_delay_queue(self):
        backend = _backend()
        await backend.enqueue("t", {"n": 1}, queue="emails", run_at=int(time.time()) + 300)
        [waiting] = backend._channel.published
        assert waiting.routing_key == "emails" + DELAY_SUFFIX
        assert 295 <= waiting.expiration <= 300

    async def test_enqueue_that_is_due_goes_to_the_queue(self):
        backend = _backend()
        job_id = await backend.enqueue("t", {"n": 1}, queue="emails", run_at=int(time.time()))
        [ready] = backend._channel.published
        assert ready.routing_key == "emails" and ready.expiration is None
        assert ready.body["id"] == job_id

    async def test_a_very_long_delay_is_served_in_chunks(self):
        backend = _backend()
        await backend.enqueue("t", {}, run_at=int(time.time()) + 90 * 24 * 3600)
        assert backend._channel.published[0].expiration == MAX_DELAY_SECONDS


class TestTopology:
    async def test_delay_queue_dead_letters_back_to_the_named_queue(self):
        backend = _backend()
        await backend.enqueue("t", {}, queue="emails", run_at=0)
        declared = backend._channel.declared
        assert declared["emails" + DELAY_SUFFIX]["arguments"] == {
            "x-dead-letter-exchange": "", "x-dead-letter-routing-key": "emails",
        }
        assert declared["emails" + FAILED_SUFFIX]["arguments"] is None
        assert all(declared[name]["durable"] for name in declared)

    async def test_extra_queues_are_declared_once_per_named_queue(self):
        backend = _backend()
        with patch.object(backend._channel, "declare_queue", wraps=backend._channel.declare_queue) as declare:
            await backend.enqueue("t", {}, queue="emails", run_at=0)
            await backend.enqueue("t", {}, queue="emails", run_at=0)
        names = [c.args[0] for c in declare.call_args_list]
        assert names.count("emails" + DELAY_SUFFIX) == 1
        assert names.count("emails") == 2


class TestSettlement:
    async def test_shutdown_mid_job_gives_the_message_back(self):
        backend = _backend()
        started = asyncio.Event()

        async def hang(job):
            started.set()
            await asyncio.sleep(60)

        callback, consumer = await _consume(backend, hang)
        message = FakeMessage(_data())
        running = asyncio.create_task(callback(message))
        await started.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        consumer.cancel()
        assert message.log == ["nack requeue=True"]
        assert backend._inflight == {}

    async def test_a_handler_that_raises_parks_the_job_instead_of_losing_it(self):
        backend = _backend()
        callback, task = await _consume(backend, AsyncMock(side_effect=RuntimeError("bug")))
        message = FakeMessage(_data())
        await callback(message)
        task.cancel()
        assert message.log == ["ack"]
        [parked] = backend._channel.published
        assert parked.routing_key == "default" + FAILED_SUFFIX
        assert "bug" in parked.body["error"]

    async def test_a_handler_that_settles_nothing_gets_its_message_acked(self):
        backend = _backend()
        callback, task = await _consume(backend, AsyncMock())
        message = FakeMessage(_data())
        await callback(message)
        task.cancel()
        assert message.log == ["ack"]
        assert backend._inflight == {}

    async def test_nack_after_ack_does_nothing(self):
        """The worker can nack a job it already acked (an after_job hook that raises)."""
        backend = _backend()
        message = FakeMessage(_data())
        backend._inflight["j1"] = (message, _data(), "default")
        await backend.ack("j1")
        await backend.nack("j1", "late error", int(time.time()) + 60)
        assert message.log == ["ack"]
        assert backend._channel.published == []

    @pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"task": "t"}', b'{"id": "x"}'])
    async def test_a_message_that_is_not_a_job_is_dropped_not_stuck(self, body):
        backend = _backend()
        handler = AsyncMock()
        callback, task = await _consume(backend, handler)
        message = FakeMessage(body)
        await callback(message)
        task.cancel()
        assert message.log == ["reject requeue=False"]
        handler.assert_not_awaited()
        assert backend._channel.published == []


class TestRedeliveredJobs:
    """The attempts live in the message body, so a message the broker redelivered
    after a worker crash (or shutdown, or broker timeout) still had its old count and
    max_retries never stopped it: a max_retries 2 job ran 5 times over 4 crashes."""

    async def test_a_redelivered_job_counts_the_lost_run_in_a_new_copy(self):
        backend = _backend()
        handler = AsyncMock()
        callback, task = await _consume(backend, handler)
        message = FakeMessage(_data(attempts=0, max_attempts=3), redelivered=True)
        await callback(message)
        task.cancel()

        handler.assert_not_awaited()
        assert message.log == ["ack"]
        [copy] = backend._channel.published
        assert copy.routing_key == "default" and copy.expiration is None
        assert (copy.body["id"], copy.body["attempts"], verified_job_payload("t", copy.body["payload"])) == ("j1", 1, {"n": 1})
        assert copy.persistent

    async def test_a_redelivered_job_with_no_runs_left_is_parked(self):
        backend = _backend()
        handler = AsyncMock()
        callback, task = await _consume(backend, handler)
        message = FakeMessage(_data(attempts=1, max_attempts=2), redelivered=True)
        await callback(message)
        task.cancel()

        handler.assert_not_awaited()
        assert message.log == ["ack"]
        [parked] = backend._channel.published
        assert parked.routing_key == "default" + FAILED_SUFFIX
        assert parked.body["attempts"] == 2
        assert "stopped during the job" in parked.body["error"]

    async def test_a_job_the_worker_never_finishes_runs_max_retries_times(self):
        """Each run is interrupted, so the broker hands the same message back each time."""
        backend = _backend()
        runs = []

        async def interrupted(job):
            runs.append(job.attempts)
            raise asyncio.CancelledError

        callback, task = await _consume(backend, interrupted)
        deliveries = [FakeMessage(_data(max_attempts=2))]
        seen = 0
        while deliveries and len(runs) < 10:
            message = deliveries.pop(0)
            try:
                await callback(message)
            except asyncio.CancelledError:
                pass
            if "nack requeue=True" in message.log:
                deliveries.append(FakeMessage(message.body, redelivered=True))
            for published in backend._channel.published[seen:]:
                if published.routing_key == "default":
                    deliveries.append(FakeMessage(published.body))
            seen = len(backend._channel.published)
        task.cancel()

        assert runs == [1, 2]
        assert backend._channel.published[-1].routing_key == "default" + FAILED_SUFFIX


class TestJobTimeLimit:
    """RabbitMQ gives a delivery back when it is not acked within the broker's
    consumer_timeout (30 min by default), below job_timeout (60 min by default). A long
    job then ran again on another worker while the first run was still going."""

    def test_the_default_caps_the_limit_below_rabbitmqs_default_consumer_timeout(self):
        assert RabbitMQBackend({}).job_time_limit(3600) == 1800 - CONSUMER_TIMEOUT_MARGIN

    def test_a_raised_consumer_timeout_allows_the_full_job_timeout(self):
        assert RabbitMQBackend({"consumer_timeout": 7200}).job_time_limit(3600) == 3600

    def test_a_short_job_timeout_is_kept(self):
        assert RabbitMQBackend({}).job_time_limit(300) == 300

    @pytest.mark.parametrize("value", ["1800", 60, 30, -5, True, 1800.5])
    def test_an_invalid_consumer_timeout_fails_early(self, value):
        with pytest.raises(ConfigurationError, match="consumer_timeout"):
            RabbitMQBackend({"consumer_timeout": value})

    async def test_connect_sets_global_qos(self, monkeypatch):
        import aio_pika

        channel = AsyncMock()
        connection = AsyncMock()
        connection.channel = AsyncMock(return_value=channel)
        monkeypatch.setattr(aio_pika, "connect_robust", AsyncMock(return_value=connection))
        scheduler = SimpleNamespace(config=SimpleNamespace(concurrency=3, job_timeout=600))
        await RabbitMQBackend({}, scheduler).connect()
        channel.set_qos.assert_called_once_with(prefetch_count=3, global_=True)

    async def test_connect_warns_when_jobs_are_capped(self, monkeypatch, caplog):
        import aio_pika

        channel = AsyncMock()
        connection = AsyncMock()
        connection.channel = AsyncMock(return_value=channel)
        monkeypatch.setattr(aio_pika, "connect_robust", AsyncMock(return_value=connection))
        scheduler = SimpleNamespace(config=SimpleNamespace(concurrency=4, job_timeout=3600))
        with caplog.at_level("WARNING", logger="scheduler.rabbitmq"):
            await RabbitMQBackend({"name": "mq"}, scheduler).connect()
        assert "1740" in caplog.text and "consumer_timeout" in caplog.text

    async def test_the_worker_stops_a_job_at_the_capped_limit(self):
        backend = _backend()
        backend.job_time_limit = lambda job_timeout: 0.05
        started = []

        async def slow(payload):
            started.append(1)
            await asyncio.sleep(5)

        worker = _worker(backend, slow)
        callback, task = await _consume(backend, lambda job: worker._run_job("r", backend, job))
        message = FakeMessage(_data())
        await asyncio.wait_for(callback(message), timeout=2)
        task.cancel()

        assert started and message.log == ["ack"]
        [retry] = backend._channel.published
        assert "exceeded 0.05s" in retry.body["error"] and "consumer_timeout" in retry.body["error"]


class FakeLockBroker:
    """Exclusive queues as RabbitMQ keeps them: one owning connection per name."""

    def __init__(self):
        self.owners = {}

    async def connect(self, url, **kwargs):
        return FakeLockConnection(self)


class FakeLockConnection:
    def __init__(self, broker):
        self.broker = broker
        self.is_closed = False

    async def channel(self):
        return FakeLockChannel(self)

    async def close(self):
        self.is_closed = True
        for name in [n for n, owner in self.broker.owners.items() if owner is self]:
            del self.broker.owners[name]


class FakeLockChannel:
    def __init__(self, connection):
        self.connection = connection

    async def declare_queue(self, name, exclusive=False, **kwargs):
        owner = self.connection.broker.owners.get(name)
        if exclusive and owner is not None and owner is not self.connection:
            raise ChannelLockedResource("RESOURCE_LOCKED - cannot obtain exclusive access")
        self.connection.broker.owners[name] = self.connection

    async def queue_delete(self, name):
        self.connection.broker.owners.pop(name, None)

    async def close(self):
        pass


class TestCronLock:
    """RabbitMQ had no cron lock (the base class always says yes), so with two
    replicas every cron fired once per replica."""

    async def test_only_one_instance_gets_the_lock(self, monkeypatch):
        import aio_pika

        broker = FakeLockBroker()
        monkeypatch.setattr(aio_pika, "connect", broker.connect)
        first, second = _backend(), _backend()
        assert await first.try_acquire_cron_lock("digest", slot=SLOT) is True
        assert await second.try_acquire_cron_lock("digest", slot=SLOT) is False
        assert await second.try_acquire_cron_lock("other", slot=SLOT) is True

    async def test_the_next_minute_is_a_lock_of_its_own(self, monkeypatch):
        """The lock is per minute fired, so the next minute is free at once."""
        import aio_pika

        broker = FakeLockBroker()
        monkeypatch.setattr(aio_pika, "connect", broker.connect)
        first, second = _backend(), _backend()
        assert await first.try_acquire_cron_lock("digest", slot=SLOT) is True
        assert await second.try_acquire_cron_lock("digest", slot=SLOT + 60) is True

    async def test_the_lock_is_released_after_the_hold_time(self, monkeypatch):
        import aio_pika

        broker = FakeLockBroker()
        monkeypatch.setattr(aio_pika, "connect", broker.connect)
        monkeypatch.setattr("kirak.scheduler.backends.rabbitmq.CRON_LOCK_HOLD_SECONDS", 0.05)
        first, second = _backend(), _backend()
        assert await first.try_acquire_cron_lock("digest", slot=SLOT) is True
        await asyncio.sleep(0.2)
        assert broker.owners == {}

    async def test_disconnect_releases_the_lock(self, monkeypatch):
        import aio_pika

        broker = FakeLockBroker()
        monkeypatch.setattr(aio_pika, "connect", broker.connect)
        first, second = _backend(), _backend()
        assert await first.try_acquire_cron_lock("digest", slot=SLOT) is True
        await first.disconnect()
        assert await second.try_acquire_cron_lock("digest", slot=SLOT) is True
