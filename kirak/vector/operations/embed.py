# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Embedding operations: embed (one query text) and embed_batch (several documents)."""

from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response

from ._common import (
    authorize_reader, embed_query_text, embed_texts, optional_str, require_params, require_str,
    require_str_list,
)


async def _embed(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_reader(current_user)
    params = require_params(params)
    text = require_str(params, "text")

    embedding = await embed_query_text(vector, optional_str(params, "provider"), text)
    return create_success_response(data={"embedding": embedding, "dimensions": len(embedding)})


async def _embed_batch(vector, model_name: str, params: Optional[Dict[str, Any]] = None, current_user=None) -> Dict[str, Any]:
    authorize_reader(current_user)
    params = require_params(params)
    texts = require_str_list(params, "texts")

    embeddings = await embed_texts(vector, optional_str(params, "provider"), texts)
    return create_success_response(data={"embeddings": embeddings, "dimensions": len(embeddings[0])})
