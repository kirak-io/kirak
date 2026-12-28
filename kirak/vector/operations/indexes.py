# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Index management operations: create_index, delete_index, list_indexes, describe_index."""

from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response

from ._common import (
    DEFAULT_METRIC, METRICS, STORE_ERROR, authorize_reader, authorize_writer, call_provider,
    invalid, optional_str, positive_int, require_params, require_str,
)


async def _create_index(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_writer(current_user)
    params = require_params(params)
    name = require_str(params, "name")
    dimensions = positive_int(params, "dimensions")
    metric = params.get("metric", DEFAULT_METRIC)
    if metric not in METRICS:
        raise invalid(f"'metric' must be one of: {', '.join(METRICS)}", "metric")

    store = vector._get_store_provider(optional_str(params, "provider"))
    description = await call_provider(vector, STORE_ERROR, store.create_index(name, dimensions, metric))
    vector._index_dimensions.pop((store.instance_name, name), None)
    return create_success_response(data=description)


async def _delete_index(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_writer(current_user)
    params = require_params(params)
    name = require_str(params, "name")

    store = vector._get_store_provider(optional_str(params, "provider"))
    await call_provider(vector, STORE_ERROR, store.delete_index(name))
    vector._index_dimensions.pop((store.instance_name, name), None)
    return create_success_response(data={"name": name, "deleted": True})


async def _list_indexes(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_reader(current_user)
    params = params or {}

    store = vector._get_store_provider(optional_str(params, "provider"))
    indexes = await call_provider(vector, STORE_ERROR, store.list_indexes())
    return create_success_response(data={"indexes": indexes})


async def _describe_index(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_reader(current_user)
    params = require_params(params)
    name = require_str(params, "name")

    store = vector._get_store_provider(optional_str(params, "provider"))
    description = await call_provider(vector, STORE_ERROR, store.describe_index(name))
    return create_success_response(data=description)
