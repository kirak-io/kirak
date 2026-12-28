# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import inspect
import pytest
from unittest.mock import MagicMock
from kirak.core.operations.update import _update
from kirak.core.operations.upsert import _upsert
from kirak.core.exceptions import NotFoundError, PermissionDenied, ValidationError
from tests.test_core._contract_helpers import fake_kirak


def test_update_upsert_accept_conn():
    assert "conn" in inspect.signature(_update).parameters
    assert "conn" in inspect.signature(_upsert).parameters


@pytest.mark.asyncio
async def test_update_unknown_model_raises():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _update(k, "ghosts", {"data": {}, "where": {"id": 1}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_upsert_unknown_model_raises():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _upsert(k, "ghosts", {"data": {"x": 1}}, {"role": "user", "token": None})


_UPDATE_CFG = {"table": "widgets", "schema": {"name": {"type": "string"}},
               "access": {"update": [{"role": "*"}]}}


@pytest.mark.asyncio
async def test_update_empty_data_is_validation_error():
    k = fake_kirak({"widgets": _UPDATE_CFG})
    with pytest.raises(ValidationError):
        await _update(k, "widgets", {"data": {}, "where": {"id": 1}},
                      {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_update_without_where_is_validation_error():
    k = fake_kirak({"widgets": _UPDATE_CFG})
    with pytest.raises(ValidationError):
        await _update(k, "widgets", {"data": {"name": "x"}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_upsert_missing_required_field_is_validation_error():
    """Like create: a required field left out reached the database's NOT NULL constraint (500)."""
    cfg = {"table": "settings",
           "schema": {"key": {"type": "string", "unique": True, "required": True},
                      "value": {"type": "string", "required": True}, "note": {"type": "string"}},
           "access": {"upsert": [{"role": "admin"}]}}
    k = fake_kirak({"settings": cfg})
    with pytest.raises(ValidationError, match="value"):
        await _upsert(k, "settings", {"where": {"key": "theme"}, "data": {"note": "n"}}, {"role": "admin", "token": None})


# ---------------------------------------------------------------------------
# A simple-equality ownership claim missing from the token must refuse
# the write, not inject NULL into the pinned column. Exercises upsert's own
# insert path (a unique field in the payload, so it does not delegate to
# _create), not just the create rule's.
# ---------------------------------------------------------------------------

_TENANT_SETTINGS = {
    "table": "tenant_settings",
    "id_type": "integer",  # the fake cursor answers lastrowid
    "schema": {
        "slug": {"type": "string", "unique": True, "required": True},
        "value": {"type": "string"},
        "tenant_id": {"type": "integer"},
    },
    "access": {
        "create": [{"role": "user", "condition": "tenant_id = {tenant_id}"}],
        "upsert": [{"role": "user", "condition": "tenant_id = {tenant_id}"}],
    },
}


@pytest.mark.asyncio
async def test_upsert_refuses_when_the_ownership_claim_is_missing():
    k = fake_kirak({"tenant_settings": _TENANT_SETTINGS})
    with pytest.raises(PermissionDenied, match="tenant_id"):
        await _upsert(k, "tenant_settings", {"where": {"slug": "theme"}, "data": {"value": "dark"}},
                      {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_upsert_succeeds_when_the_ownership_claim_is_present(monkeypatch):
    from tests.test_core import _contract_helpers
    monkeypatch.setattr(_contract_helpers._FakeCursor, "lastrowid", 1, raising=False)
    k = fake_kirak({"tenant_settings": _TENANT_SETTINGS})
    result = await _upsert(k, "tenant_settings", {"where": {"slug": "theme"}, "data": {"value": "dark"}},
                           {"role": "user", "tenant_id": 9, "token": None})
    assert result["statusCode"] == 200


@pytest.mark.asyncio
async def test_upsert_writes_a_json_fields_list_as_json_text(monkeypatch):
    """Like create and update: a list or dict reached the MySQL driver as is, which cannot bind
    a list ("expected tuple, got list"), so every upsert of a json field failed there."""
    from tests.test_core import _contract_helpers
    sent = []

    async def execute(self, sql, params=None):
        sent.append(params)
    monkeypatch.setattr(_contract_helpers._FakeCursor, "execute", execute)
    monkeypatch.setattr(_contract_helpers._FakeCursor, "lastrowid", 1, raising=False)
    cfg = {"table": "prefs", "id_type": "integer",
           "schema": {"key": {"type": "string", "unique": True, "required": True},
                      "items": {"type": "json"}, "extra": {"type": "json"}},
           "access": {"upsert": [{"role": "admin"}], "create": [{"role": "admin"}]}}
    k = fake_kirak({"prefs": cfg})
    await _upsert(k, "prefs", {"where": {"key": "a"}, "data": {"items": [{"id": "x", "name": "caf\u00e9"}], "extra": {"on": True}}},
                  {"role": "admin", "token": None})
    assert sent[-1] == ("a", '[{"id": "x", "name": "caf\u00e9"}]', '{"on": true}')
