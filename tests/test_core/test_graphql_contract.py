# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Contract tests for GraphQL whole-request failure.

GraphQL must fail the WHOLE request on any error, propagating a
KirakException (or subclass) that the canonical error handler renders as
the unified envelope. No error path may return HTTP 200 with an error
body, and no unexpected exception may be swallowed.
"""
import pytest
from unittest.mock import MagicMock

from kirak.core.operations.graphql import _graphql
from kirak.core.exceptions import KirakException, ValidationError, PermissionDenied, NotFoundError


@pytest.mark.asyncio
async def test_graphql_missing_query_raises_validation_error():
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {}
    with pytest.raises(ValidationError):
        await _graphql(kirak, "graphql", {"query": ""}, {"role": "user", "token": None})


@pytest.mark.asyncio
async def test_graphql_access_denied_raises_permission_denied():
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {
        "secrets": {
            "table_name": "secrets",
            "schema": {"v": {"type": "string"}},
            "access": {"search": [{"role": "admin"}]},
        }
    }
    with pytest.raises(PermissionDenied):
        await _graphql(
            kirak, "graphql", {"query": "{ secrets { v } }"}, {"role": "user", "token": None}
        )


@pytest.mark.asyncio
async def test_graphql_unknown_model_raises_not_found():
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {}
    with pytest.raises(NotFoundError):
        await _graphql(
            kirak, "graphql", {"query": "{ nope { id } }"}, {"role": "user", "token": None}
        )


@pytest.mark.asyncio
async def test_graphql_unknown_mutation_stays_validation_error():
    """A mutation naming an unknown model is indistinguishable from a typo'd
    mutation verb, so it stays VALIDATION_ERROR ('Unknown mutation'), not 404."""
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {}
    with pytest.raises(ValidationError):
        await _graphql(
            kirak,
            "graphql",
            {"query": 'mutation { create_ghost(data: {name: "x"}) { id } }'},
            {"role": "user", "token": None},
        )


@pytest.mark.asyncio
async def test_graphql_unexpected_error_wrapped_as_internal_500(monkeypatch):
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {"x": {"table_name": "x", "fields": {}}}

    def _boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(
        "kirak.core.operations.graphql.KirakGraphQLTranslator.translate_to_operations", _boom
    )
    with pytest.raises(KirakException) as exc:
        await _graphql(
            kirak, "graphql", {"query": "{ x { id } }"}, {"role": "user", "token": None}
        )
    assert exc.value.status_code == 500
    assert exc.value.code == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_graphql_operation_failure_fails_whole_request(monkeypatch):
    """A per-operation failure must raise, never land a partial data slot."""
    kirak = MagicMock()
    kirak.logger = MagicMock()
    kirak.models = {
        "posts": {
            "table_name": "posts",
            "fields": {"title": {"type": "string"}},
            "access": {"search": [{"role": "user"}]},
        }
    }

    async def _fail(*a, **k):
        raise ValidationError("boom in fetch")

    monkeypatch.setattr("kirak.core.operations.graphql._graphql_fetch", _fail)
    with pytest.raises(KirakException):
        await _graphql(
            kirak, "graphql", {"query": "{ posts { title } }"}, {"role": "user", "token": None}
        )
