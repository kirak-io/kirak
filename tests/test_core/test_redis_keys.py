# SPDX-License-Identifier: Apache-2.0
"""Every Redis key starts with kirak.json redis.key_prefix, and an app claims its
prefix at startup so two apps on a shared Redis never use the same one."""
import json
from types import SimpleNamespace

import pytest

from kirak.core.exceptions import ConfigurationError
from kirak.core.manifest import load_manifest
from kirak.core.utils import redis_keys
from kirak.core.utils.redis_keys import DEFAULT_KEY_PREFIX, claim_key_prefix, redis_key, set_key_prefix


@pytest.fixture
def prefix():
    set_key_prefix("app_1042")
    yield "app_1042"
    set_key_prefix(DEFAULT_KEY_PREFIX)


def _fakeredis():
    fakeredis = pytest.importorskip("fakeredis")
    return fakeredis.FakeAsyncRedis(decode_responses=True)


class TestSetting:
    def test_default(self, tmp_path):
        (tmp_path / "kirak.json").write_text("{}", encoding="utf-8")
        assert load_manifest(tmp_path).redis.key_prefix == "kirak"
        assert redis_key("rl", "login") == "kirak:rl:login"

    @pytest.mark.parametrize("value", ["", "App", "a:b", "a b", "-x", "x" * 49])
    def test_invalid_prefix_is_rejected(self, tmp_path, value):
        (tmp_path / "kirak.json").write_text(json.dumps({"redis": {"key_prefix": value}}), encoding="utf-8")
        with pytest.raises(ValueError, match="key_prefix"):
            load_manifest(tmp_path)


class TestEveryKeyUsesThePrefix:
    def test_scheduler(self, prefix):
        from kirak.scheduler.backends import redis as backend
        assert backend._queue_key("default") == "app_1042:jobs:default"
        assert backend._job_key("j1") == "app_1042:job:j1"
        assert backend._running_key("emails") == "app_1042:running:emails"
        assert backend._cron_lock_key("nightly") == "app_1042:cron:lock:nightly"

    def test_query_cache(self, prefix):
        from kirak.core.utils import query_cache
        assert query_cache._generation_key("posts") == "app_1042:cache:gen:posts"
        assert query_cache._entry_key("posts", 3, "SELECT 1", ()).startswith("app_1042:cache:q:posts:3:")

    async def test_rate_limit(self, prefix, monkeypatch):
        from kirak.core.utils import redis_rate_limit

        seen = {}

        async def _eval(script, numkeys, key, *args):
            seen["key"] = key
            return [5, 0]

        client = SimpleNamespace(eval=_eval)

        async def _client():
            return client

        monkeypatch.setattr(redis_rate_limit, "get_redis_client", _client)
        limiter = redis_rate_limit.RedisRateLimiter(max_requests=10, window_seconds=60)
        await limiter.check("login:ip:1.2.3.4")
        assert seen["key"] == "app_1042:rl:login:ip:1.2.3.4"

    async def test_token_blacklist_and_otp(self, prefix, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from kirak.auth.utils import redis_otp, redis_token_blacklist

        client = _fakeredis()

        async def _client():
            return client

        monkeypatch.setattr(redis_token_blacklist, "get_redis_client", _client)
        monkeypatch.setattr(redis_otp, "get_redis_client", _client)
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        await redis_token_blacklist.RedisTokenBlacklist().add_if_absent("jti-1", later)
        await redis_otp.RedisOtpStore.store("sign_in:-:+15551234567", "hash", "sms", later)
        assert sorted(await client.keys("*")) == ["app_1042:bl:jti-1", "app_1042:otp:sign_in:-:+15551234567"]

    async def test_ai_conversations(self, prefix):
        from kirak.ai.sessions import ConversationStore

        client = _fakeredis()
        store = ConversationStore({"role": "user", "user_id": 1}, redis=client)
        await store.save("c1", [], 60)
        assert await client.keys("*") == ["app_1042:ai:conv:c1"]


class TestClaimKeyPrefix:
    async def test_first_app_claims_the_prefix(self, prefix):
        client = _fakeredis()
        await claim_key_prefix(client, "https://a.example.com")
        assert await client.get("app_1042:owner") == "https://a.example.com"

    async def test_the_same_app_starts_again(self, prefix):
        client = _fakeredis()
        await claim_key_prefix(client, "https://a.example.com")
        await claim_key_prefix(client, "https://a.example.com")

    async def test_another_app_with_the_same_prefix_is_refused(self, prefix):
        client = _fakeredis()
        await claim_key_prefix(client, "https://a.example.com")
        with pytest.raises(ConfigurationError, match="app_1042.*https://a.example.com"):
            await claim_key_prefix(client, "https://b.example.com")

    async def test_another_prefix_is_free(self, prefix):
        client = _fakeredis()
        await claim_key_prefix(client, "https://a.example.com")
        set_key_prefix("app_2000")
        await claim_key_prefix(client, "https://b.example.com")

    async def test_skipped_without_a_base_url(self, prefix):
        client = _fakeredis()
        await claim_key_prefix(client, None)
        assert await client.keys("*") == []

    @pytest.mark.parametrize("owner", ["https://a.example.com", None])
    async def test_a_redis_user_refused_the_prefix_stops_startup(self, prefix, owner):
        """A per-tenant ACL user for another prefix; checked with or without base_url."""
        from redis.exceptions import NoPermissionError

        async def _refuse(*args, **kwargs):
            raise NoPermissionError("No permissions to access a key")

        with pytest.raises(ConfigurationError, match="may not use the key prefix 'app_1042'.*redis.key_prefix"):
            await claim_key_prefix(SimpleNamespace(set=_refuse, get=_refuse), owner)

    async def test_a_redis_error_only_logs(self, prefix, caplog):
        async def _fail(*args, **kwargs):
            raise ConnectionError("down")

        await claim_key_prefix(SimpleNamespace(set=_fail, get=_fail), "https://a.example.com")
        assert "Could not check Redis key prefix" in caplog.text


class TestKirakStartup:
    def _kirak(self, tmp_path, monkeypatch, manifest):
        from fastapi import FastAPI
        from kirak.kirak_instance import Kirak

        monkeypatch.chdir(tmp_path)
        (tmp_path / "models.json").write_text("{}")
        (tmp_path / "kirak.json").write_text(json.dumps(manifest))
        return Kirak(app=FastAPI(), models_path=str(tmp_path / "models.json"))

    def test_kirak_json_prefix_is_applied(self, tmp_path, monkeypatch):
        try:
            self._kirak(tmp_path, monkeypatch, {"redis": {"key_prefix": "app_7"}})
            assert redis_key("rl", "x") == "app_7:rl:x"
        finally:
            set_key_prefix(DEFAULT_KEY_PREFIX)

    async def test_connect_refuses_a_prefix_held_by_another_app(self, tmp_path, monkeypatch):
        from kirak.core.utils import redis_client

        client = _fakeredis()
        await client.set("app_7:owner", "https://other.example.com")

        async def _client():
            return client

        monkeypatch.setenv("KIRAK_REDIS_URL", "redis://shared:6379")
        monkeypatch.setattr(redis_client, "get_redis_client", _client)
        try:
            kirak = self._kirak(tmp_path, monkeypatch, {
                "redis": {"key_prefix": "app_7"}, "base_url": "https://mine.example.com"})
            with pytest.raises(ConfigurationError, match="used by another app"):
                await kirak._claim_redis_key_prefix()
        finally:
            set_key_prefix(DEFAULT_KEY_PREFIX)
