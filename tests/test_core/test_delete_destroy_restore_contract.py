# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import inspect
import pytest
from unittest.mock import MagicMock
from kirak.core.operations.delete import _delete
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.restore import _restore
from kirak.core.exceptions import NotFoundError, ValidationError
from tests.test_core._contract_helpers import fake_kirak


def test_all_accept_conn():
    for fn in (_delete, _destroy, _restore):
        assert "conn" in inspect.signature(fn).parameters


@pytest.mark.asyncio
async def test_delete_unknown_model_raises():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _delete(k, "ghosts", {"where": {"id": 1}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_destroy_unknown_model_raises():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _destroy(k, "ghosts", {"where": {"id": 1}}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_restore_unknown_model_raises():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _restore(k, "ghosts", {"data": {"x": 1}, "where": {"id": 1}}, {"role": "user", "token": None})


_DELETE_CFG = {"table_name": "widgets", "soft_delete": True,
               "fields": {"name": {"type": "string"}},
               "access": {"delete": [{"role": "*"}], "destroy": [{"role": "*"}]}}


@pytest.mark.asyncio
async def test_delete_without_filters_is_validation_error():
    k = fake_kirak({"widgets": _DELETE_CFG})
    with pytest.raises(ValidationError):
        await _delete(k, "widgets", {}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_destroy_without_filters_is_validation_error():
    k = fake_kirak({"widgets": _DELETE_CFG})
    with pytest.raises(ValidationError):
        await _destroy(k, "widgets", {}, {"role": "user", "token": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,soft_delete", [(_delete, True), (_destroy, False)])
async def test_a_filter_that_matches_nothing_reports_zero(operation, soft_delete):
    """It answered `data: {}`, so an MCP tool (or a client) could not tell nothing happened."""
    config = {"table": "widgets", "soft_delete": soft_delete, "schema": {"name": {"type": "string"}},
              "access": {"fetch": [{"role": "*"}], "delete": [{"role": "*"}], "destroy": [{"role": "*"}]}}
    k = fake_kirak({"widgets": config})
    result = await operation(k, "widgets", {"where": {"name": "nope"}}, {"role": "user", "token": None})
    assert result["data"] == {"deleted_count": 0}
    assert result["message"] == "Not deleted"
