# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""bitbucket-oauth2 sends the access token in an Authorization header. social-core puts it in
the URL (?access_token=), which Bitbucket Cloud now refuses with a 401, so no sign-in could finish."""
from types import SimpleNamespace

import pytest

from kirak.auth.operations.social_login import _load_backend_class
from kirak.auth.social import FastAPIStrategy, KirakStorage
from kirak.auth.social.discovery import social_backends
from kirak.core.manifest import KirakManifest

EMAILS = {"values": [
    {"email": "old@example.com", "is_primary": False, "is_confirmed": True},
    {"email": "main@example.com", "is_primary": True, "is_confirmed": True},
]}
USER = {"uuid": "{abc}", "display_name": "Ada Lovelace", "username": "ada"}


def _backend():
    backend_cls = _load_backend_class(social_backends()["bitbucket-oauth2"].class_path)
    manifest = KirakManifest()
    manifest.auth.social = {}
    strategy = FastAPIStrategy(storage_class=KirakStorage, get_data={}, session={},
                               kirak=SimpleNamespace(manifest=manifest))
    return backend_cls(strategy, redirect_uri="https://x.example/cb")


def test_kirak_backend_replaces_the_social_core_one():
    assert social_backends()["bitbucket-oauth2"].source == "kirak"


def test_the_token_goes_in_a_header_not_in_the_url(monkeypatch):
    backend = _backend()
    calls = []

    def get_json(url, **kwargs):
        calls.append((url, kwargs))
        return EMAILS if url.endswith("/emails") else dict(USER)

    monkeypatch.setattr(backend, "get_json", get_json)
    data = backend.user_data("the-access-token")

    assert [url for url, _ in calls] == ["https://api.bitbucket.org/2.0/user/emails",
                                         "https://api.bitbucket.org/2.0/user"]
    for _, kwargs in calls:
        assert kwargs["headers"] == {"Authorization": "Bearer the-access-token"}
        assert "access_token" not in (kwargs.get("params") or {})
    assert data["email"] == "main@example.com"
    assert data["display_name"] == "Ada Lovelace"
