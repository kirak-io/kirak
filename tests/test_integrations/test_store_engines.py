# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The integrations store helpers and the webhook event rows, run through the real CRUD engine on MySQL,
PostgreSQL and SQLite: a sealed connection is saved and read back, a version-checked update changes nothing when
the version moved, and a repeated webhook delivery is refused by the unique key.

The models are the bundled ones with their user foreign key removed (there is no users table in this test).
Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running for MySQL and PostgreSQL."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.core.exceptions import ValidationError
from kirak.integrations import store
from kirak.integrations.operations import webhook
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODELS_FILE = Path(__file__).parents[2] / "kirak" / "integrations" / "integrations_models.json"
EPOCH = datetime(1970, 1, 1)


USER = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0007"

def _models() -> dict:
    models = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    for config in models.values():
        for field in config["schema"].values():
            field.pop("foreign_key", None)
            field.pop("relationship", None)
    return models


MODELS = _models()
TABLES = ["integration_connections", "integration_webhook_events"]


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def setup(request, tmp_path_factory, monkeypatch):
    from kirak.core.database.factory import create_database_driver
    from kirak.core.engine import CrudEngine

    monkeypatch.delenv("KIRAK_REDIS_URL", raising=False)
    db = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=4))
    await db.connect()
    for table in TABLES:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")
        for statement in generate_create_table(table, MODELS[table], request.param).split(";\n"):
            if statement.strip():
                await _sql(db, statement)
    engine = CrudEngine(models=MODELS, db_pool=db, auth=None)
    yield engine, db
    for table in TABLES:
        await _sql(db, f"DROP TABLE IF EXISTS {table}")
    await db.disconnect()


def _module(engine):
    return SimpleNamespace(_kirak=engine, logger=logging.getLogger("integrations-test"))


def _connection(**overrides):
    values = {
        "integration": "github", "user_id": USER, "account_id": "42", "account_label": "octo",
        "status": "active", "scopes": "repo", "connection_values": None, "expires_at": None,
        "last_error": None, "refreshed_at": datetime(2026, 10, 19, 10, 0),
    }
    values.update(overrides)
    return values


class TestConnections:
    async def test_a_sealed_connection_is_saved_and_read_back(self, setup):
        engine, _ = setup
        creds = {"access_token": "gho_real", "refresh_token": "rt-real"}
        values = {**_connection(), **store.sealed(creds, USER, "github", "42", {}), "version": 1}
        row_id = await store.save(engine, None, values)
        rows = await store.find(engine, {"integration": "github", "user_id": USER})
        assert len(rows) == 1 and rows[0]["id"] == row_id
        assert store.read_credentials(rows[0]) == creds
        assert await store.count(engine, {"integration": "github"}) == 1

    async def test_a_version_checked_update_does_nothing_once_the_version_moved(self, setup):
        engine, _ = setup
        values = {**_connection(), **store.sealed({"access_token": "a"}, USER, "github", "42", {}), "version": 1}
        row_id = await store.save(engine, None, values)
        first = await store.update_where(engine, {"id": row_id, "version": 1}, {"version": 2, "scopes": "x"})
        stale = await store.update_where(engine, {"id": row_id, "version": 1}, {"version": 9, "scopes": "y"})
        rows = await store.find(engine, {"id": row_id})
        assert first == 1 and stale == 0
        assert rows[0]["version"] == 2 and rows[0]["scopes"] == "x"

    async def test_a_lease_claim_on_a_free_lease_wins_once(self, setup):
        from datetime import timedelta
        from kirak.integrations import refresh
        engine, _ = setup
        values = {**_connection(), **store.sealed({"access_token": "a"}, USER, "github", "42", {}), "version": 1,
                  "refresh_lease_until": EPOCH}
        row_id = await store.save(engine, None, values)
        module = _module(engine)
        assert await refresh._claim(module, row_id, 1) is True
        assert await refresh._claim(module, row_id, 1) is False
        rows = await store.find(engine, {"id": row_id})
        assert rows[0]["refresh_lease_until"] > datetime(2026, 1, 1)
        assert timedelta(seconds=refresh.LEASE_SECONDS) > timedelta(0)

    async def test_a_disconnect_deletes_the_row(self, setup):
        engine, _ = setup
        values = {**_connection(), **store.sealed({"access_token": "a"}, USER, "github", "42", {}), "version": 1}
        row_id = await store.save(engine, None, values)
        await store.remove(engine, row_id)
        assert await store.count(engine, {"integration": "github"}) == 0


