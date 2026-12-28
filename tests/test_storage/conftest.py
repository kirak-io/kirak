# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Storage refuses guests, so in-process calls in these tests run as the system identity."""

import pytest

from kirak.catalog.specs.storage import OPERATIONS
from tests.operation_results import answers_match_their_results, wrap_operations

# Every successful answer a storage test gets must match its operation's declared result
wrap_operations("kirak.storage.storage", OPERATIONS, "kirak.storage.operations")


@pytest.fixture(autouse=True)
def _answers_match_their_results(request):
    yield from answers_match_their_results(request)

from kirak.core.context import reset_user_context, set_user_context

SYSTEM_USER = {"role": "system", "user_id": None, "token": None}


@pytest.fixture()
def as_system():
    token = set_user_context(SYSTEM_USER)
    yield SYSTEM_USER
    reset_user_context(token)
