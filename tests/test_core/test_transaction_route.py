# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A route of the app's own, defined in on_kirak_ready with @app.post above
@kirak.transaction() (docs/guides/crud-operations.md "In your own route"), on a real app
started with create_kirak_app on SQLite."""
import json
import sqlite3

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from kirak.cli.ddl import generate_create_table
from kirak.core.context import as_system
from kirak.kirak_instance import create_kirak_app

_ACCESS = {op: [{"role": "system"}] for op in ("fetch", "create")}
MODELS = {
    "orders": {"table": "orders", "id_type": "integer", "schema": {"ref": {"type": "string", "max_length": 20}}, "access": _ACCESS},
    "order_items": {"table": "order_items", "id_type": "integer", "schema": {"order_id": {"type": "integer", "required": True}},
                    "access": _ACCESS},
}


class OrderIn(BaseModel):
    ref: str
    fail: bool = False


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIRAK_AUTH_JWT_SECRET_KEY", "test-only-" + "0" * 54)
    monkeypatch.delenv("KIRAK_AUTH_VERIFICATION_KEY", raising=False)  # set empty by other tests
    (tmp_path / "kirak.json").write_text(json.dumps({
        "version": "1.0.0", "title": "transaction route", "modules": [],
        "database": {"type": "sqlite", "name": "app.db"},
    }), encoding="utf-8")
    (tmp_path / "models").mkdir()
    db = sqlite3.connect(tmp_path / "app.db")
    for name, model in MODELS.items():
        (tmp_path / "models" / f"{name}.json").write_text(json.dumps(model), encoding="utf-8")
        for statement in generate_create_table(name, model, "sqlite").split(";\n"):
            if statement.strip():
                db.execute(statement)
    db.commit()
    db.close()

    async def on_kirak_ready(kirak):
        @app.post("/orders")
        @kirak.transaction()
        async def place_order(body: OrderIn):
            with as_system():
                order = await kirak.create("orders", {"ref": body.ref})
                await kirak.create("order_items", {"order_id": order["data"]["id"]})
            if body.fail:
                raise HTTPException(status_code=409, detail="Out of stock")
            return order

    app = create_kirak_app(models_path="./models/", on_kirak_ready=on_kirak_ready)
    with TestClient(app) as test_client:
        yield test_client


def _rows(table):
    db = sqlite3.connect("app.db")
    try:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        db.close()


def test_the_route_commits_when_it_returns(client):
    response = client.post("/orders", json={"ref": "A1"})
    assert response.status_code == 200
    assert response.json()["data"]["id"]
    assert (_rows("orders"), _rows("order_items")) == (1, 1)


def test_an_http_exception_rolls_the_route_back_and_keeps_its_status(client):
    response = client.post("/orders", json={"ref": "B2", "fail": True})
    assert response.status_code == 409
    assert response.json()["message"] == "Out of stock"
    assert (_rows("orders"), _rows("order_items")) == (0, 0)


def test_the_route_keeps_its_request_body_validation(client):
    response = client.post("/orders", json={"fail": True})  # no ref
    assert response.status_code == 400  # Kirak answers request validation errors with 400
    assert _rows("orders") == 0
