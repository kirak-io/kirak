# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The HR, ATS, support and ERP profiles from the profile repo, run through the module against a fake provider that
answers with the shapes in the vendor's docs: an account host learned from the callback (NetSuite), companies as
sites inside the base URL (Business Central), a client id header on every call (Deel), an API key next to a token
(Trello), a service user id as the Basic user name (HiBob), errors answered with 200 (Ashby), a scope that names
the instance's host (Dataverse), a client credentials field from a setting (Sage Intacct), a header handshake
(Front), and webhook signatures in the body, over a method, a millisecond timestamp, or the callback URL.

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path

import pytest

from kirak.core.webhooks import WebhookRejected, scheme_from_config, verify_signature
from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import TOKEN, _basic, _connect, _form, _module, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["ashby", "business-central", "dataverse", "deel", "front", "greenhouse", "gusto", "helpscout", "hibob",
         "lever", "netsuite", "personio", "rippling", "sage-intacct", "servicenow", "trello", "zoho-desk"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")

SECRET = "hook-secret-for-tests"
URL = "https://kirak.example/integrations/x/webhooks"


def _scheme(name):
    profile = json.loads((PROFILES / name / "profile.json").read_text(encoding="utf-8"))
    return scheme_from_config(profile["webhooks"]["signature"])


def _mac(digest, message, secret=SECRET):
    return hmac.new(secret.encode(), message.encode(), digest)


def _check(name, headers, body, secret=SECRET):
    verify_signature(_scheme(name), secret=secret, headers=headers, body=body, method="POST", url=URL)


def _refused(name, headers, body):
    with pytest.raises(WebhookRejected):
        _check(name, headers, body)


class TestNetSuite:
    async def test_the_account_host_comes_from_the_callback(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "netsuite")
        provider.answers["/services/rest/auth/oauth2/v1/token"] = (200, {**TOKEN, "token_type": "bearer"})
        opened = await open_link(module, await start(module, name="netsuite"), name="netsuite")
        assert opened["authorize_url"].startswith("https://system.netsuite.com/app/login/oauth2/authorize.nl?")
        assert query(opened["authorize_url"], "scope") == "rest_webservices"
        assert query(opened["authorize_url"], "code_challenge_method") == "S256"
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="netsuite", callback={"company": "1234567", "role": "3", "entity": "10"})
        assert result["status"] == "connected", json.dumps(result, default=str)
        exchange = _sent(provider, "/services/rest/auth/oauth2/v1/token")
        assert exchange.url.host == "1234567.suitetalk.api.netsuite.com"
        assert _basic(exchange) == "netsuite-client:netsuite-secret"
        assert _row(module)["account_id"] == "1234567"

        def customers(request):
            offset = int(request.url.params.get("offset", 0))
            page = {"items": [{"id": str(offset)}], "hasMore": offset == 0, "links": []}
            if offset == 0:
                page["links"] = [{"rel": "next", "href": str(request.url.copy_with(
                    query=b"limit=1&offset=1"))}]
            return (200, page)

        provider.answers["/services/rest/record/v1/customer"] = (200, customers)
        ids = [c["id"] async for c in module.paginate("netsuite", "/record/v1/customer", params={"limit": 1})]
        assert ids == ["0", "1"]

    async def test_a_sandbox_account_id_fails_the_connect(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "netsuite")
        opened = await open_link(module, await start(module, name="netsuite"), name="netsuite")
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="netsuite", callback={"company": "1234567_SB1", "role": "3", "entity": "10"})
        assert result["status"] is None


class TestBusinessCentral:
    COMPANIES = {"value": [{"id": "a0a0a0a0-bbbb-cccc-dddd-e1e1e1e1e1e1", "name": "CRONUS USA, Inc.",
                            "displayName": "CRONUS USA, Inc."}]}

    async def test_calls_go_to_the_active_company(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "business-central")
        provider.answers["/organizations/oauth2/v2.0/token"] = (200, TOKEN)
        provider.answers["/v2.0/production/api/v2.0/companies"] = (200, self.COMPANIES)
        opened, result = await _connect(module, "business-central")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "scope") == (
            "https://api.businesscentral.dynamics.com/.default offline_access")
        company = "a0a0a0a0-bbbb-cccc-dddd-e1e1e1e1e1e1"
        path = f"/v2.0/production/api/v2.0/companies({company})/customers"
        provider.answers[path] = (200, {"value": []})
        await module.get("business-central", "/customers")
        call = _sent(provider, path)
        assert call.url.host == "api.businesscentral.dynamics.com" and call.headers["authorization"] == "Bearer at-1"


