# SPDX-License-Identifier: Apache-2.0
"""A signed-in user with a role of the app's own (here `support`) reads their own rows of
Kirak's built-in models, as `user` does, and nothing more; a guest still reads nothing.

Regression: the own-row rules named role `user` only, so a `support` user got 404
on /auth/me and could not create an API key or read their own inbox."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from kirak.core.context import as_system, user_context
from kirak.core.exceptions import KirakException
from tests.db_engines import sqlite_engine

PACKAGE = Path(__file__).parents[2] / "kirak"
MODELS = {
    "users": json.loads((PACKAGE / "auth" / "auth_models.json").read_text())["users"],
    **json.loads((PACKAGE / "notifications" / "notification_models.json").read_text()),
    **{name: config for name, config in json.loads((PACKAGE / "payments" / "payments_models.json").read_text()).items()
       if name in ("transactions", "subscriptions", "merchant_accounts", "payment_methods")},
}
OWNED = ["notifications", "notification_preferences", "transactions", "subscriptions", "merchant_accounts",
         "payment_methods"]
ALICE = {"role": "user", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}
SAM = {"role": "support", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}
ADMIN = {"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}
GUEST = {"role": "guest"}


def _value(field, spec, owner):
    if spec.get("enum"):
        return spec["enum"][0]
    kind = spec.get("type")
    if kind in ("integer", "decimal", "float", "number"):
        return 1
    if kind == "boolean":
        return True
    if kind == "datetime":
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if kind == "json":
        return {}
    return f"{field}-{owner}"


def _row(model, owner):
    schema = MODELS[model]["schema"]
    row = {f: _value(f, s, owner) for f, s in schema.items() if s.get("required")}
    row["user_id"] = owner
    return row


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    with as_system():
        for uid, email, role in [("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "alice@x.test", "user"), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002", "sam@x.test", "support"), ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003", "root@x.test", "admin")]:
            created = (await engine.create("users", {"email": email, "password": "x", "role": role}))["data"]["id"]
            # Kirak sets the id; the callers above need known ones.
            async with engine.db.acquire() as conn:
                await conn.execute("UPDATE users SET id = ? WHERE id = ?", (uid, created))
    for model in OWNED:
        # As each model's own create rule allows: system for most, admin for preferences.
        seeder = ADMIN if "admin" in {r.get("role") for r in MODELS[model]["access"].get("create", [])} else {"role": "system"}
        for owner in ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"):
            with user_context(seeder):
                await engine.create(model, _row(model, owner))
    yield engine
    await engine.db.disconnect()


async def _fetch(kirak, model, caller, params=None):
    with user_context(caller):
        return (await kirak.fetch(model, params or {})).get("data") or []


@pytest.mark.parametrize("model", OWNED)
async def test_a_custom_role_reads_only_its_own_rows(kirak, model):
    assert {r["user_id"] for r in await _fetch(kirak, model, SAM)} == {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}
    assert {r["user_id"] for r in await _fetch(kirak, model, ALICE)} == {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}
    assert {r["user_id"] for r in await _fetch(kirak, model, ADMIN)} == {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}


@pytest.mark.parametrize("model", OWNED + ["users"])
async def test_a_guest_reads_nothing(kirak, model):
    assert await _fetch(kirak, model, GUEST) == []


async def test_a_custom_role_reads_its_own_user_row_with_its_fields(kirak):
    rows = await _fetch(kirak, "users", SAM)
    assert [r["id"] for r in rows] == ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"]
    assert rows[0]["role"] == "support" and "is_active" in rows[0] and "password" not in rows[0]
    assert await _fetch(kirak, "users", SAM, {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}) == []


async def test_a_custom_role_cannot_change_its_own_role(kirak):
    with user_context(SAM):
        try:
            await kirak.update("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}, {"role": "admin"})
        except KirakException:
            pass
    with as_system():
        assert (await kirak.fetch("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}))["data"][0]["role"] == "support"


async def test_a_custom_role_updates_its_own_preference_only(kirak):
    with user_context(SAM):
        await kirak.update("notification_preferences", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"enabled": False})
        await kirak.update("notification_preferences", {"user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}, {"enabled": False})
    with as_system():
        rows = {r["user_id"]: r["enabled"] for r in (await kirak.fetch("notification_preferences"))["data"]}
    assert rows[ALICE["user_id"]] in (True, 1) and rows[SAM["user_id"]] in (False, 0)


async def test_a_guest_cannot_create_a_preference(kirak):
    """The create rule's condition is user_id = {user_id}; a guest has no user_id, so Kirak fills
    in NULL, which the required owner column refuses."""
    with user_context(GUEST), pytest.raises(KirakException):
        await kirak.create("notification_preferences", {
            "preference_type": "channel",
            "channel": "email",
            "enabled": True,
        })
    with as_system():
        assert all(r["user_id"] in ("0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002") for r in (await kirak.fetch("notification_preferences"))["data"])


async def test_a_custom_role_creates_preferences_for_itself_only(kirak):
    with user_context(SAM), pytest.raises(KirakException):
        await kirak.create("notification_preferences", {
            "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001",
            "preference_type": "channel",
            "channel": "sms",
            "enabled": True,
        })
    with user_context(SAM):
        await kirak.create("notification_preferences", {
            "preference_type": "channel",
            "channel": "push",
            "enabled": True,
        })
    with as_system():
        rows = (await kirak.fetch("notification_preferences", {"channel": "push"}))["data"]
    assert [r["user_id"] for r in rows] == ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"]  # pinned to the caller


async def test_system_reads_preferences_so_opt_outs_hold_for_system_sends(kirak):
    """With "*" alone, system (a job or webhook sending a notification) matched the own-row rule
    and saw no preferences, so a user's opt-out would be ignored; before, it was refused. The
    notifications models give system its own rule, as the payments models do."""
    with user_context({"role": "system"}):
        assert {r["user_id"] for r in (await kirak.fetch("notification_preferences"))["data"]} == {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}
        assert {r["user_id"] for r in (await kirak.fetch("notifications"))["data"]} == {"0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001", "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0002"}


@pytest.mark.parametrize("role", ["support", "team_lead2", "user", "admin", "agent"])
async def test_an_admin_can_give_an_app_role(kirak, role):
    with user_context(ADMIN):
        await kirak.update("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"role": role})
    with as_system():
        assert (await kirak.fetch("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}))["data"][0]["role"] == role


@pytest.mark.parametrize("role", ["system", "guest", "Support", "team-lead", "", "x" * 51])
async def test_reserved_or_malformed_roles_are_refused(kirak, role):
    with user_context(ADMIN), pytest.raises(KirakException):
        await kirak.update("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}, {"role": role})
    with as_system():
        assert (await kirak.fetch("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"}))["data"][0]["role"] == "user"


async def test_a_new_user_defaults_to_user(kirak):
    with as_system():
        await kirak.create("users", {"email": "new@x.test", "password": "x"})
        assert (await kirak.fetch("users", {"email": "new@x.test"}))["data"][0]["role"] == "user"
