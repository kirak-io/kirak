# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for kirak/scheduler/router.py -- auth dependency.

_admin_or_system() resolves the caller with the shared resolve_caller() (so a Bearer JWT,
an API key and the auth cookie all work) and requires the Admin level. get_auth_dependency()
itself is covered by tests/test_auth -- these tests mock it with the shapes it really returns
(the Bearer path's success envelope was refused).
"""
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from kirak.core.exceptions import AuthenticationError
from kirak.kirak_instance import create_app
from kirak.scheduler.scheduler import SchedulerModule

# What get_auth_dependency returns for each kind of caller.
BEARER_ADMIN = {"statusCode": 200, "status": "success", "message": "User authenticated successfully",
                "data": {"user_id": 1, "email": "a@x", "role": "admin", "token": "t"}}
API_KEY_ADMIN = {"user_id": 1, "id": 1, "email": "a@x", "role": "admin", "token": None, "status_code": 200}
API_KEY_USER = {**API_KEY_ADMIN, "role": "user"}
GUEST = {"role": "guest", "token": None, "status_code": 200}


def _make_app():
    scheduler = SchedulerModule(db_pool=None)
    app = create_app(title="t")
    app.include_router(scheduler.router())
    return TestClient(app, raise_server_exceptions=False), scheduler


def _mock_auth_dependency(result=None, error=None):
    """Patch get_auth_dependency() so the router sees a fixed resolved user, or an auth error."""
    dependency = AsyncMock(return_value=result, side_effect=error)
    return patch("kirak.auth.operations.get_current_user.get_auth_dependency", return_value=dependency)


class TestAdminOrSystem:
    def test_guest_is_401(self):
        client, _ = _make_app()
        with _mock_auth_dependency(GUEST):
            response = client.get("/registered")
        assert (response.status_code, response.json()["error"]) == (401, "MISSING_TOKEN")

    def test_invalid_credential_is_401(self):
        client, _ = _make_app()
        with _mock_auth_dependency(error=AuthenticationError("Invalid or expired API key", code="INVALID_API_KEY")):
            response = client.get("/registered", headers={"Authorization": "Bearer kirak_bad"})
        assert (response.status_code, response.json()["error"]) == (401, "INVALID_API_KEY")

    def test_api_key_admin_is_allowed(self):
        client, _ = _make_app()
        with _mock_auth_dependency(API_KEY_ADMIN):
            response = client.get("/registered", headers={"Authorization": "Bearer kirak_test"})
        assert response.status_code == 200

    def test_bearer_admin_is_allowed(self):
        """The Bearer path returns the success envelope, which used to be refused."""
        client, _ = _make_app()
        with _mock_auth_dependency(BEARER_ADMIN):
            response = client.get("/registered", headers={"Authorization": "Bearer x"})
        assert response.status_code == 200

    def test_non_admin_role_is_403(self):
        client, _ = _make_app()
        with _mock_auth_dependency(API_KEY_USER):
            response = client.get("/registered", headers={"Authorization": "Bearer kirak_test"})
        assert (response.status_code, response.json()["error"]) == (403, "PERMISSION_DENIED")
