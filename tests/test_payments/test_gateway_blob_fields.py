# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The raw gateway blobs on Kirak's payment models (webhook payloads, refund summaries,
provider metadata) are read by admin and system only. A user who may read their own row
gets the row without them; Kirak's payment code reads them as system."""
import json
from pathlib import Path

import pytest

from kirak.core.context import as_system, user_context
from tests.db_engines import sqlite_engine

PAYMENTS = json.loads((Path(__file__).parents[2] / "kirak" / "payments" / "payments_models.json").read_text())
GATEWAY_BLOBS = {
    "transactions": ["ipn_dump", "refunded_meta"],
    "merchant_accounts": ["account_meta"],
    "refunds": ["meta"],
    "payment_customers": ["meta"],
    "payment_methods": ["meta"],
}
# The app's own data on a transaction stays readable by its owner.
APP_BLOBS = {"transactions": ["payment_meta"]}
OWNER = "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0001"
USER = {"role": "user", "user_id": OWNER}
ADMIN = {"role": "admin", "user_id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f0003"}
SYSTEM = {"role": "system"}
BLOB = {"gateway": "payload"}


def _row(model):
    row = {}
    for field, spec in PAYMENTS[model]["schema"].items():
        if spec.get("type") == "json":
            row[field] = BLOB
        elif spec.get("required"):
            row[field] = 1 if spec.get("type") in ("integer", "decimal") else f"{field}-1"
    row["user_id"] = OWNER
    if model == "refunds":
        row["transaction_id"] = OWNER
    return row


@pytest.fixture
async def kirak(tmp_path):
    engine = await sqlite_engine(tmp_path / "kirak.db", {m: PAYMENTS[m] for m in GATEWAY_BLOBS})
    with as_system():
        for model in GATEWAY_BLOBS:
            await engine.create(model, _row(model))
    yield engine
    await engine.db.disconnect()


async def _read(kirak, model, caller):
    with user_context(caller):
        rows = (await kirak.fetch(model, {})).get("data") or []
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("model", sorted(GATEWAY_BLOBS))
def test_each_gateway_blob_is_read_by_admin_and_system_only(model):
    fields = PAYMENTS[model]["access"]["fields"]
    for field in GATEWAY_BLOBS[model]:
        assert fields[field] == {"read": ["admin", "system"]}


@pytest.mark.parametrize("model", ["transactions", "merchant_accounts", "payment_methods"])
async def test_the_owner_reads_their_row_without_the_gateway_blobs(kirak, model):
    row = await _read(kirak, model, USER)
    for field in GATEWAY_BLOBS[model]:
        assert field not in row
    for field in APP_BLOBS.get(model, []):
        assert row[field] == BLOB


@pytest.mark.parametrize("caller", [ADMIN, SYSTEM], ids=["admin", "system"])
@pytest.mark.parametrize("model", sorted(GATEWAY_BLOBS))
async def test_admin_and_system_read_the_gateway_blobs(kirak, model, caller):
    row = await _read(kirak, model, caller)
    for field in GATEWAY_BLOBS[model]:
        assert row[field] == BLOB
