# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Odoo and three more Zoho apps from the profile repo, run through the module against a fake provider that
answers with the shapes in the vendor's docs: an API key on a self-hosted host with a database header and POSTed
JSON-2 calls (Odoo), organizations and portals as sites (Zoho Books, Zoho Projects), a per-data-center API host
pinned per instance (Zoho Projects), and an account id read after the token and put in the base URL (Zoho Mail).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import json
import os
from pathlib import Path

import pytest

from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import TOKEN, _form, _module, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["odoo", "zoho-books", "zoho-projects", "zoho-mail"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

ODOO_SETTINGS = {"host": "acme.odoo.com", "database": "acme"}


async def _zoho_connect(module, provider, name, server="https://accounts.zoho.eu", location="eu"):
    """Zoho's callback names the user's data center (accounts-server); the code is exchanged there."""
    opened = await open_link(module, await start(module, name=name), name=name)
    result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"], name=name,
                          callback={"accounts-server": server, "location": location})
    return opened, result


class TestOdoo:
    def _module(self, env, monkeypatch, key_owner="user"):
        return _module(env, monkeypatch, "odoo", {"key_owner": key_owner, "settings": ODOO_SETTINGS},
                       profile_type="api_key")

    async def test_a_user_key_is_checked_with_a_json2_call(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/json/2/res.partner/search_read"] = (200, [])
        saved = await module.save_key({"integration": "odoo", "api_key": "6578616d706c65"})
        assert saved["data"]["status"] == "saved", saved
        verify = _sent(provider, "/json/2/res.partner/search_read")
        assert verify.method == "POST" and verify.url.host == "acme.odoo.com"
        assert verify.headers["authorization"] == "bearer 6578616d706c65"
        assert json.loads(verify.content) == {"domain": [["id", "=", 0]], "fields": ["name"]}

    async def test_the_key_check_names_the_database(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/json/2/res.partner/search_read"] = (200, [])
        await module.save_key({"integration": "odoo", "api_key": "6578616d706c65"})
        assert _sent(provider, "/json/2/res.partner/search_read").headers["x-odoo-database"] == "acme"

    async def test_an_invalid_key_is_refused(self, env, provider, user_context, monkeypatch):
        module = self._module(env, monkeypatch)
        provider.answers["/json/2/res.partner/search_read"] = (401, {
            "name": "werkzeug.exceptions.Unauthorized", "message": "Invalid apikey",
            "arguments": ["Invalid apikey", 401], "context": {}, "debug": "..."})
        with pytest.raises(Exception):
            await module.save_key({"integration": "odoo", "api_key": "expired-key"})

    async def test_an_app_key_calls_a_model_method(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_ODOO_API_KEY", "app-key")
        module = self._module(env, monkeypatch, key_owner="app")
        provider.answers["/json/2/sale.order/search_count"] = (200, 7)
        response = await module.post("odoo", "/sale.order/search_count", json={"domain": []})
        assert response.json() == 7
        call = _sent(provider, "/json/2/sale.order/search_count")
        assert call.headers["authorization"] == "bearer app-key" and call.headers["x-odoo-database"] == "acme"

    async def test_search_read_pages_with_offset_and_limit_in_the_body(self, env, provider, user_context,
                                                                        monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_ODOO_API_KEY", "app-key")
        module = self._module(env, monkeypatch, key_owner="app")

        def partners(request):
            body = json.loads(request.content)
            start_at = body.get("offset", 0)
            rows = [{"id": i, "name": f"p{i}"} for i in range(1, 6)][start_at:start_at + body["limit"]]
            return (200, rows)

        provider.answers["/json/2/res.partner/search_read"] = (200, partners)
        ids = [p["id"] async for p in module.paginate("odoo", "/res.partner/search_read",
                                                      body={"domain": [], "fields": ["name"], "limit": 2})]
        assert ids == [1, 2, 3, 4, 5]
        bodies = [json.loads(r.content) for r in provider.calls if r.url.path.endswith("search_read")]
        # A short page is not the end: the next offset follows the items received, and an empty page ends it.
        assert [b["offset"] for b in bodies] == [0, 2, 4, 5]


class TestZohoBooks:
    ORGS = {"code": 0, "message": "success", "organizations": [
        {"organization_id": "10229182", "name": "Zillium Inc", "is_default_org": False},
        {"organization_id": "10234695", "name": "Zillium EU", "is_default_org": True},
    ]}
    ME = {"code": 0, "message": "success", "user": {
        "user_id": "982000000554041", "name": "John Smith",
        "email_ids": [{"email": "johndavid@zilliuminc.com", "is_selected": True}]}}

    async def _connected(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoho-books")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.eu"})
        provider.answers["/books/v3/organizations"] = (200, self.ORGS)
        provider.answers["/books/v3/users/me"] = (200, self.ME)
        opened, result = await _zoho_connect(module, provider, "zoho-books")
        assert result["status"] == "connected", json.dumps(result, default=str)
        return module, opened

    async def test_the_organizations_are_the_sites_and_the_default_is_active(self, env, provider, user_context,
                                                                               monkeypatch):
        module, opened = await self._connected(env, provider, user_context, monkeypatch)
        assert query(opened["authorize_url"], "scope") == "ZohoBooks.settings.READ,ZohoBooks.contacts.READ"
        assert _sent(provider, "/oauth/v2/token").url.host == "accounts.zoho.eu"
        lookup = _sent(provider, "/books/v3/organizations")
        assert lookup.url.host == "www.zohoapis.eu" and lookup.headers["authorization"] == "Zoho-oauthtoken at-1"
        connection = (await module.connections("zoho-books", user_id=7))[0]
        assert connection["site"] == "10234695"
        assert {s["id"] for s in connection["sites"]} == {"10229182", "10234695"}

    async def test_who_connected_is_read_in_the_active_organization(self, env, provider, user_context,
                                                                      monkeypatch):
        module, _ = await self._connected(env, provider, user_context, monkeypatch)
        me = _sent(provider, "/books/v3/users/me")
        assert me.url.host == "www.zohoapis.eu" and me.url.params["organization_id"] == "10234695"
        row = _row(module)
        assert row["account_id"] == "982000000554041" and row["account_label"] == "John Smith"

    async def test_a_call_passes_the_active_organization(self, env, provider, user_context, monkeypatch):
        """api.default_params adds organization_id to every call; no caller code needed."""
        module, _ = await self._connected(env, provider, user_context, monkeypatch)
        provider.answers["/books/v3/contacts"] = (200, {"code": 0, "contacts": []})
        await module.get("zoho-books", "/contacts")
        call = _sent(provider, "/books/v3/contacts")
        assert call.url.host == "www.zohoapis.eu" and call.url.params["organization_id"] == "10234695"

    async def test_a_call_may_still_name_another_organization(self, env, provider, user_context, monkeypatch):
        """A request's own organization_id wins over the active site's default."""
        module, _ = await self._connected(env, provider, user_context, monkeypatch)
        provider.answers["/books/v3/contacts"] = (200, {"code": 0, "contacts": []})
        await module.get("zoho-books", "/contacts", params={"organization_id": "10229182"})
        call = _sent(provider, "/books/v3/contacts")
        assert call.url.params["organization_id"] == "10229182"

    async def test_lists_page_until_has_more_page_is_false(self, env, provider, user_context, monkeypatch):
        module, _ = await self._connected(env, provider, user_context, monkeypatch)

        def contacts(request):
            page = int(request.url.params.get("page", 1))
            return (200, {"code": 0, "contacts": [{"contact_id": str(page)}],
                          "page_context": {"page": page, "per_page": 1, "has_more_page": page < 3}})

        provider.answers["/books/v3/contacts"] = (200, contacts)
        ids = [c["contact_id"] async for c in module.paginate("zoho-books", "/contacts", items_path="contacts")]
        assert ids == ["1", "2", "3"]
        assert all(r.url.params["organization_id"] == "10234695"
                   for r in provider.calls if r.url.path == "/books/v3/contacts")


class TestZohoProjects:
    PORTALS = {"portals": [
        {"id": "26828068", "name": "zylkerportal", "is_default_portal": True},
        {"id": "26828099", "name": "other", "is_default_portal": False},
    ]}

    async def _connected(self, env, provider, user_context, monkeypatch):
        """The Projects host comes from the callback's location (eu here), mapped by the profile --
        no settings.api_host is configured."""
        module = _module(env, monkeypatch, "zoho-projects")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.eu"})
        provider.answers["/api/v3.1/portals"] = (200, self.PORTALS)
        opened, result = await _zoho_connect(module, provider, "zoho-projects")
        assert result["status"] == "connected", json.dumps(result, default=str)
        return module

    async def test_a_different_data_center_maps_to_its_own_host(self, env, provider, user_context, monkeypatch):
        """connection.api_host's map, not a pinned setting, decides the host."""
        module = _module(env, monkeypatch, "zoho-projects")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://api.zoho.com.au"})
        provider.answers["/api/v3.1/portals"] = (200, self.PORTALS)
        opened, result = await _zoho_connect(module, provider, "zoho-projects", server="https://accounts.zoho.com.au",
                                             location="au")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert _sent(provider, "/api/v3.1/portals").url.host == "projects.zoho.com.au"

    async def test_an_unmapped_data_center_fails_the_connect(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoho-projects")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.com"})
        opened, result = await _zoho_connect(module, provider, "zoho-projects", server="https://accounts.zoho.com",
                                             location="ae")
        assert result["status"] is None and result["error"] == "INTEGRATION_PROVIDER_ERROR"

    async def test_calls_go_to_the_active_portal_with_a_bearer_token(self, env, provider, user_context,
                                                                      monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)
        assert _sent(provider, "/api/v3.1/portals").url.host == "projects.zoho.eu"
        provider.answers["/api/v3/portal/26828068/projects"] = (200, {"projects": []})
        await module.get("zoho-projects", "/projects")
        call = _sent(provider, "/api/v3/portal/26828068/projects")
        assert call.url.host == "projects.zoho.eu" and call.headers["authorization"] == "Bearer at-1"
        row = _row(module)
        await module.set_site({"integration": "zoho-projects", "connection_id": row["id"], "site": "26828099"})
        provider.answers["/api/v3/portal/26828099/projects"] = (200, {"projects": []})
        await module.get("zoho-projects", "/projects")
        assert _sent(provider, "/api/v3/portal/26828099/projects").url.host == "projects.zoho.eu"

    async def test_lists_page_until_has_next_page_is_false(self, env, provider, user_context, monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)

        def tasks(request):
            page = int(request.url.params.get("page", 1))
            return (200, {"tasks": [{"id": page}], "page_info": {"page": page, "has_next_page": page < 2}})

        provider.answers["/api/v3/portal/26828068/tasks"] = (200, tasks)
        ids = [t["id"] async for t in module.paginate("zoho-projects", "/tasks", items_path="tasks")]
        assert ids == [1, 2]
        assert _sent(provider, "/api/v3/portal/26828068/tasks").url.params["per_page"] == "200"


class TestZohoMail:
    ACCOUNTS = {"status": {"code": 200, "description": "success"}, "data": [
        {"accountId": "2560636000000008002", "primaryEmailAddress": "rebecca@zylker.com",
         "displayName": "Rebecca"}]}

    async def _connected(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoho-mail")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.com"})
        provider.answers["/api/accounts"] = (200, self.ACCOUNTS)
        opened, result = await _zoho_connect(module, provider, "zoho-mail", server="https://accounts.zoho.com")
        assert result["status"] == "connected", json.dumps(result, default=str)
        return module

    async def test_the_account_id_goes_in_every_call(self, env, provider, user_context, monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)
        assert _row(module)["account_label"] == "rebecca@zylker.com"
        provider.answers["/api/accounts/2560636000000008002/messages"] = (200, {"status": {"code": 200}, "data": {}})
        await module.post("zoho-mail", "/messages", json={"fromAddress": "rebecca@zylker.com",
                                                          "toAddress": "paula@zylker.com", "subject": "Hi"})
        call = _sent(provider, "/api/accounts/2560636000000008002/messages")
        assert call.url.host == "mail.zoho.com" and call.headers["authorization"] == "Zoho-oauthtoken at-1"

    async def test_messages_page_with_a_one_based_start(self, env, provider, user_context, monkeypatch):
        module = await self._connected(env, provider, user_context, monkeypatch)

        def messages(request):
            start_at, limit = int(request.url.params["start"]), int(request.url.params["limit"])
            rows = [{"messageId": str(i)} for i in range(1, 4)][start_at - 1:start_at - 1 + limit]
            return (200, {"status": {"code": 200}, "data": rows})

        provider.answers["/api/accounts/2560636000000008002/messages/view"] = (200, messages)
        ids = [m["messageId"] async for m in module.paginate("zoho-mail", "/messages/view",
                                                             params={"start": 1, "limit": 2})]
        assert ids == ["1", "2", "3"]


async def test_the_token_exchange_sends_the_client_in_the_body(env, provider, user_context, monkeypatch):
    """Zoho's token_auth body: the client id and secret in the form, at the user's data center."""
    module = _module(env, monkeypatch, "zoho-mail")
    provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.com"})
    provider.answers["/api/accounts"] = (200, TestZohoMail.ACCOUNTS)
    await _zoho_connect(module, provider, "zoho-mail", server="https://accounts.zoho.in")
    exchange = _sent(provider, "/oauth/v2/token")
    form = _form(exchange)
    assert exchange.url.host == "accounts.zoho.in"
    assert form["client_id"] == "zoho-mail-client" and form["client_secret"] == "zoho-mail-secret"
