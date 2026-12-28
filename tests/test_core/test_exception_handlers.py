# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from fastapi import Body, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from kirak.kirak_instance import create_app
from kirak.core.exceptions import PermissionDenied


class Address(BaseModel):
    city: str


class Signup(BaseModel):
    email: str
    password: str
    address: Address | None = None
    tags: list[Address] = []


@pytest.fixture()
def client():
    app = create_app(title="t")

    @app.post("/signup")
    async def signup(body: Signup):
        return {"ok": True}

    @app.post("/many")
    async def many(body: list[Address] = Body(...)):
        return {"ok": True}

    @app.get("/boom-kirak")
    async def boom_kirak():
        raise PermissionDenied("nope", resource="posts")

    @app.get("/boom-http")
    async def boom_http():
        raise HTTPException(status_code=404, detail="missing")

    @app.get("/boom-unhandled")
    async def boom_unhandled():
        raise RuntimeError("secret internal detail")

    @app.get("/boom-422")
    async def boom_422():
        raise HTTPException(status_code=422, detail="'checks' must be a non-empty list")

    @app.get("/boom-409")
    async def boom_409():
        raise HTTPException(status_code=409, detail="already exists")

    return TestClient(app, raise_server_exceptions=False)


def test_kirak_exception_renders_envelope(client):
    r = client.get("/boom-kirak")
    assert r.status_code == 403
    b = r.json()
    assert b["statusCode"] == 403
    assert b["status"] == "error"
    assert b["error"] == "PERMISSION_DENIED"
    assert b["details"] == {"resource": "posts"}
    assert "token" not in b


def test_http_exception_renders_envelope(client):
    r = client.get("/boom-http")
    assert r.status_code == 404
    b = r.json()
    assert b["statusCode"] == 404
    assert b["status"] == "error"
    assert b["message"] == "missing"
    assert "detail" not in b


def test_http_422_is_a_validation_error(client):
    """Routes that refuse a request with HTTPException(422) (monitoring alerts, scheduler,
    custom routes) answered the catch-all HTTP_ERROR."""
    r = client.get("/boom-422")
    assert r.status_code == 422
    b = r.json()
    assert b["statusCode"] == 422
    assert b["error"] == "VALIDATION_ERROR"
    assert b["message"] == "'checks' must be a non-empty list"


def test_unmapped_http_status_keeps_http_error(client):
    r = client.get("/boom-409")
    assert r.status_code == 409
    assert r.json()["error"] == "HTTP_ERROR"


def test_unhandled_exception_is_sanitized_500(client):
    r = client.get("/boom-unhandled")
    assert r.status_code == 500
    b = r.json()
    assert b["statusCode"] == 500
    assert b["error"] == "INTERNAL_ERROR"
    assert "secret internal detail" not in r.text


def _fields(response):
    return {f["field"]: f for f in response.json()["details"]["fields"]}


def test_a_wrong_type_names_the_field(client):
    r = client.post("/signup", json={"email": 5, "password": "x"})
    assert r.status_code == 400
    b = r.json()
    assert b["error"] == "VALIDATION_ERROR"
    assert b["data"] is None
    assert b["message"] == "Request validation failed: 1 invalid field"
    field = _fields(r)["email"]
    assert field["code"] == "string_type"
    assert field["message"] == "Input should be a valid string"


def test_every_invalid_field_is_listed(client):
    r = client.post("/signup", json={"email": 5})
    b = r.json()
    assert b["message"] == "Request validation failed: 2 invalid fields"
    assert set(_fields(r)) == {"email", "password"}
    assert _fields(r)["password"]["code"] == "missing"


def test_nested_and_list_paths_are_dotted(client):
    r = client.post("/signup", json={"email": "a", "password": "x", "address": {"city": 1},
                                     "tags": [{"city": "ok"}, {"city": 2}]})
    assert set(_fields(r)) == {"address.city", "tags.1.city"}


def test_the_input_value_is_never_returned(client):
    r = client.post("/signup", json={"email": "a", "password": ["hunter2-secret"]})
    assert r.status_code == 400
    assert "hunter2-secret" not in r.text


def test_a_body_that_is_not_json_is_invalid_json(client):
    r = client.post("/signup", content="{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400
    b = r.json()
    assert b["error"] == "INVALID_JSON"
    assert b["message"] == "Request body must be valid JSON"
    assert "details" not in b


def test_a_missing_body_lists_the_body_field(client):
    r = client.post("/signup")
    assert r.status_code == 400
    assert "body" in _fields(r)


def test_at_most_twenty_fields_are_listed(client):
    r = client.post("/many", json=[{"city": 1}] * 25)
    b = r.json()
    assert b["message"] == "Request validation failed: 25 invalid fields"
    assert len(b["details"]["fields"]) == 20
