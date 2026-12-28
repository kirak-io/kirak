# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
import inspect
from unittest.mock import MagicMock

from kirak.core.operations.create import _create, _bulk_create
from kirak.core.exceptions import NotFoundError, PermissionDenied, ValidationError
from tests.test_core._contract_helpers import fake_kirak


def test_create_accepts_conn_kwarg():
    assert "conn" in inspect.signature(_create).parameters
    assert "conn" in inspect.signature(_bulk_create).parameters


@pytest.mark.asyncio
async def test_create_unknown_model_raises_not_found():
    kirak = MagicMock(); kirak.models = {}; kirak.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _create(kirak, "ghosts", {"data": {}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_create_empty_data_is_validation_error():
    cfg = {"table": "widgets", "schema": {"name": {"type": "string"}},
           "access": {"create": [{"role": "*"}]}}
    k = fake_kirak({"widgets": cfg})
    with pytest.raises(ValidationError):
        await _create(k, "widgets", {"data": {}}, {"role": "user", "token": None})


_POSTS = {"table": "posts",
          "schema": {"title": {"type": "string", "required": True},
                     "user_id": {"type": "integer", "required": True},
                     "status": {"type": "string", "required": True, "default": "draft"}},
          "access": {"create": [{"role": "user"}]}}


@pytest.mark.asyncio
async def test_create_missing_required_field_is_validation_error():
    """A required field left out of the payload was never checked, so the INSERT hit the
    database's NOT NULL constraint and came back as a 500 DATABASE_ERROR."""
    k = fake_kirak({"posts": _POSTS})
    with pytest.raises(ValidationError, match="user_id"):
        await _create(k, "posts", {"data": {"title": "Hello"}}, {"role": "user", "user_id": 7, "token": None})


@pytest.mark.asyncio
async def test_create_required_field_with_default_or_injected_owner_is_fine(monkeypatch):
    from tests.test_core import _contract_helpers
    monkeypatch.setattr(_contract_helpers._FakeCursor, "lastrowid", 1, raising=False)
    owned = dict(_POSTS, access={"create": [{"role": "user", "condition": "user_id = {user_id}"}]})
    k = fake_kirak({"posts": owned})
    # user_id comes from the ownership condition and status from its default: no error before the INSERT.
    result = await _create(k, "posts", {"data": {"title": "Hello"}}, {"role": "user", "user_id": 7, "token": None})
    assert result["statusCode"] == 200


@pytest.mark.asyncio
async def test_bulk_create_reports_missing_required_field_per_record():
    k = fake_kirak({"posts": _POSTS})
    with pytest.raises(ValidationError) as caught:
        await _bulk_create(k, "posts", [{"title": "A"}, {"title": "B"}],
                           {"role": "user", "user_id": 7, "token": None})
    failed = caught.value.details["failed_records"]
    assert len(failed) == 2 and all("user_id" in f["error"] for f in failed)


# ---------------------------------------------------------------------------
# A simple-equality ownership claim missing from the token must refuse
# the write, not inject NULL into the pinned column.
# ---------------------------------------------------------------------------

_TENANT_DOCS = {"table": "tenant_docs",
                "schema": {"title": {"type": "string", "required": True},
                           "tenant_id": {"type": "integer", "required": False}},
                "access": {"create": [{"role": "user", "condition": "tenant_id = {tenant_id}"}]}}


@pytest.mark.asyncio
async def test_create_refuses_when_the_ownership_claim_is_missing():
    k = fake_kirak({"tenant_docs": _TENANT_DOCS})
    with pytest.raises(PermissionDenied, match="tenant_id"):
        await _create(k, "tenant_docs", {"data": {"title": "new"}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_create_succeeds_when_the_ownership_claim_is_present(monkeypatch):
    from tests.test_core import _contract_helpers
    monkeypatch.setattr(_contract_helpers._FakeCursor, "lastrowid", 1, raising=False)
    k = fake_kirak({"tenant_docs": _TENANT_DOCS})
    result = await _create(k, "tenant_docs", {"data": {"title": "new"}},
                           {"role": "user", "tenant_id": 9, "token": None})
    assert result["statusCode"] == 200


@pytest.mark.asyncio
async def test_bulk_create_refuses_the_whole_batch_when_the_claim_is_missing():
    k = fake_kirak({"tenant_docs": _TENANT_DOCS})
    with pytest.raises(PermissionDenied, match="tenant_id"):
        await _bulk_create(k, "tenant_docs", [{"title": "A"}, {"title": "B"}],
                           {"role": "user", "token": None})


# A model that deliberately treats a NULL owner as
# reachable: a guest with no `user_id` claim still creates the row, because the fetch
# rule explicitly covers `user_id IS NULL` -- this is a shared row by design, not an
# orphan, and must NOT be refused by the check above.
_GUEST_SHARED = {
    "table": "guest_shared",
    "schema": {"body": {"type": "string", "required": True},
               "user_id": {"type": "integer", "required": False}},
    "access": {
        "create": [{"role": "*", "condition": "user_id = {user_id}"}],
        "fetch": [{"role": "*", "condition": "user_id = {user_id} OR user_id IS NULL"}],
    },
}


@pytest.mark.asyncio
async def test_create_allows_a_missing_claim_when_the_fetch_rule_covers_null(monkeypatch):
    from tests.test_core import _contract_helpers
    monkeypatch.setattr(_contract_helpers._FakeCursor, "lastrowid", 1, raising=False)
    k = fake_kirak({"guest_shared": _GUEST_SHARED})
    result = await _create(k, "guest_shared", {"data": {"body": "hi"}}, {"role": "guest", "token": None})
    assert result["statusCode"] == 200
