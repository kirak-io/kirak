# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A user's own API key is checked, sealed and used, and it never appears in a
response, a listing, or an audit record. The app's own key comes from the environment (tested in test_client_refresh)."""
import pytest

from kirak.core.context import reset_user_context, set_user_context
from kirak.core.exceptions import KirakException
from kirak.integrations import store
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, provider, make_module, GITHUB,
)

KEY = "sk-live-1234567890abcdef"
WEATHER = {"type": "api_key", "base_url": "https://api.weather.example", "key_owner": "user",
           "auth": {"in": "header", "name": "Authorization", "prefix": "Bearer "},
           "verify": {"method": "GET", "path": "/me"}}


@pytest.fixture
def user():
    token = set_user_context({"user_id": 7, "role": "user"})
    yield 7
    reset_user_context(token)


class TestSaveKey:
    async def test_a_valid_key_is_saved_sealed_and_labelled_by_its_end(self, env, provider, user):
        module = make_module(env, {"weather": WEATHER})
        provider.answers["/me"] = (200, {"id": "u"})
        result = await module.save_key({"integration": "weather", "api_key": KEY})
        assert result["data"]["status"] == "saved" and result["data"]["account_label"] == "...cdef"
        row = module._kirak.rows("integration_connections")[0]
        assert row["credentials"].startswith("v3:") and KEY not in row["credentials"]
        assert store.read_credentials(row) == {"api_key": KEY}
        assert row["scopes"] is None and row["status"] == "active"

    async def test_the_key_is_not_in_any_listing_or_result(self, env, provider, user):
        import json
        module = make_module(env, {"weather": WEATHER})
        provider.answers["/me"] = (200, {})
        saved = await module.save_key({"integration": "weather", "api_key": KEY, "label": "work"})
        listed = await module.list_connections({})
        integrations = await module.list_integrations({})
        assert KEY not in json.dumps([saved, listed, integrations])
        assert listed["data"]["connections"][0]["account_label"] == "work"
        assert integrations["data"]["integrations"][0]["connected"] is True

    async def test_saving_again_replaces_the_key(self, env, provider, user):
        module = make_module(env, {"weather": WEATHER})
        provider.answers["/me"] = (200, {})
        await module.save_key({"integration": "weather", "api_key": KEY})
        again = await module.save_key({"integration": "weather", "api_key": "sk-live-other-9999"})
        assert again["data"]["status"] == "replaced"
        rows = module._kirak.rows("integration_connections")
        assert len(rows) == 1 and rows[0]["version"] == 2
        assert store.read_credentials(rows[0]) == {"api_key": "sk-live-other-9999"}

    async def test_a_key_the_provider_refuses_is_not_saved(self, env, provider, user):
        module = make_module(env, {"weather": WEATHER})
        provider.answers["/me"] = (401, {"message": "bad key"})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "weather", "api_key": KEY})
        assert refused.value.code == "INTEGRATION_KEY_INVALID" and refused.value.status_code == 422
        assert module._kirak.rows("integration_connections") == []

    async def test_a_provider_outage_during_the_check_saves_nothing(self, env, provider, user):
        module = make_module(env, {"weather": WEATHER})
        provider.answers["/me"] = (503, {})
        with pytest.raises(KirakException) as failed:
            await module.save_key({"integration": "weather", "api_key": KEY})
        assert failed.value.code == "INTEGRATION_PROVIDER_UNAVAILABLE"
        assert module._kirak.rows("integration_connections") == []

    @pytest.mark.parametrize("key", ["", "   ", "x" * 513])
    async def test_a_key_of_the_wrong_form_is_refused(self, env, provider, user, key):
        module = make_module(env, {"weather": WEATHER})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "weather", "api_key": key})
        assert refused.value.code == "INTEGRATION_KEY_INVALID"

    async def test_an_app_owned_instance_takes_no_user_key(self, env, provider, user, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_WEATHER_API_KEY", "app")
        module = make_module(env, {"weather": {**WEATHER, "key_owner": "app"}})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "weather", "api_key": KEY})
        assert refused.value.code == "INTEGRATION_NOT_USER_KEY"
        assert "takes the app's own key" in refused.value.message

    async def test_an_oauth_instance_says_to_connect_it_instead(self, env, provider, user):
        """Users do not save a key for an OAuth instance; they connect it."""
        module = make_module(env, {"github": GITHUB})
        with pytest.raises(KirakException) as refused:
            await module.save_key({"integration": "github", "api_key": KEY})
        assert (refused.value.code, refused.value.status_code) == ("INTEGRATION_NOT_USER_KEY", 400)
        assert "oauth2 integration" in refused.value.message and "connect it instead" in refused.value.message
        assert "app's own key" not in refused.value.message

    async def test_the_saved_key_is_used_by_the_users_calls(self, env, provider, user):
        module = make_module(env, {"weather": {**WEATHER, "verify": {}}})
        await module.save_key({"integration": "weather", "api_key": KEY})
        provider.answers["/forecast"] = (200, {"temp": 3})
        assert (await module.get("weather", "/forecast")).json() == {"temp": 3}
        sent = next(r for r in provider.calls if r.url.path == "/forecast")
        assert sent.headers["authorization"] == f"Bearer {KEY}"

    async def test_the_proxy_serves_a_users_own_key(self, env, provider, user):
        """The proxy refuses only app-owned keys; a user's own key reaches only their own account."""
        module = make_module(env, {"weather": {**WEATHER, "verify": {}}})
        await module.save_key({"integration": "weather", "api_key": KEY})
        provider.answers["/forecast"] = (200, {"temp": 4})
        result = await module.proxy("get", {"integration": "weather", "path": "/forecast", "query": {}, "body": None})
        assert result["data"]["status"] == 200 and result["data"]["body"] == {"temp": 4}

    async def test_disconnecting_a_key_is_audited_as_a_removal(self, env, provider, user, monkeypatch):
        events = []
        monkeypatch.setattr("kirak.integrations.operations.connections.emit_audit_event",
                            lambda event, **kwargs: events.append(event))
        module = make_module(env, {"weather": {**WEATHER, "verify": {}}})
        await module.save_key({"integration": "weather", "api_key": KEY})
        row_id = module._kirak.rows("integration_connections")[0]["id"]
        await module.disconnect({"integration": "weather", "connection_id": row_id})
        assert events == ["integrations.key_removed"]
