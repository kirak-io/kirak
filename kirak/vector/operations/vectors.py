# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Vector data operations: upsert, delete, fetch, search."""

from typing import Any, Dict, List, Optional

from kirak.core.error_response import create_success_response

from ._common import (
    DEFAULT_TOP_K, STORE_ERROR, authorize_reader, authorize_writer, call_provider, check_dimensions,
    embed_query_text, embed_texts, invalid, is_vector, optional_dict, optional_str, positive_int, require_params,
    require_str, require_str_list,
)


def _parse_items(params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Validate upsert items: an id, exactly one of values/text, optional metadata."""
    items = params.get("vectors")
    if not isinstance(items, list) or not items:
        raise invalid("'vectors' must be a non-empty list", "vectors")
    for position, item in enumerate(items):
        field = f"vectors[{position}]"
        if not isinstance(item, dict):
            raise invalid(f"'{field}' must be an object", field)
        if not isinstance(item.get("id"), str) or not item["id"]:
            raise invalid(f"'{field}.id' must be a non-empty string", f"{field}.id")
        has_values = item.get("values") is not None
        has_text = item.get("text") is not None
        if has_values == has_text:
            raise invalid(f"'{field}' needs exactly one of 'values' or 'text'", field)
        if has_values and not is_vector(item["values"]):
            raise invalid(f"'{field}.values' must be a non-empty list of numbers", f"{field}.values")
        if has_text and (not isinstance(item["text"], str) or not item["text"]):
            raise invalid(f"'{field}.text' must be a non-empty string", f"{field}.text")
        if item.get("metadata") is not None and not isinstance(item["metadata"], dict):
            raise invalid(f"'{field}.metadata' must be an object", f"{field}.metadata")
    return items


async def _upsert(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_writer(current_user)
    params = require_params(params)
    index = require_str(params, "index")
    items = _parse_items(params)
    namespace = optional_str(params, "namespace")
    store = vector._get_store_provider(optional_str(params, "provider"))

    text_positions = [i for i, item in enumerate(items) if item.get("text") is not None]
    embeddings = []
    if text_positions:
        texts = [items[i]["text"] for i in text_positions]
        embeddings = await embed_texts(vector, optional_str(params, "embedding_provider"), texts)
    embedded = dict(zip(text_positions, embeddings))

    records = [
        {
            "id": item["id"],
            "values": embedded.get(i, item.get("values")),
            "metadata": item.get("metadata"),
        }
        for i, item in enumerate(items)
    ]
    await check_dimensions(vector, store, index, [r["values"] for r in records])
    result = await call_provider(vector, STORE_ERROR, store.upsert(index, records, namespace=namespace))
    return create_success_response(data=result)


async def _delete(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_writer(current_user)
    params = require_params(params)
    index = require_str(params, "index")
    ids = require_str_list(params, "ids") if params.get("ids") is not None else None
    filter_ = optional_dict(params, "filter")
    # Exactly one: a bare delete could clear a whole index, and stores treat ids and filter as
    # mutually exclusive (Pinecone) or support ids only (S3 Vectors).
    if (ids is None) == (not filter_):
        raise invalid("Pass exactly one of 'ids' or a non-empty 'filter'", "ids")

    store = vector._get_store_provider(optional_str(params, "provider"))
    result = await call_provider(
        vector, STORE_ERROR,
        store.delete(index, ids=ids, filter=filter_, namespace=optional_str(params, "namespace")),
    )
    return create_success_response(data=result)


async def _fetch(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_reader(current_user)
    params = require_params(params)
    index = require_str(params, "index")
    ids = require_str_list(params, "ids")

    store = vector._get_store_provider(optional_str(params, "provider"))
    found = await call_provider(
        vector, STORE_ERROR, store.fetch(index, ids, namespace=optional_str(params, "namespace"))
    )
    return create_success_response(data={"vectors": found})


async def _search(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    """
    Find the stored vectors most similar to a query. Pass either "vector" (a list of numbers)
    or "text" (embedded with the embedding provider) plus "index"; optional "top_k" (default 10),
    "filter" (metadata filter), "namespace", "provider" and "embedding_provider".
    """
    authorize_reader(current_user)
    params = require_params(params)
    index = require_str(params, "index")
    top_k = positive_int(params, "top_k", DEFAULT_TOP_K)
    filter_ = optional_dict(params, "filter")

    has_vector = params.get("vector") is not None
    has_text = params.get("text") is not None
    if has_vector == has_text:
        raise invalid("Pass exactly one of 'vector' or 'text'", "vector")
    if has_vector and not is_vector(params["vector"]):
        raise invalid("'vector' must be a non-empty list of numbers", "vector")

    store = vector._get_store_provider(optional_str(params, "provider"))
    if has_text:
        text = require_str(params, "text")
        query_vector = await embed_query_text(vector, optional_str(params, "embedding_provider"), text)
    else:
        query_vector = params["vector"]

    await check_dimensions(vector, store, index, [query_vector])
    matches = await call_provider(
        vector, STORE_ERROR,
        store.query(index, query_vector, top_k=top_k, filter=filter_,
                    namespace=optional_str(params, "namespace")),
    )
    return create_success_response(data={"matches": matches})
