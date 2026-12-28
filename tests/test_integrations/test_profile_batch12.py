# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The marketplace profiles from the profile repo, run through the module against a fake provider that answers with
the shapes in the vendor's docs: a registered redirect name instead of the callback URL (eBay's RuName), the client
id and secret in a header on every call (Etsy's x-api-key), and a consent URL keyed by an application id, a log-in
hop and the code in spapi_oauth_code (Amazon SP-API).

Same harness as test_profile_batch2.py: the profiles are read from the repo checkout and copied into a project's
integrations/ folder, as an app would use them. Without the checkout the file is skipped."""
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_integrations.test_connect_flow import (  # noqa: F401  (fixtures)
    env, finish, make_module, open_link, provider, query, start, user_context,
)
from tests.test_integrations.test_profile_batch2 import TOKEN, _basic, _connect, _form, _module, _row, _sent

CORE = Path(__file__).resolve().parents[2]
PROFILES = Path(os.environ.get("KIRAK_PROFILES_PATH") or CORE.parent / "kirak-integration-profiles") / "profiles"
BATCH = ["amazon-sp-api", "ebay", "etsy"]

pytestmark = pytest.mark.skipif(not all((PROFILES / n / "profile.json").is_file() for n in BATCH),
                                reason=f"the profile repo is not checked out at {PROFILES.parent}")


async def test_ebay_sends_the_runame_as_redirect_uri(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "ebay", {"settings": {"runame": "Acme-AcmeApp-PRD-abc123"}})
    provider.answers["/identity/v1/oauth2/token"] = (200, {**TOKEN, "expires_in": 7200,
                                                           "refresh_token_expires_in": 47304000})
    provider.answers["/commerce/identity/v1/user/"] = (200, {"userId": "u-123", "username": "acme_seller"})
    opened, result = await _connect(module, "ebay")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert query(opened["authorize_url"], "redirect_uri") == "Acme-AcmeApp-PRD-abc123"
    token = _sent(provider, "/identity/v1/oauth2/token")
    assert _form(token)["redirect_uri"] == "Acme-AcmeApp-PRD-abc123"
    assert _basic(token) == "ebay-client:ebay-secret"
    row = _row(module)
    assert row["account_id"] == "u-123" and row["account_label"] == "acme_seller"


async def test_etsy_sends_the_key_and_secret_on_every_call(env, provider, user_context, monkeypatch):
    module = _module(env, monkeypatch, "etsy")
    provider.answers["/v3/public/oauth/token"] = (200, {**TOKEN, "access_token": "12345678.at"})
    provider.answers["/v3/application/users/me"] = (200, {"user_id": 12345678, "shop_id": 99})
    opened, result = await _connect(module, "etsy")
    assert result["status"] == "connected", json.dumps(result, default=str)
    assert query(opened["authorize_url"], "code_challenge_method") == "S256"
    token = _form(_sent(provider, "/v3/public/oauth/token"))
    assert token["client_id"] == "etsy-client" and "client_secret" not in token and token["code_verifier"]
    assert _row(module)["account_id"] == "12345678"
    provider.answers["/v3/application/shops/99/receipts"] = (200, {"count": 0, "results": []})
    await module.get("etsy", "/application/shops/99/receipts")
    call = _sent(provider, "/v3/application/shops/99/receipts")
    assert call.headers["x-api-key"] == "etsy-client:etsy-secret"
    assert call.headers["authorization"] == "Bearer 12345678.at"


AMAZON = {"settings": {"application_id": "amzn1.sellerapps.app.2eca283f-9f5a-4d13-b16c-474EXAMPLE57",
                       "user_agent": "My Selling Tool/2.0 (Language=Python)"}}


async def test_amazon_consent_hop_and_code(env, provider, user_context, monkeypatch):
    from kirak.integrations.operations.connect import login_hop
    module = _module(env, monkeypatch, "amazon-sp-api", AMAZON)
    opened = await open_link(module, await start(module, name="amazon-sp-api"), name="amazon-sp-api")
    consent = urlsplit(opened["authorize_url"])
    assert f"{consent.scheme}://{consent.netloc}{consent.path}" == (
        "https://sellercentral.amazon.com/apps/authorize/consent")
    sent = parse_qs(consent.query)
    assert set(sent) == {"application_id", "state"}
    state = sent["state"][0]
    back = "https://amazon.com/apps/authorize/confirm/amzn1.sellerapps.app.2eca283f-9f5a-4d13-b16c-474EXAMPLE57"
    target, params = login_hop(module, "amazon-sp-api", {"amazon_callback_uri": back, "amazon_state": "amz",
                                                         "selling_partner_id": "A3FHEXAMPLEYWS"},
                               opened["state_cookie"], opened["hop_cookie"])
    assert target == back and params["amazon_state"] == "amz" and params["state"] == state
    assert params["redirect_uri"] == "https://kirak.example/integrations/amazon-sp-api/callback"
    provider.answers["/auth/o2/token"] = (200, {**TOKEN, "access_token": "Atza|at", "refresh_token": "Atzr|rt"})
    result = await finish(module, state, opened["state_cookie"], name="amazon-sp-api", code=None,
                          callback={"state": state, "selling_partner_id": "A3FHEXAMPLEYWS",
                                    "spapi_oauth_code": "SplxlOexamplebYS6WxSbIA"})
    assert result["status"] == "connected", json.dumps(result, default=str)
    token = _form(_sent(provider, "/auth/o2/token"))
    assert token["code"] == "SplxlOexamplebYS6WxSbIA" and token["client_secret"] == "amazon-sp-api-secret"
    assert _row(module)["account_id"] == "A3FHEXAMPLEYWS"
    provider.answers["/sellers/v1/marketplaceParticipations"] = (200, {"payload": []})
    await module.get("amazon-sp-api", "/sellers/v1/marketplaceParticipations")
    call = _sent(provider, "/sellers/v1/marketplaceParticipations")
    assert call.url.host == "sellingpartnerapi-na.amazon.com"
    assert call.headers["x-amz-access-token"] == "Atza|at" and "authorization" not in call.headers
    assert call.headers["user-agent"] == "My Selling Tool/2.0 (Language=Python)"
    assert re.fullmatch(r"\d{8}T\d{6}Z", call.headers["x-amz-date"])


def test_amazon_hop_goes_only_to_an_amazon_store():
    from kirak.integrations.profile_rules import host_allowed
    hosts = json.loads((PROFILES / "amazon-sp-api" / "profile.json").read_text(encoding="utf-8"))[
        "auth"]["login_hop"]["next_hosts"]
    assert host_allowed("https://sellercentral-europe.amazon.com/apps/authorize/confirm/x", hosts)
    assert host_allowed("https://sellercentral.amazon.co.jp/apps/authorize/confirm/x", hosts)
    assert not host_allowed("https://amazon.com.evil.example/x", hosts)
    assert not host_allowed("https://notamazon.com/x", hosts)
