# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Changing the signed-in user's email: the new address is stored only when the link sent to it is
opened, so nobody can put another person's address on their own verified account."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from kirak.auth.operations.email_change import _request_email_change, _verify_email_change
from kirak.core.exceptions import AuthenticationError, ConfigurationError, KirakException, ValidationError

CALLER = {"user_id": 7, "role": "user"}
ALICE = {"id": 7, "email": "alice@x.io"}


@pytest.fixture
def key(monkeypatch):
    value = Fernet.generate_key().decode()
    monkeypatch.setenv("KIRAK_AUTH_VERIFICATION_KEY", value)
    return value


@pytest.fixture
def auth(mock_auth, key):
    """mock_auth over a users table that answers fetch by id or email."""
    mock_auth.users = [dict(ALICE)]

    async def fetch(model, where=None, **options):
        params = {**(where or {}), **options}
        rows = [row for row in mock_auth.users
                if all(row.get(field) == params[field] for field in ("id", "email") if field in params)]
        return {"statusCode": 200, "data": rows}

    async def update(model, where=None, data=None, **options):
        params = {"where": where or {}, "data": data, **options}
        for row in mock_auth.users:
            if row["id"] == params["where"]["id"]:
                row.update(params["data"])
        return {"statusCode": 200, "data": {"updated_count": 1}}

    mock_auth.kirak.fetch = AsyncMock(side_effect=fetch)
    mock_auth.kirak.update = AsyncMock(side_effect=update)
    mock_auth.notifications.send_email = AsyncMock(return_value={"statusCode": 200})
    return mock_auth


