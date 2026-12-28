# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import MagicMock
from kirak.core.operations.exists import _exists
from kirak.core.exceptions import NotFoundError, ValidationError
from tests.test_core._contract_helpers import fake_kirak


@pytest.mark.asyncio
async def test_exists_unknown_model_raises_not_found():
    k = MagicMock()
    k.models = {}
    k.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _exists(k, "ghosts", {}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_exists_without_filters_is_validation_error():
    cfg = {"table": "things", "schema": {"name": {"type": "string"}},
           "access": {"exists": [{"role": "*"}]}}
    k = fake_kirak({"things": cfg})
    with pytest.raises(ValidationError):
        await _exists(k, "things", {}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_exists_response_uses_exists_key():
    cfg = {"table": "things", "schema": {"name": {"type": "string"}},
           "access": {"exists": [{"role": "*"}]}}
    k = fake_kirak({"things": cfg})
    result = await _exists(k, "things", {"where": {"name": "x"}}, {"role": "user", "token": None})
    assert result["data"] == {"exists": False}
