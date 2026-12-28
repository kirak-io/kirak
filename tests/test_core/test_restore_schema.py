# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The restore tool schema (MCP tools, AI agent tools) required `data`, which restore
takes as optional; `{"where": {"id": 3}}` was refused with INVALID_ARGUMENTS."""
from jsonschema import Draft7Validator

from kirak.core.model_schemas import model_fields, operation_input_schema

MODEL = {"table": "orders", "id_type": "integer", "soft_delete": True, "schema": {"status": {"type": "string"}}}


def _errors(operation, arguments):
    schema = operation_input_schema(model_fields(MODEL), operation)
    return list(Draft7Validator(schema).iter_errors(arguments))


def test_restore_needs_only_where():
    assert _errors("restore", {"where": {"id": 3}}) == []
    assert _errors("restore", {"where": {"id": 3}, "data": {"status": "open"}}) == []
    assert _errors("restore", {"data": {"status": "open"}})  # where is still required


def test_update_still_needs_data():
    assert _errors("update", {"where": {"id": 3}})
