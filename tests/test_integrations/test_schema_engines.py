# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""IN2.8: the connection table is created on MySQL, PostgreSQL and SQLite from the module's model file.
Requires KIRAK_INTEGRATION=1 and tests/docker-compose.yml running for MySQL and PostgreSQL."""
import json
import os
import uuid
from datetime import datetime
from pathlib import Path

import pytest
import pytest_asyncio

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from tests.db_engines import ENGINES, connect_config

pytestmark = pytest.mark.integration

if not os.getenv("KIRAK_INTEGRATION"):
    pytest.skip("KIRAK_INTEGRATION not set", allow_module_level=True)

MODEL = "integration_connections"
MODELS_FILE = Path(__file__).parents[2] / "kirak" / "integrations" / "integrations_models.json"
CONFIG = json.loads(MODELS_FILE.read_text(encoding="utf-8"))[MODEL]


async def _sql(db, statement, params=()):
    async with db.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(statement, params)


@pytest_asyncio.fixture(params=ENGINES)
async def db(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver

    driver = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=2))
    await driver.connect()
    await _sql(driver, f"DROP TABLE IF EXISTS {MODEL}")
    for statement in generate_create_table(MODEL, CONFIG, request.param).split(";\n"):
        if statement.strip():
            await _sql(driver, statement)
    yield request.param, driver
    await _sql(driver, f"DROP TABLE IF EXISTS {MODEL}")
    await driver.disconnect()


async def test_the_table_is_created_and_takes_a_row(db):
    engine, driver = db
    marks = ", ".join(driver.dialect.placeholder(i) for i in range(8))
    await _sql(driver,
               f"INSERT INTO {MODEL} (id, integration, user_id, account_id, status, credentials, version, "
               f"refresh_lease_until) VALUES ({marks})",
               (str(uuid.uuid4()), "github", str(uuid.uuid4()), "acc-1", "active", "enc", 1, datetime(1970, 1, 1)))


EVENTS = "integration_webhook_events"
EVENTS_CONFIG = json.loads(MODELS_FILE.read_text(encoding="utf-8"))[EVENTS]


@pytest_asyncio.fixture(params=ENGINES)
async def events_db(request, tmp_path_factory):
    from kirak.core.database.factory import create_database_driver

    driver = create_database_driver(request.param, connect_config(request.param, tmp_path_factory, pool_max=2))
    await driver.connect()
    await _sql(driver, f"DROP TABLE IF EXISTS {EVENTS}")
    for statement in generate_create_table(EVENTS, EVENTS_CONFIG, request.param).split(";\n"):
        if statement.strip():
            await _sql(driver, statement)
    yield request.param, driver
    await _sql(driver, f"DROP TABLE IF EXISTS {EVENTS}")
    await driver.disconnect()


async def test_the_webhook_events_table_refuses_a_repeated_delivery(events_db):
    engine, driver = events_db
    marks = ", ".join(driver.dialect.placeholder(i) for i in range(7))
    columns = "id, integration, delivery_id, event, status, attempts, received_at"
    row = ("github", "d-1", "issues.opened", "received", 0, datetime(2026, 10, 19))
    await _sql(driver, f"INSERT INTO {EVENTS} ({columns}) VALUES ({marks})", (str(uuid.uuid4()), *row))
    with pytest.raises(Exception):  # a new id: only the delivery repeats
        await _sql(driver, f"INSERT INTO {EVENTS} ({columns}) VALUES ({marks})", (str(uuid.uuid4()), *row))