class TestDataverse:
    HOST = "contoso.crm4.dynamics.com"

    async def test_the_scope_names_the_environment(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "dataverse", {"settings": {"environment_host": self.HOST}})
        provider.answers["/organizations/oauth2/v2.0/token"] = (200, TOKEN)
        provider.answers["/api/data/v9.2/WhoAmI"] = (200, {"UserId": "u-1", "OrganizationId": "o-1"})
        opened, result = await _connect(module, "dataverse")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "scope") == f"https://{self.HOST}/user_impersonation offline_access"
        assert _sent(provider, "/api/data/v9.2/WhoAmI").url.host == self.HOST
        assert _row(module)["account_id"] == "u-1"


class TestSageIntacct:
    async def test_client_credentials_send_the_web_services_user(self, env, provider, monkeypatch):
        module = _module(env, monkeypatch, "sage-intacct", {"grant": "client_credentials",
                                                            "settings": {"username": "api_user@demoCompany"}})
        provider.answers["/ia/api/v1/oauth2/token"] = (200, {**TOKEN, "expires_in": 43200})
        provider.answers["/ia/api/v1/objects/general-ledger/account"] = (200, {"ia::result": []})
        await module.get("sage-intacct", "/objects/general-ledger/account")
        form = _form(_sent(provider, "/ia/api/v1/oauth2/token"))
        assert form["grant_type"] == "client_credentials" and form["username"] == "api_user@demoCompany"
        assert form["client_id"] == "sage-intacct-client" and form["client_secret"] == "sage-intacct-secret"

    async def test_the_code_exchange_does_not_send_the_username(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "sage-intacct", {"settings": {"username": "api_user@demoCompany"}})
        provider.answers["/ia/api/v1/oauth2/token"] = (200, TOKEN)
        _, result = await _connect(module, "sage-intacct")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert "username" not in _form(_sent(provider, "/ia/api/v1/oauth2/token"))


class TestDeel:
    async def test_every_call_carries_the_client_id(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "deel")
        provider.answers["/oauth2/tokens"] = (200, {**TOKEN, "expires_in": 2592000})
        provider.answers["/rest/organizations"] = (200, {"data": [{"id": "org-1", "name": "Example Organization"}]})
        _, result = await _connect(module, "deel")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert _basic(_sent(provider, "/oauth2/tokens")) == "deel-client:deel-secret"
        lookup = _sent(provider, "/rest/organizations")
        assert lookup.headers["x-client-id"] == "deel-client"
        row = _row(module)
        assert row["account_id"] == "org-1" and row["account_label"] == "Example Organization"
        provider.answers["/rest/contracts"] = (200, {"data": []})
        await module.get("deel", "/contracts")
        assert _sent(provider, "/rest/contracts").headers["x-client-id"] == "deel-client"

    def test_the_webhook_signs_the_method_and_the_body(self):
        body = b'{"data": {"meta": {"event_type": "contract.created"}}}'
        sig = _mac(hashlib.sha256, "POST" + body.decode()).hexdigest()
        _check("deel", {"x-deel-signature": sig}, body)
        _refused("deel", {"x-deel-signature": _mac(hashlib.sha256, body.decode()).hexdigest()}, body)


