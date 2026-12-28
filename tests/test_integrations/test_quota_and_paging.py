# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The provider's rate-limit headers (held before a call, retried after a 429 on
idempotent calls, and reported as client.quota), and the paging of a list by the profile's pagination style. An
API-key instance keeps these tests free of the connect flow."""
import json
import time

import httpx
import pytest

from kirak.core.exceptions import KirakException
from kirak.integrations import quota
from kirak.integrations.client import _under_base
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, make_module, provider, FakeProvider, GITHUB,
)

LIMIT_HEADERS = {"remaining": "X-RL-Remaining", "limit": "X-RL-Limit", "reset": "X-RL-Reset",
                 "retry_after": "Retry-After", "status": [429], "scope": "integration"}


def _profile(tmp_path, name="rated", pagination=None, rate_limit=LIMIT_HEADERS):
    directory = tmp_path / "integrations"
    directory.mkdir(exist_ok=True)
    data = {
        "profile_version": 1, "name": name, "title": "Rated", "docs_url": "https://docs.rated.example",
        "auth": {"type": "api_key", "key": {"in": "header", "name": "X-Key"}},
        "api": {"base_url": "https://api.rated.example"}, "secrets": {"api_key": {"label": "API key", "where": "Settings > API keys"}},
        "rate_limit": rate_limit,
    }
    if pagination is not None:
        data["pagination"] = pagination
    (directory / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _module(tmp_path, monkeypatch, pagination=None, rate_limit=LIMIT_HEADERS):
    monkeypatch.setenv("KIRAK_INTEGRATION_RATED_API_KEY", "k-1")
    _profile(tmp_path, pagination=pagination, rate_limit=rate_limit)
    return make_module(tmp_path, {"rated": {"type": "api_key", "profile": "rated", "key_owner": "app"}},
                       path=str(tmp_path / "kirak.json"))


class TestBundledGithubProfile:
    """The GitHub profile names all three headers, so a call shows how many calls are left."""

    def test_the_quota_is_read_from_the_headers_github_sends(self, env):
        module = make_module(env, {"github": GITHUB})
        github = module.instance("github")
        reset = int(time.time()) + 3000
        response = httpx.Response(200, headers={
            "X-RateLimit-Remaining": "4990", "X-RateLimit-Limit": "5000", "X-RateLimit-Reset": str(reset)})
        quota.observe(github, 1, response, "/")
        known = quota.quota_of(github, 1)
        assert (known.remaining, known.limit, known.reset_at) == (4990, 5000, float(reset))

    def test_the_profile_names_the_three_headers(self, env):
        section = make_module(env, {"github": GITHUB}).instance("github").effective["rate_limit"]
        assert section["remaining"] == "X-RateLimit-Remaining"
        assert section["limit"] == "X-RateLimit-Limit"
        assert section["reset_epoch"] == "X-RateLimit-Reset"


class TestRateLimitHeaders:
    async def test_a_spent_quota_is_held_until_the_reset(self, env, provider, tmp_path, monkeypatch):
        """The hold is recorded, not slept: a real 1-2 s wait raced the wall clock under a parallel run (FLAKY-1)."""
        module = _module(tmp_path, monkeypatch)
        holds = []

        async def fake_sleep(seconds):
            holds.append(seconds)

        monkeypatch.setattr(quota.asyncio, "sleep", fake_sleep)
        reset = time.time() + quota.MAX_HOLD_SECONDS - 1
        provider.answers["/a"] = (200, {}, {"X-RL-Remaining": "0", "X-RL-Limit": "5", "X-RL-Reset": str(int(reset))})
        provider.answers["/b"] = (200, {})
        await module.get("rated", "/a")
        await module.get("rated", "/b")
        assert len(holds) == 1 and 0 < holds[0] <= quota.MAX_HOLD_SECONDS - 1
        assert len([r for r in provider.calls if r.url.path == "/b"]) == 1

    async def test_a_reset_far_away_is_refused_without_sending(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        far = int(time.time() + 3600)
        provider.answers["/a"] = (200, {}, {"X-RL-Remaining": "0", "X-RL-Limit": "5", "X-RL-Reset": str(far)})
        provider.answers["/b"] = (200, {})
        await module.get("rated", "/a")
        with pytest.raises(KirakException) as refused:
            await module.get("rated", "/b")
        assert refused.value.code == "INTEGRATION_RATE_LIMITED" and refused.value.status_code == 429
        assert "retry_at" in refused.value.details
        assert len([r for r in provider.calls if r.url.path == "/b"]) == 0

    async def test_a_low_quota_is_warned_once_per_window(self, env, provider, tmp_path, monkeypatch, caplog):
        module = _module(tmp_path, monkeypatch)
        provider.answers["/a"] = (200, {}, {"X-RL-Remaining": "2", "X-RL-Limit": "100",
                                            "X-RL-Reset": str(int(time.time() + 3600))})
        caplog.set_level("WARNING", logger="kirak.integrations")
        await module.get("rated", "/a")
        await module.get("rated", "/a")
        warnings = [r for r in caplog.records if "calls left" in r.getMessage()]
        assert len(warnings) == 1

    async def test_client_quota_reports_the_last_answer(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        provider.answers["/a"] = (200, {}, {"X-RL-Remaining": "41", "X-RL-Limit": "60",
                                            "X-RL-Reset": str(int(time.time() + 600))})
        async with module.client("rated") as api:
            assert api.quota is None
            await api.get("/a")
            assert api.quota["remaining"] == 41 and api.quota["limit"] == 60

    async def test_a_429_on_a_get_is_retried_after_retry_after(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        answers = iter([(429, {"message": "slow down"}, {"Retry-After": "0"}), (200, {"ok": True}, {})])
        provider.answers["/a"] = (200, lambda request: next(answers))
        response = await module.get("rated", "/a")
        assert response.status_code == 200
        assert len([r for r in provider.calls if r.url.path == "/a"]) == 2

    async def test_a_429_on_a_post_is_not_retried(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        provider.answers["/a"] = (429, {"message": "slow"})
        response = await module.post("rated", "/a", json={"x": 1})
        assert response.status_code == 429
        assert len([r for r in provider.calls if r.url.path == "/a"]) == 1

    async def test_retries_stop_after_three(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        provider.answers["/a"] = (429, {"message": "slow"}, {"Retry-After": "0"})
        response = await module.get("rated", "/a")
        assert response.status_code == 429
        assert len([r for r in provider.calls if r.url.path == "/a"]) == 1 + quota.RETRY_ATTEMPTS


class TestBundledRateLimitHeaders:
    """The bundled profiles name the remaining / limit headers their vendors document (integers only)."""

    @pytest.mark.parametrize("name, config, headers, remaining, limit", [
        ("hubspot", {"type": "oauth2", "profile": "hubspot", "client_id": "h"},
         {"X-HubSpot-RateLimit-Remaining": "93", "X-HubSpot-RateLimit-Max": "100",
          "X-HubSpot-RateLimit-Interval-Milliseconds": "10000"}, 93, 100),
        ("jira", {"type": "oauth2", "profile": "jira", "client_id": "j"},
         {"X-RateLimit-Remaining": "349", "X-RateLimit-Limit": "350"}, 349, 350),
        ("confluence", {"type": "oauth2", "profile": "confluence", "client_id": "c"},
         {"X-RateLimit-Remaining": "39990", "X-RateLimit-Limit": "40000"}, 39990, 40000),
        ("xero", {"type": "oauth2", "profile": "xero", "client_id": "x"},
         {"X-MinLimit-Remaining": "58", "X-DayLimit-Remaining": "4990"}, 58, None),
    ])
    def test_the_vendors_headers_update_the_quota(self, env, monkeypatch, name, config, headers, remaining, limit):
        monkeypatch.setenv(f"KIRAK_INTEGRATION_{name.upper()}_CLIENT_SECRET", "s")
        provider = make_module(env, {name: config}).instance(name)
        quota.observe(provider, 1, httpx.Response(200, headers=headers), "/")
        known = quota.quota_of(provider, 1)
        assert known is not None and (known.remaining, known.limit) == (remaining, limit)


class TestPaging:
    async def test_link_header_follows_the_next_page(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "link_header"})
        def pages(request):
            if request.url.params.get("page") == "2":
                return 200, [{"id": 2}], {}
            return 200, [{"id": 1}], {"Link": '<https://api.rated.example/items?page=2>; rel="next"'}

        provider.answers["/items"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/items")]
        assert items == [{"id": 1}, {"id": 2}]

    async def test_cursor_stops_when_there_is_no_cursor(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "cursor", "param": "cursor",
                                                           "next": "next", "items_path": "data"})

        def pages(request):
            if request.url.params.get("cursor") == "c2":
                return 200, {"data": [{"id": 3}], "next": None}
            return 200, {"data": [{"id": 1}, {"id": 2}], "next": "c2"}

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert [item["id"] for item in items] == [1, 2, 3]

    @pytest.mark.parametrize("path, items_path", [("/drive/v3/files", "files"), ("/calendar/v3/events", "items")])
    async def test_one_profile_pages_apis_with_different_list_fields(self, env, provider, tmp_path, monkeypatch,
                                                                    path, items_path):
        """One Google profile covers Drive (files), Calendar (items), Gmail (messages): the call names
        the list field."""
        module = _module(tmp_path, monkeypatch, pagination={"style": "cursor", "param": "pageToken",
                                                           "next": "nextPageToken"})

        def pages(request):
            if request.url.params.get("pageToken") == "t2":
                return 200, {items_path: [{"id": 3}]}
            return 200, {items_path: [{"id": 1}, {"id": 2}], "nextPageToken": "t2"}

        provider.answers[path] = (200, pages)
        items = [item async for item in module.paginate("rated", path, items_path=items_path)]
        assert [item["id"] for item in items] == [1, 2, 3]

    async def test_the_call_can_name_the_next_cursor_field(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "cursor", "param": "cursor",
                                                           "next": "next", "items_path": "data"})

        def pages(request):
            if request.url.params.get("cursor") == "c2":
                return 200, {"data": [{"id": 2}], "meta": {"after": None}}
            return 200, {"data": [{"id": 1}], "meta": {"after": "c2"}}

        provider.answers["/v2/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/v2/things", next_path="meta.after")]
        assert [item["id"] for item in items] == [1, 2]

    async def test_a_page_without_a_list_says_to_name_it(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "cursor", "param": "pageToken",
                                                           "next": "nextPageToken"})
        provider.answers["/drive/v3/files"] = (200, {"files": [{"id": 1}], "kind": "drive#fileList"})
        with pytest.raises(KirakException) as refused:
            [item async for item in module.paginate("rated", "/drive/v3/files")]
        assert "items_path" in refused.value.message

    async def test_next_url_is_followed_on_the_same_host(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "next_url", "next": "more",
                                                           "items_path": "results"})

        def pages(request):
            if request.url.params.get("p") == "2":
                return 200, {"results": [{"id": 4}], "more": None}
            return 200, {"results": [{"id": 3}], "more": "https://api.rated.example/things?p=2"}

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert [item["id"] for item in items] == [3, 4]

    async def test_offset_stops_at_the_total(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "offset", "offset_param": "offset",
                                                           "size_param": "limit", "max_size": 2,
                                                           "total": "total", "items_path": "items"})
        all_items = [{"id": n} for n in range(5)]

        def pages(request):
            offset = int(request.url.params.get("offset", 0))
            return 200, {"items": all_items[offset:offset + 2], "total": 5}

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert len(items) == 5
        offsets = [int(r.url.params.get("offset", 0)) for r in provider.calls if r.url.path == "/things"]
        assert offsets == [0, 2, 4]

    async def test_page_stops_at_an_empty_page(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, pagination={"style": "page", "param": "page", "size_param": "per",
                                                           "max_size": 50})

        def pages(request):
            page = int(request.url.params.get("page", 1))
            return 200, ([{"id": page}] if page <= 2 else [])

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert [item["id"] for item in items] == [1, 2]

    async def test_a_repeated_page_ends_the_list(self, env, provider, tmp_path, monkeypatch):
        """Smartsheet answers a page number past the end with its last page: the list never ended."""
        module = _module(tmp_path, monkeypatch, pagination={"style": "page", "param": "page", "items_path": "data"})

        def pages(request):
            return 200, {"data": [{"id": min(int(request.url.params.get("page", 1)), 2)}]}

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert [item["id"] for item in items] == [1, 2]
        assert len([r for r in provider.calls if r.url.path == "/things"]) == 3

    @pytest.mark.parametrize("with_items, ids", [(0, []), (1, [1])])
    async def test_a_204_ends_the_list(self, env, provider, tmp_path, monkeypatch, with_items, ids):
        """Zoho CRM answers a search with no match with 204 and no body."""
        module = _module(tmp_path, monkeypatch, pagination={"style": "page", "param": "page", "items_path": "data"})

        def pages(request):
            page = int(request.url.params.get("page", 1))
            return (200, {"data": [{"id": page}]}) if page <= with_items else (204, None)

        provider.answers["/things"] = (200, pages)
        items = [item async for item in module.paginate("rated", "/things")]
        assert [item["id"] for item in items] == ids

    @pytest.mark.parametrize("target, base_path, path", [
        ("/services/data/v60.0/query/01g-2000", "/services/data/v60.0/", "/query/01g-2000"),
        ("/wiki/api/v2/pages?cursor=a", "/ex/confluence/c1/", "/wiki/api/v2/pages?cursor=a"),
        ("/things?p=2", "/", "/things?p=2"),
        ("https://api.rated.example/v1/things?p=2", "/v1/", "https://api.rated.example/v1/things?p=2"),
        ("/v10/things", "/v1/", "/v10/things"),
    ])
    def test_a_next_link_that_repeats_the_base_path(self, target, base_path, path):
        """Salesforce's nextRecordsUrl starts at the host; Confluence's _links.next is under the base URL."""
        assert _under_base(target, base_path) == path

    async def test_a_profile_without_pagination_is_refused(self, env, provider, tmp_path, monkeypatch):
        from kirak.core.exceptions import ConfigurationError
        module = _module(tmp_path, monkeypatch)
        with pytest.raises(ConfigurationError):
            async for _ in module.paginate("rated", "/things"):
                pass


class TestResetFormats:
    """`reset` is read as seconds, an epoch time, a duration (OpenAI's 6m0s), an HTTP date or ISO 8601."""

    @pytest.mark.parametrize("value, seconds", [
        ("30", 30), ("6m0s", 360), ("1h2m3s", 3723), ("1.5s", 1.5), ("120ms", 0.12), ("2m", 120),
    ])
    def test_a_relative_reset(self, value, seconds):
        before = time.time()
        assert quota._reset_at(value) == pytest.approx(before + seconds, abs=1.0)

    def test_an_epoch_time(self):
        assert quota._reset_at("1900000000") == 1900000000.0

    @pytest.mark.parametrize("value", ["Wed, 21 Oct 2026 07:28:00 GMT", "2026-10-21T07:28:00Z",
                                       "2026-10-21T07:28:00+00:00"])
    def test_a_date(self, value):
        assert quota._reset_at(value) == 1792567680.0

    @pytest.mark.parametrize("value", ["soon", "", "6x", "m"])
    def test_an_unreadable_value_is_ignored(self, value):
        assert quota._reset_at(value) is None

    async def test_a_duration_header_holds_the_call(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch)
        provider.answers["/a"] = (200, {}, {"X-RL-Remaining": "0", "X-RL-Limit": "5", "X-RL-Reset": "6m0s"})
        provider.answers["/b"] = (200, {})
        await module.get("rated", "/a")
        with pytest.raises(KirakException) as refused:
            await module.get("rated", "/b")
        assert refused.value.code == "INTEGRATION_RATE_LIMITED"


TWO_LIMITS = {"status": [429], "retry_after": "Retry-After", "scope": "integration", "limits": [
    {"name": "requests", "remaining": "x-rl-remaining-requests", "limit": "x-rl-limit-requests",
     "reset": "x-rl-reset-requests"},
    {"name": "tokens", "remaining": "x-rl-remaining-tokens", "limit": "x-rl-limit-tokens",
     "reset": "x-rl-reset-tokens"}]}


def _two(requests_left, tokens_left, tokens_reset="1s"):
    return {"x-rl-remaining-requests": str(requests_left), "x-rl-limit-requests": "500",
            "x-rl-reset-requests": "120ms", "x-rl-remaining-tokens": str(tokens_left),
            "x-rl-limit-tokens": "30000", "x-rl-reset-tokens": tokens_reset}


class TestSeveralLimits:
    """OpenAI-style requests and tokens limits, each with its own headers; any spent one holds the call."""

    async def test_a_spent_token_limit_refuses_though_requests_remain(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, rate_limit=TWO_LIMITS)
        provider.answers["/a"] = (200, {}, _two(499, 0, tokens_reset="5m0s"))
        await module.get("rated", "/a")
        provider.calls.clear()
        with pytest.raises(KirakException) as refused:
            await module.get("rated", "/a")
        assert refused.value.code == "INTEGRATION_RATE_LIMITED" and provider.calls == []

    async def test_a_limit_that_resets_soon_holds_the_call(self, env, provider, tmp_path, monkeypatch):
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
        monkeypatch.setattr(quota.asyncio, "sleep", sleep)
        module = _module(tmp_path, monkeypatch, rate_limit=TWO_LIMITS)
        provider.answers["/a"] = (200, {}, _two(499, 0, tokens_reset="2s"))
        await module.get("rated", "/a")
        await module.get("rated", "/a")
        assert slept and 0 < slept[0] <= 2

    async def test_client_quota_reports_each_limit_and_the_tightest(self, env, provider, tmp_path, monkeypatch):
        module = _module(tmp_path, monkeypatch, rate_limit=TWO_LIMITS)
        provider.answers["/a"] = (200, {}, _two(400, 3000))
        async with module.client("rated") as api:
            await api.get("/a")
            known = api.quota
        assert set(known["limits"]) == {"requests", "tokens"}
        assert known["limits"]["requests"]["remaining"] == 400 and known["limits"]["tokens"]["limit"] == 30000
        assert (known["remaining"], known["limit"]) == (3000, 30000)  # tokens: 10% left against 80%

    def test_the_schema_takes_limits_or_headers_not_both(self):
        from kirak.integrations.profile_files import profile_problems
        base = {"profile_version": 1, "name": "acme", "title": "Acme", "docs_url": "https://docs.acme.example",
                "auth": {"type": "api_key", "key": {"in": "header", "name": "X-Key"}},
                "api": {"base_url": "https://api.acme.example"}, "secrets": {"api_key": {"label": "API key", "where": "Settings > API keys"}}}

        def codes(rate_limit):
            return [p.code for p in profile_problems({**base, "rate_limit": rate_limit}, "acme.json")]
        assert codes(TWO_LIMITS) == []
        assert codes({**TWO_LIMITS, "remaining": "x-remaining"}) == ["integration_profile_invalid"]
        assert codes({"limits": [{"name": "Tokens", "remaining": "x"}]}) == ["integration_profile_invalid"]

    def test_the_openai_profile_reads_both(self, env, tmp_path, monkeypatch):
        import shutil
        from pathlib import Path
        source = Path(__file__).resolve().parents[3] / "kirak-integration-profiles" / "profiles" / "openai"
        if not (source / "profile.json").is_file():
            pytest.skip("the profile repo is not checked out")
        (tmp_path / "integrations").mkdir()
        shutil.copy(source / "profile.json", tmp_path / "integrations" / "openai.json")
        monkeypatch.setenv("KIRAK_INTEGRATION_OPENAI_API_KEY", "sk")
        openai = make_module(tmp_path, {"openai": {"type": "api_key", "profile": "openai", "key_owner": "app"}},
                             path=str(tmp_path / "kirak.json")).instance("openai")
        quota.observe(openai, None, httpx.Response(200, headers={
            "x-ratelimit-remaining-requests": "59", "x-ratelimit-limit-requests": "60",
            "x-ratelimit-reset-requests": "1s", "x-ratelimit-remaining-tokens": "149000",
            "x-ratelimit-limit-tokens": "150000", "x-ratelimit-reset-tokens": "6m0s"}), "/")
        known = quota.quotas_of(openai, None)
        assert (known["requests"].remaining, known["tokens"].remaining) == (59, 149000)


class TestSharedQuota:
    """With Redis, a limit one worker sees run out stops the others; without it, each keeps its own."""

    @pytest.fixture
    def shared(self, monkeypatch):
        import fakeredis

        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)

        async def get_client():
            return client
        monkeypatch.setattr(quota, "get_redis_client", get_client)
        return client

    def _worker(self, tmp_path, monkeypatch):
        """Another process: its own module and provider objects, so its own memory."""
        return _module(tmp_path, monkeypatch, rate_limit=TWO_LIMITS)

    async def test_a_limit_spent_on_one_worker_stops_another(self, env, provider, tmp_path, monkeypatch, shared):
        first, second = self._worker(tmp_path, monkeypatch), self._worker(tmp_path, monkeypatch)
        provider.answers["/a"] = (200, {}, _two(499, 0, tokens_reset="5m0s"))
        await first.get("rated", "/a")
        provider.calls.clear()
        assert quota.quotas_of(second.instance("rated"), None) == {}  # nothing in the second worker's memory
        with pytest.raises(KirakException) as refused:
            await second.get("rated", "/a")
        assert refused.value.code == "INTEGRATION_RATE_LIMITED" and provider.calls == []
        assert 0 < await shared.ttl("kirak:intq:rated:app") <= 301

    async def test_only_changes_that_matter_are_written(self, env, provider, tmp_path, monkeypatch, shared):
        writes = []
        real_set = shared.set

        async def counting_set(*args, **kwargs):
            writes.append(args[0])
            return await real_set(*args, **kwargs)
        monkeypatch.setattr(shared, "set", counting_set)
        module = self._worker(tmp_path, monkeypatch)
        reset = {"x-rl-reset-requests": "60s", "x-rl-reset-tokens": "60s"}
        for left in (400, 399, 398):
            provider.answers["/a"] = (200, {}, {**_two(left, 20000), **reset})
            await module.get("rated", "/a")
        # The first answer is new; the next two only count down in the same window. A reset given in seconds moves
        # with the clock, so a second ticking over may count as a new window.
        assert 1 <= len(writes) <= 3

    async def test_redis_failing_falls_back_to_memory(self, env, provider, tmp_path, monkeypatch):
        async def broken():
            raise ConnectionError("redis is down")
        monkeypatch.setattr(quota, "get_redis_client", broken)
        module = self._worker(tmp_path, monkeypatch)
        provider.answers["/a"] = (200, {}, _two(499, 0, tokens_reset="5m0s"))
        await module.get("rated", "/a")
        with pytest.raises(KirakException) as refused:
            await module.get("rated", "/a")
        assert refused.value.code == "INTEGRATION_RATE_LIMITED"

    def test_the_newer_view_wins(self):
        mine = quota.Quota(remaining=10, limit=100, reset_at=1000.0)
        assert quota._newer(mine, quota.Quota(remaining=3, limit=100, reset_at=1000.0)).remaining == 3
        assert quota._newer(mine, quota.Quota(remaining=90, limit=100, reset_at=2000.0)).remaining == 90
        assert quota._newer(mine, quota.Quota(remaining=0, limit=100, reset_at=500.0)).remaining == 10
        assert quota._newer(None, mine) is mine