class TestRefreshExpiry:
    async def test_refresh_expires_at_round_trips(self, setup):
        """The new column stores and reads back a datetime on every engine."""
        engine, _ = setup
        when = datetime(2026, 12, 28, 10, 0)
        creds = {"access_token": "a", "refresh_token": "r"}
        values = {**_connection(refresh_expires_at=when), **store.sealed(creds, USER, "github", "42", {}), "version": 1}
        row_id = await store.save(engine, None, values)
        rows = await store.find(engine, {"id": row_id})
        assert rows[0]["refresh_expires_at"] == when

    async def test_sites_round_trip(self, setup):
        """The sites list (JSON) and the active site id store and read back on every engine."""
        import json
        engine, _ = setup
        sites = [{"id": "s1", "label": "One", "values": {"cloud_id": "a" * 36}},
                 {"id": "s2", "label": "Two", "values": {"cloud_id": "b" * 36}}]
        creds = {"access_token": "a"}
        values = {**_connection(sites=sites, site_id="s2"), **store.sealed(creds, USER, "github", "42", {}), "version": 1}
        row_id = await store.save(engine, None, values)
        row = (await store.find(engine, {"id": row_id}))[0]
        stored = row["sites"] if isinstance(row["sites"], list) else json.loads(row["sites"])
        assert stored == sites and row["site_id"] == "s2"

    async def test_an_app_token_row_has_no_user_and_is_found_by_is_null(self, setup):
        """user_id may be empty, and user_id__is_null finds only such rows (not every row)."""
        engine, _ = setup
        app = {**_connection(user_id=None, account_id=""), **store.sealed({"access_token": "app"}, None, "github", "",
                                                                         {}), "version": 1}
        app_id = await store.save(engine, None, app)
        user = {**_connection(), **store.sealed({"access_token": "u"}, USER, "github", "42", {}), "version": 1}
        await store.save(engine, None, user)
        rows = await store.find(engine, {"integration": "github", "user_id__is_null": True})
        assert [row["id"] for row in rows] == [app_id]
        assert store.read_credentials(rows[0])["access_token"] == "app"


class TestWebhookEvents:
    async def test_a_repeated_delivery_is_refused_by_the_unique_key(self, setup):
        engine, _ = setup
        module = _module(engine)
        first = await webhook._record(module, "github", "d-1", "issues.opened", {"action": "opened"}, None, True)
        second = await webhook._record(module, "github", "d-1", "issues.opened", {"action": "opened"}, None, True)
        assert first is not None and second is None

    async def test_events_older_than_the_retention_are_deleted(self, setup):
        from datetime import timedelta
        engine, _ = setup
        module = _module(engine)
        await webhook._record(module, "github", "old", "issues.opened", {}, None, True)
        with as_system():
            rows = [store.as_datetimes(row) for row in (await engine.fetch("integration_webhook_events", limit=10))["data"]]
        assert len(rows) == 1
        old = rows[0]["received_at"] - timedelta(days=30)
        with as_system():
            await engine.update("integration_webhook_events", {"id": rows[0]["id"]}, {"received_at": old})
        assert await webhook.prune_events(module, 7) == 1

    async def test_the_lease_claim_and_the_sweep_query_work_on_the_database(self, setup):
        """One conditional update takes an event; the sweep's status__in / lease_until__lt / attempts__lt
        filters find a lost one."""
        from datetime import timedelta
        engine, _ = setup
        module = _module(engine)
        row_id = await webhook._record(module, "github", "lease-1", "issues.opened", {}, None, True)
        now = webhook.utc_now()
        held = {"id": row_id, "status": "processing", "lease_until__lt": now}
        assert await webhook._claim(module, held) is False  # the first run still holds it
        sweep = {"status__in": ["processing", "failed"], "lease_until__lt": now, "attempts__lt": 5}
        assert await webhook._fetch_events(module, sweep, 10) == []
        await webhook._update_events(module, {"id": row_id}, {"lease_until": now - timedelta(seconds=5)})
        found = await webhook._fetch_events(module, sweep, 10)
        assert [row["id"] for row in found] == [row_id]
        assert await webhook._claim(module, held) is True
        assert await webhook._claim(module, held) is False  # a second worker loses
        skipped = await webhook._record(module, "github", "none-1", "issues.closed", {}, None, False)
        assert (await webhook._fetch_events(module, {"id": skipped}, 1))[0]["status"] == "skipped"