class TestApiKeys:
    async def test_trello_sends_the_key_and_the_token(self, env, provider, user_context, monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_TRELLO_API_KEY", "user-token")
        module = _module(env, monkeypatch, "trello", {"key_owner": "app",
                                                      "settings": {"api_key": "a1b2c3d4e5f6a7b8c9d0"}},
                         profile_type="api_key")
        provider.answers["/1/members/me/boards"] = (200, [])
        await module.get("trello", "/members/me/boards")
        params = _sent(provider, "/1/members/me/boards").url.params
        assert params["key"] == "a1b2c3d4e5f6a7b8c9d0" and params["token"] == "user-token"

    async def test_hibob_uses_the_service_user_id_as_the_user_name(self, env, provider, user_context,
                                                                   monkeypatch):
        monkeypatch.setenv("KIRAK_INTEGRATION_HIBOB_API_KEY", "service-token")
        module = _module(env, monkeypatch, "hibob", {"key_owner": "app",
                                                     "settings": {"service_user_id": "SERVICE-123"}},
                         profile_type="api_key")
        provider.answers["/v1/people/search"] = (200, {"employees": []})
        await module.post("hibob", "/people/search", json={"fields": ["root.id"]})
        assert _basic(_sent(provider, "/v1/people/search")) == "SERVICE-123:service-token"

    async def test_ashby_takes_the_key_as_the_user_name_and_answers_errors_with_200(self, env, provider,
                                                                                   user_context, monkeypatch):
        module = _module(env, monkeypatch, "ashby", {"key_owner": "user"}, profile_type="api_key")
        provider.answers["/apiKey.info"] = (200, {"success": True, "results": {"title": "Bot"}})
        saved = await module.save_key({"integration": "ashby", "api_key": "ashby-key"})
        assert saved["data"]["status"] == "saved", saved
        check = _sent(provider, "/apiKey.info")
        assert check.method == "POST" and json.loads(check.content) == {}
        assert _basic(check) == "ashby-key:"
        provider.calls.clear()
        provider.answers["/apiKey.info"] = (200, {"success": False, "errorInfo": {"code": "invalid_key"}})
        with pytest.raises(Exception):
            await module.save_key({"integration": "ashby", "api_key": "wrong-key"})


class TestZohoDesk:
    async def test_the_desk_host_follows_the_data_center(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "zoho-desk")
        provider.answers["/oauth/v2/token"] = (200, {**TOKEN, "api_domain": "https://www.zohoapis.eu"})
        provider.answers["/api/v1/myinfo"] = (200, {"id": "1892000000056007", "emailId": "agent@zylker.com"})
        opened = await open_link(module, await start(module, name="zoho-desk"), name="zoho-desk")
        assert query(opened["authorize_url"], "scope") == "Desk.basic.READ,Desk.tickets.READ"
        result = await finish(module, query(opened["authorize_url"], "state"), opened["state_cookie"],
                              name="zoho-desk", callback={"accounts-server": "https://accounts.zoho.eu",
                                                          "location": "eu"})
        assert result["status"] == "connected", json.dumps(result, default=str)
        me = _sent(provider, "/api/v1/myinfo")
        assert me.url.host == "desk.zoho.eu" and me.headers["authorization"] == "Zoho-oauthtoken at-1"
        assert _row(module)["account_label"] == "agent@zylker.com"

        def tickets(request):
            start_at, limit = int(request.url.params["from"]), int(request.url.params["limit"])
            return (200, {"data": [{"id": str(i)} for i in range(1, 4)][start_at - 1:start_at - 1 + limit]})

        provider.answers["/api/v1/tickets"] = (200, tickets)
        ids = [t["id"] async for t in module.paginate("zoho-desk", "/tickets", params={"from": 1, "limit": 2})]
        assert ids == ["1", "2", "3"]


class TestOtherConnects:
    async def test_lever_sends_the_audience(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "lever")
        provider.answers["/oauth/token"] = (200, TOKEN)
        opened, result = await _connect(module, "lever")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert query(opened["authorize_url"], "audience") == "https://api.lever.co/v1/"
        assert query(opened["authorize_url"], "scope") == "opportunities:read:admin offline_access"
        form = _form(_sent(provider, "/oauth/token"))
        assert form["client_id"] == "lever-client" and form["client_secret"] == "lever-secret"

    async def test_rippling_authorizes_at_the_app_url_and_reads_the_company(self, env, provider, user_context,
                                                                            monkeypatch):
        module = _module(env, monkeypatch, "rippling", {"settings": {"app_name": "acme-sync"}})
        provider.answers["/api/o/token/"] = (200, {**TOKEN, "expires_in": 129600})
        provider.answers["/companies/"] = (200, {"__meta": {}, "results": [{"id": "595f", "name": "Bob's Bakery"}],
                                                 "next_link": None})
        opened, result = await _connect(module, "rippling")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert opened["authorize_url"].startswith("https://app.rippling.com/apps/PLATFORM/acme-sync/authorize?")
        assert "scope=" not in opened["authorize_url"]
        assert _basic(_sent(provider, "/api/o/token/")) == "rippling-client:rippling-secret"
        row = _row(module)
        assert row["account_id"] == "595f" and row["account_label"] == "Bob's Bakery"

    async def test_gusto_exchanges_the_code_as_json(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "gusto", {"settings": {"api_host": "api.gusto-demo.com"}})
        provider.answers["/oauth/token"] = (200, {**TOKEN, "expires_in": 7200})
        opened, result = await _connect(module, "gusto")
        assert result["status"] == "connected", json.dumps(result, default=str)
        assert opened["authorize_url"].startswith("https://api.gusto-demo.com/oauth/authorize?")
        exchange = _sent(provider, "/oauth/token")
        body = json.loads(exchange.content)
        assert exchange.url.host == "api.gusto-demo.com"
        assert body["client_id"] == "gusto-client" and body["client_secret"] == "gusto-secret"

    async def test_help_scout_reads_the_user(self, env, provider, user_context, monkeypatch):
        module = _module(env, monkeypatch, "helpscout")
        provider.answers["/v2/oauth2/token"] = (200, {**TOKEN, "expires_in": 172800})
        provider.answers["/v2/users/me"] = (200, {"id": 4, "firstName": "Jane", "lastName": "Doe"})
        _, result = await _connect(module, "helpscout")
        assert result["status"] == "connected", json.dumps(result, default=str)
        row = _row(module)
        assert row["account_id"] == "4" and row["account_label"] == "Jane Doe"


class TestWebhookSignatures:
    def test_lever_signs_the_token_and_time_in_the_body(self):
        payload = {"token": "a" * 48, "triggeredAt": 1500000000000, "event": "candidateHired"}
        payload["signature"] = _mac(hashlib.sha256, payload["token"] + str(payload["triggeredAt"])).hexdigest()
        _check("lever", {}, json.dumps(payload).encode())
        _refused("lever", {}, json.dumps({**payload, "triggeredAt": 1500000000001}).encode())

    def test_front_signs_a_millisecond_timestamp_and_the_body(self):
        import time
        stamp = str(int(time.time() * 1000))
        body = b'{"type": "inbound_received"}'
        sig = base64.b64encode(_mac(hashlib.sha256, stamp + ":" + body.decode()).digest()).decode()
        _check("front", {"x-front-signature": sig, "x-front-request-timestamp": stamp}, body)
        _refused("front", {"x-front-signature": sig, "x-front-request-timestamp": str(int(stamp) + 1)}, body)

    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_front_validation_echoes_the_challenge_header(self, env, monkeypatch, method):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        monkeypatch.setenv("KIRAK_INTEGRATION_FRONT_WEBHOOK_SECRET", SECRET)
        module = _module(env, monkeypatch, "front")
        app = FastAPI()
        app.include_router(module.router(), prefix="/integrations")
        response = TestClient(app, base_url="https://kirak.example").request(
            method, "/integrations/front/webhooks", content=b"{}", headers={"x-front-challenge": "ch-123"})
        assert response.status_code == 200
        assert response.text == "ch-123" and response.headers["content-type"].startswith("text/plain")

    def test_hibob_and_help_scout_sign_the_raw_body(self):
        body = b'{"type": "employee.created"}'
        _check("hibob", {"Bob-Signature": base64.b64encode(_mac(hashlib.sha512, body.decode()).digest()).decode()},
               body)
        _check("helpscout", {"X-HelpScout-Signature": base64.b64encode(
            _mac(hashlib.sha1, body.decode()).digest()).decode()}, body)
        _check("ashby", {"Ashby-Signature": "sha256=" + _mac(hashlib.sha256, body.decode()).hexdigest()}, body)

    def test_trello_signs_the_body_and_the_callback_url(self):
        body = b'{"action": {}, "model": {}}'
        sig = base64.b64encode(_mac(hashlib.sha1, body.decode() + URL).digest()).decode()
        _check("trello", {"X-Trello-Webhook": sig}, body)
        _refused("trello", {"X-Trello-Webhook": base64.b64encode(
            _mac(hashlib.sha1, body.decode()).digest()).decode()}, body)
