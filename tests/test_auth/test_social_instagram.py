# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Instagram sign-in works as shipped. social-core's backend sends no scope, which Instagram's current
login refuses, and it appends ?redirect_state= to the redirect URI: Instagram drops that query on the redirect and
then rejects a token request that still carries it ("redirect_uri is identical to the one you used")."""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from kirak.auth.operations.social_login import _load_backend_class
from kirak.auth.social import FastAPIStrategy, KirakStorage
from kirak.auth.social.discovery import social_backends
from kirak.core.manifest import KirakManifest

REDIRECT_URI = "https://app.example.com/api/instagram/connect/callback"
STATE = "signed-state-token-1"


def _backend(**block):
    backend_cls = _load_backend_class(social_backends()["instagram"].class_path)
    manifest = KirakManifest()
    manifest.auth.social = {"instagram": {"client_id": "1234", **block}}
    strategy = FastAPIStrategy(storage_class=KirakStorage, get_data={"code": "c", "state": STATE},
                               session={"instagram_state": STATE}, kirak=SimpleNamespace(manifest=manifest))
    return backend_cls(strategy, redirect_uri=REDIRECT_URI)


def test_kirak_backend_replaces_the_social_core_one():
    assert social_backends()["instagram"].source == "kirak"


def test_the_authorize_url_asks_for_the_scope():
    query = parse_qs(urlsplit(_backend().auth_url()).query)
    assert query["scope"] == ["instagram_business_basic"]


def test_an_app_scope_is_added_to_it():
    query = parse_qs(urlsplit(_backend(scope=["instagram_business_manage_messages"]).auth_url()).query)
    assert set(query["scope"][0].split()) == {"instagram_business_basic", "instagram_business_manage_messages"}


def test_the_redirect_uri_is_sent_as_registered_to_authorize():
    query = parse_qs(urlsplit(_backend().auth_url()).query)
    assert query["redirect_uri"] == [REDIRECT_URI]


def test_the_token_request_carries_the_registered_redirect_uri():
    assert _backend().auth_complete_params(STATE)["redirect_uri"] == REDIRECT_URI


class TestEmail:
    """Instagram returns an id and a username, never an email; auth.social.instagram.allow_no_email creates the
    account without one."""

    def test_no_email_is_made_up(self):
        details = _backend().get_user_details({"user": {"id": "28893915563578873", "username": "ada"}})
        assert details["email"] == ""
        assert details["username"] == "ada"
