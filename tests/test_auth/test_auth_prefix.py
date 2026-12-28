# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak.json routes.auth_prefix replaces the "/auth" segment of the auth routes, like
routes.module_prefixes does for other modules, and links Kirak builds itself follow it."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI

from kirak.auth.operations.generate_verification_link import _generate_verification_link
from kirak.auth.router import get_router
from kirak.core.manifest import KirakManifest, RoutesManifest
from kirak.kirak_instance import Kirak


def _collect_paths(routes, prefix=""):
    paths = set()
    for route in routes:
        if hasattr(route, 'path'):
            paths.add(prefix + route.path)
        elif hasattr(route, 'original_router') and hasattr(route, 'include_context'):
            sub = prefix + route.include_context.prefix
            paths |= _collect_paths(route.original_router.routes, sub)
    return paths


def _mount(**routes):
    fake = MagicMock()
    fake.app = FastAPI()
    fake.manifest = KirakManifest(routes=RoutesManifest(**routes))
    fake.auth = SimpleNamespace(slug="auth", mount_path="/auth",
                                router=lambda: get_router(SimpleNamespace(slug="auth")))
    Kirak.mount_routers(fake, include_crud=False, modules=[])
    paths = _collect_paths(fake.app.routes)
    return fake.auth, paths


def test_default_mounts_at_auth():
    auth, paths = _mount()
    assert "/auth/login" in paths
    assert auth.mount_path == "/auth"


def test_auth_prefix_replaces_the_auth_segment():
    auth, paths = _mount(auth_prefix="/api/v1/auth")
    assert "/api/v1/auth/login" in paths
    assert "/api/v1/auth/auth/login" not in paths
    assert "/auth/login" not in paths
    assert auth.mount_path == "/api/v1/auth"


@pytest.mark.parametrize("link_type,expected", [
    ("email_verification", "https://api.example.com/api/auth/verify-email?token="),
    ("password_reset", "https://api.example.com/api/auth/forgot-password?token="),
])
async def test_generated_links_use_the_mount_path(monkeypatch, link_type, expected):
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", Fernet.generate_key().decode())
    auth = MagicMock()
    auth.mount_path = "/api/auth"
    auth.kirak.manifest.base_url = "https://api.example.com"
    auth.kirak.manifest.auth.forgot_password_page_url = ""
    auth.kirak.manifest.auth.verify_email_page_url = ""
    auth.kirak.fetch = AsyncMock(return_value={"data": [{"id": 1, "is_verified": False}]})
    auth.kirak.create = AsyncMock(return_value={"statusCode": 200, "data": {"id": 1}})

    result = await _generate_verification_link(
        auth, "auth", {"user_id": 1, "email": "u@example.com", "type": link_type})

    assert result["data"]["secure_link"].startswith(expected)