def _token(key, **overrides):
    data = {"user_id": 7, "email": "alice@x.io", "new_email": "new@x.io", "type": "email_change",
            "exp": (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp(), **overrides}
    return Fernet(key).encrypt(json.dumps(data).encode()).decode()


async def _request(auth, new_email="New@X.io"):
    return await _request_email_change(auth, "auth", {"new_email": new_email, "_kirak_caller": CALLER})


async def _verify(auth, token):
    return await _verify_email_change(auth, "auth", {"token": token, "request": None})


class TestRequestEmailChange:
    async def test_needs_a_signed_in_caller(self, auth):
        with pytest.raises(AuthenticationError):
            await _request_email_change(auth, "auth", {"new_email": "new@x.io"})

    async def test_the_email_is_not_changed_and_a_link_goes_to_the_new_address(self, auth, key):
        result = await _request(auth)
        assert result["statusCode"] == 200
        assert result["message"] == "A verification email was sent to new@x.io. Verify it to update your email."
        assert auth.users[0]["email"] == "alice@x.io"
        auth.kirak.update.assert_not_awaited()

        sent = auth.notifications.send_email.await_args.args[0]
        assert (sent["to"], sent["template_name"]) == ("new@x.io", "email_change")
        link = sent["template_params"]["verification_link"]
        assert link.startswith("http://localhost:8000/auth/email/verify-change?token=")
        data = json.loads(Fernet(key).decrypt(link.split("token=")[1].encode()))
        assert (data["user_id"], data["email"], data["new_email"], data["type"]) == (
            7, "alice@x.io", "new@x.io", "email_change")
        lifetime = data["exp"] - datetime.now(timezone.utc).timestamp()
        assert 3500 < lifetime <= 3600

    async def test_an_invalid_address_is_a_400(self, auth):
        with pytest.raises(ValidationError) as ei:
            await _request(auth, "not-an-email")
        assert ei.value.details == {"field": "new_email"}

    async def test_the_current_address_is_a_400(self, auth):
        with pytest.raises(ValidationError, match="already the account's email"):
            await _request(auth, "alice@x.io")

    async def test_an_address_of_another_account_is_a_409(self, auth):
        auth.users.append({"id": 8, "email": "new@x.io"})
        with pytest.raises(KirakException) as ei:
            await _request(auth)
        assert (ei.value.status_code, ei.value.code) == (409, "EMAIL_ALREADY_EXISTS")
        auth.notifications.send_email.assert_not_awaited()

    async def test_without_base_url_it_is_unavailable(self, auth):
        auth.kirak.manifest.base_url = ""
        with pytest.raises(ConfigurationError, match="base_url"):
            await _request(auth)

    async def test_without_notifications_it_is_unavailable(self, auth):
        auth.notifications = None
        with pytest.raises(ConfigurationError, match="no email provider"):
            await _request(auth)

    async def test_a_failed_send_is_an_error_not_a_success(self, auth):
        auth.notifications.send_email = AsyncMock(side_effect=KirakException("smtp down", code="EMAIL_ERROR"))
        with pytest.raises(KirakException, match="smtp down"):
            await _request(auth)


class TestVerifyEmailChange:
    async def test_a_change_is_audited_with_masked_addresses(self, auth, key, audit_events):
        await _verify(auth, _token(key))
        [event] = audit_events
        assert (event["event_type"], event["actor_id"]) == ("auth.email_changed", "7")
        assert "alice@x.io" not in event["metadata"] and "new@x.io" not in event["metadata"]

    async def test_the_link_stores_the_new_email_and_tells_the_old_address(self, auth, key):
        response = await _verify(auth, _token(key))
        assert response.status_code == 200
        assert auth.users[0]["email"] == "new@x.io"
        assert auth.users[0]["is_verified"] is True
        notice = auth.notifications.send_email.await_args.args[0]
        assert (notice["to"], notice["template_name"]) == ("alice@x.io", "email_changed")
        assert notice["template_params"] == {"new_email": "n***@x.io"}

    async def test_the_link_works_once(self, auth, key):
        token = _token(key)
        await _verify(auth, token)
        response = await _verify(auth, token)
        assert response.status_code == 409

    async def test_a_link_from_before_another_change_is_void(self, auth, key):
        auth.users[0]["email"] = "other@x.io"
        response = await _verify(auth, _token(key))
        assert response.status_code == 409
        assert auth.users[0]["email"] == "other@x.io"

    async def test_an_address_taken_meanwhile_is_a_409(self, auth, key):
        auth.users.append({"id": 8, "email": "new@x.io"})
        response = await _verify(auth, _token(key))
        assert response.status_code == 409
        assert auth.users[0]["email"] == "alice@x.io"

    async def test_an_expired_link_is_a_400(self, auth, key):
        expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).timestamp()
        response = await _verify(auth, _token(key, exp=expired))
        assert response.status_code == 400
        assert auth.users[0]["email"] == "alice@x.io"

    @pytest.mark.parametrize("link_type", ["email_verification", "password_reset"])
    async def test_another_kind_of_link_is_refused(self, auth, key, link_type):
        response = await _verify(auth, _token(key, type=link_type))
        assert response.status_code == 400
        assert auth.users[0]["email"] == "alice@x.io"

    async def test_a_forged_token_is_a_400(self, auth, key):
        response = await _verify(auth, _token(Fernet.generate_key().decode()))
        assert response.status_code == 400

    async def test_no_token_is_a_400(self, auth):
        assert (await _verify(auth, "")).status_code == 400

    async def test_a_failed_notice_does_not_undo_the_change(self, auth, key):
        auth.notifications.send_email = AsyncMock(side_effect=KirakException("smtp down", code="EMAIL_ERROR"))
        response = await _verify(auth, _token(key))
        assert response.status_code == 200
        assert auth.users[0]["email"] == "new@x.io"


async def test_the_whole_change_on_a_real_users_table(mock_auth, key, tmp_path):
    """Request, open the emailed link, and read the row back, on SQLite with the built-in users model."""
    from pathlib import Path

    from kirak.core.context import as_system
    from kirak.core.manifest import KirakManifest
    from tests.db_engines import sqlite_engine

    models = json.loads((Path(__file__).parents[2] / "kirak" / "auth" / "auth_models.json").read_text())
    kirak = await sqlite_engine(tmp_path / "db.sqlite", {"users": models["users"]})
    kirak.manifest = KirakManifest(base_url="http://localhost:8000")
    mock_auth.kirak = kirak
    mock_auth.notifications.send_email = AsyncMock(return_value={"statusCode": 200})
    try:
        with as_system():
            alice = (await kirak.create("users", {"email": "alice@x.io", "role": "user"}))["data"]["id"]
        await _request_email_change(mock_auth, "auth", {"new_email": "new@x.io",
                                                       "_kirak_caller": {"user_id": alice, "role": "user"}})
        link = mock_auth.notifications.send_email.await_args.args[0]["template_params"]["verification_link"]
        response = await _verify(mock_auth, link.split("token=")[1])

        assert response.status_code == 200
        with as_system():
            row = (await kirak.fetch("users", {"id": alice}, limit=1))["data"][0]
        assert (row["email"], bool(row["is_verified"])) == ("new@x.io", True)
    finally:
        await kirak.db.disconnect()
