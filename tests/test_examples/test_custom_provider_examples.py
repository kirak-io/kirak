# SPDX-License-Identifier: Apache-2.0
"""The custom-provider examples must load, conform to the provider contract, and actually work."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from kirak.core.exceptions import KirakException
from kirak.core.manifest import NotificationsManifest, SchedulerManifest, StorageManifest
from kirak.core.providers import assert_provider_conforms

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _load(filename):
    """Import an example file with create_kirak_app stubbed out."""
    spec = importlib.util.spec_from_file_location("example_" + Path(filename).stem, EXAMPLES / filename)
    module = importlib.util.module_from_spec(spec)
    with patch("kirak.create_kirak_app", return_value=MagicMock()):
        spec.loader.exec_module(module)
    return module


def _instance(**sections):
    return SimpleNamespace(manifest=SimpleNamespace(**sections))


class TestPaymentExample:
    def test_provider_conforms(self):
        from kirak.payments.providers.base import PaymentProvider
        module = _load("custom_payment_provider.py")
        assert_provider_conforms(module.AcmePayProvider, PaymentProvider)


class TestStorageExample:
    def _storage(self, providers, default):
        from kirak.storage.storage import Storage
        manifest = StorageManifest(default_provider=default, providers=providers)
        return Storage(kirak_instance=_instance(storage=manifest))

    def test_provider_conforms(self):
        from kirak.storage.providers.base import StorageProvider
        assert_provider_conforms(_load("custom_storage_provider.py").MemoryStorageProvider, StorageProvider)

    async def test_registers_validates_and_keeps_instances_apart(self):
        module = _load("custom_storage_provider.py")
        storage = self._storage({"scratch": {"type": "memory"}, "cache": {"type": "memory"}}, "scratch")
        await module.on_kirak_ready(SimpleNamespace(storage=storage))
        storage.provider_sets()[0].validate()

        scratch, cache = storage._get_provider("scratch"), storage._get_provider("cache")
        assert await scratch.upload(b"abc", "a/b.txt", "text/plain") == "memory://scratch/a/b.txt"
        assert [f["path"] for f in await scratch.list_files("a/")] == ["a/b.txt"]
        assert await cache.list_files() == []
        assert await scratch.get_url("a/b.txt") == "memory://scratch/a/b.txt"
        assert await cache.delete("a/b.txt") is False
        assert await scratch.delete("a/b.txt") is True
        assert await scratch.list_files() == []

    async def test_works_through_the_storage_module(self):
        module = _load("custom_storage_provider.py")
        storage = self._storage({"scratch": {"type": "memory"}, "cache": {"type": "memory"}}, "scratch")
        await module.on_kirak_ready(SimpleNamespace(storage=storage))
        from kirak.storage.operations.upload_file import _upload_file
        result = await _upload_file(
            storage, "storage", {"file": b"hello", "filename": "a.txt", "path": "a.txt", "provider": "cache"},
            {"role": "system", "user_id": None, "token": None},  # storage refuses guests
        )
        assert result["data"]["provider"] == "cache"
        assert result["data"]["url"] == "memory://cache/a.txt"


class TestEmailExample:
    def _notifications(self, providers, default):
        from kirak.notifications.notifications import Notifications
        manifest = NotificationsManifest(
            email={"default_provider": default, "providers": providers}, email_from_address="from@example.com",
        )
        return Notifications(kirak_instance=_instance(notifications=manifest))

    def test_provider_conforms(self):
        from kirak.notifications.providers.base import EmailProvider
        assert_provider_conforms(_load("custom_email_provider.py").OutboxEmailProvider, EmailProvider)

    async def test_writes_one_json_line_per_email(self, tmp_path):
        module = _load("custom_email_provider.py")
        outbox = tmp_path / "out" / "mail.jsonl"
        notifications = self._notifications({"outbox": {"type": "outbox", "outbox_path": str(outbox)}}, "outbox")
        await module.on_kirak_ready(SimpleNamespace(notifications=notifications))
        for provider_set in notifications.provider_sets():
            provider_set.validate()

        from kirak.notifications.operations.send_email import _send_email
        params = {"to": "u@example.com", "subject": "Hi", "text_body": "t", "html_body": "<p>t</p>"}
        result = await _send_email(notifications, "notifications", dict(params))
        await _send_email(notifications, "notifications", dict(params))

        lines = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
        assert len(lines) == 2
        assert lines[0]["to"] == "u@example.com" and lines[0]["from"] == "from@example.com"
        assert lines[0]["provider"] == "outbox"
        assert result["data"]["id"] == lines[0]["id"] and "success" not in result["data"]

    async def test_write_failure_raises_email_error(self, tmp_path):
        module = _load("custom_email_provider.py")
        # The outbox path is a directory, so opening it for append fails.
        notifications = self._notifications({"outbox": {"type": "outbox", "outbox_path": str(tmp_path)}}, "outbox")
        await module.on_kirak_ready(SimpleNamespace(notifications=notifications))
        from kirak.notifications.operations.send_email import _send_email
        with pytest.raises(KirakException) as ei:
            await _send_email(
                notifications, "notifications",
                {"to": "u@example.com", "subject": "Hi", "text_body": "t", "html_body": "<p>t</p>"},
            )
        assert ei.value.code == "EMAIL_ERROR"


class TestImExample:
    def _notifications(self, providers, default):
        from kirak.notifications.notifications import Notifications
        manifest = NotificationsManifest(im={"default_provider": default, "providers": providers})
        return Notifications(kirak_instance=_instance(notifications=manifest))

    def test_provider_conforms(self):
        from kirak.notifications.providers.base import IMProvider
        assert_provider_conforms(_load("custom_im_provider.py").MattermostProvider, IMProvider)

    async def test_posts_to_the_channel_with_the_instance_token(self, monkeypatch):
        import httpx
        from kirak.notifications.operations.send_im import _send_im
        from kirak.notifications.utils import http as http_utils

        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(201, json={"id": "post-1"})

        real_client = http_utils.http.client
        monkeypatch.setattr(
            http_utils.http, "client",
            lambda **kw: real_client(**{**kw, "transport": httpx.MockTransport(handler)}),
        )
        monkeypatch.setenv("KIRAK_NOTIFICATION_IM_TEAM_CHAT_BOT_TOKEN", "tok")

        module = _load("custom_im_provider.py")
        notifications = self._notifications(
            {"team_chat": {"type": "mattermost", "base_url": "https://chat.example.com/"}}, "team_chat",
        )
        await module.on_kirak_ready(SimpleNamespace(notifications=notifications))
        for provider_set in notifications.provider_sets():
            provider_set.validate()

        result = await _send_im(notifications, "notifications", {"to": "chan1", "text": "hi"})
        assert result["data"]["id"] == "post-1"
        assert str(seen[0].url) == "https://chat.example.com/api/v4/posts"
        assert seen[0].headers["Authorization"] == "Bearer tok"
        assert json.loads(seen[0].content) == {"channel_id": "chan1", "message": "hi"}

    async def test_server_error_raises_im_error(self, monkeypatch):
        import httpx
        from kirak.notifications.operations.send_im import _send_im
        from kirak.notifications.utils import http as http_utils

        real_client = http_utils.http.client
        monkeypatch.setattr(
            http_utils.http, "client",
            lambda **kw: real_client(
                **{**kw, "transport": httpx.MockTransport(lambda r: httpx.Response(403, json={"message": "no access"}))}
            ),
        )
        monkeypatch.setenv("KIRAK_NOTIFICATION_IM_TEAM_CHAT_BOT_TOKEN", "tok")
        module = _load("custom_im_provider.py")
        notifications = self._notifications({"team_chat": {"type": "mattermost", "base_url": "https://c.example.com"}}, "team_chat")
        await module.on_kirak_ready(SimpleNamespace(notifications=notifications))
        with pytest.raises(KirakException) as ei:
            await _send_im(notifications, "notifications", {"to": "chan1", "text": "hi"})
        assert (ei.value.code, ei.value.status_code) == ("IM_ERROR", 502)
        assert "no access" in ei.value.details["reason"]


class TestSchedulerExample:
    def _scheduler(self, providers, default):
        from kirak.scheduler.scheduler import SchedulerModule
        manifest = SchedulerManifest(default_provider=default, providers=providers, poll_interval=0.01)
        return SchedulerModule(db_pool=None, kirak_instance=_instance(scheduler=manifest))

    def test_backend_conforms(self):
        from kirak.scheduler.backends.base import QueueBackend
        assert_provider_conforms(_load("custom_scheduler_backend.py").MemoryQueueBackend, QueueBackend)

    async def test_backend_lifecycle(self):
        module = _load("custom_scheduler_backend.py")
        backend = module.MemoryQueueBackend({"name": "fast"}, SimpleNamespace(config=SimpleNamespace(poll_interval=0.01)))
        await backend.connect()
        low = await backend.enqueue("t", {"n": 1}, run_at=0, priority=0)
        high = await backend.enqueue("t", {"n": 2}, run_at=0, priority=5)
        assert (low, high) == ("fast-1", "fast-2")

        first = await backend.dequeue("default")
        assert first.id == high and first.attempts == 1
        await backend.nack(first.id, "boom", retry_at=0)
        again = await backend.dequeue("default")
        assert again.id == high and again.attempts == 2
        await backend.ack(again.id)
        assert (await backend.dequeue("default")).id == low
        assert await backend.reset_stale() == 1
        assert await backend.dequeue("other-queue") is None

    async def test_secret_looking_payload_is_rejected(self):
        module = _load("custom_scheduler_backend.py")
        backend = module.MemoryQueueBackend({"name": "fast"}, None)
        with pytest.raises(ValueError):
            await backend.enqueue("t", {"password": "x"}, run_at=0)

    async def test_runs_jobs_end_to_end_beside_another_backend(self):
        module = _load("custom_scheduler_backend.py")
        scheduler = self._scheduler({"fast": {"type": "memory"}, "slow": {"type": "memory"}}, "fast")
        done = []

        async def handler(payload):
            done.append(payload["n"])

        scheduler.task("t")(handler)
        module.register(SimpleNamespace(scheduler=scheduler))
        scheduler.provider_sets()[0].validate()

        await scheduler.start()
        try:
            first = await scheduler.enqueue({"task": "t", "payload": {"n": 1}})
            second = await scheduler.enqueue({"task": "t", "payload": {"n": 2}, "provider": "slow"})
            assert (first["data"]["provider"], second["data"]["provider"]) == ("fast", "slow")
            for _ in range(300):
                if len(done) == 2:
                    break
                await asyncio.sleep(0.01)
        finally:
            await scheduler.stop()
        assert sorted(done) == [1, 2]
