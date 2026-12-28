# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import pytest
from unittest.mock import MagicMock

from kirak.core.operations.fetch import _fetch
from kirak.core.exceptions import NotFoundError, PermissionDenied


@pytest.mark.asyncio
async def test_fetch_unknown_model_raises_not_found():
    kirak = MagicMock()
    kirak.models = {}
    kirak.logger = MagicMock()
    with pytest.raises(NotFoundError):
        await _fetch(kirak, "ghosts", {}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_fetch_no_readable_fields_raises_permission_denied():
    kirak = MagicMock()
    kirak.models = {"posts": {"table_name": "posts", "fields": {"secret": {"type": "string"}},
                              "access": {"fetch": [{"role": "admin"}]}}}
    kirak.logger = MagicMock()
    with pytest.raises(PermissionDenied):
        await _fetch(kirak, "posts", {}, {"role": "user", "token": None})
