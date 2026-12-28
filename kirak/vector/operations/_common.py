# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Caller checks, parameter checks and provider-call wrapping shared by the vector operations."""

from typing import Any, Awaitable, Dict, List, Optional

from kirak.core.access_levels import ADMIN_ROLES
from kirak.core.exceptions import AuthenticationError, KirakException, PermissionDenied
from kirak.core.http import KIND_UNEXPECTED, provider_error

PRIVILEGED_ROLES = ADMIN_ROLES
GUEST_ROLE = "guest"

METRICS = ("cosine", "euclidean", "dotproduct")
DEFAULT_METRIC = "cosine"
DEFAULT_TOP_K = 10

STORE_ERROR = "VECTOR_STORE_ERROR"
EMBEDDING_ERROR = "EMBEDDING_ERROR"


def authorize_reader(current_user: Optional[Dict[str, Any]]) -> None:
    """Reads (search, fetch, describe, embed) need any authenticated caller."""
    role = (current_user or {}).get("role", GUEST_ROLE)
    if role == GUEST_ROLE:
        raise AuthenticationError("Authentication required")


def authorize_writer(current_user: Optional[Dict[str, Any]]) -> None:
    """Index management and writes (create/delete index, upsert, delete) are admin/system only."""
    authorize_reader(current_user)
    role = current_user.get("role")
    if role not in PRIVILEGED_ROLES:
        raise PermissionDenied("Admin or system role required", resource="vector", role=role)


def invalid(message: str, field: str) -> KirakException:
    return KirakException(message, code="INVALID_PARAMS", status_code=400, details={"field": field})


def require_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not params:
        raise KirakException("Vector operation parameters are required", code="MISSING_PARAMS", status_code=400)
    return params


def require_str(params: Dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise invalid(f"'{key}' must be a non-empty string", key)
    return value


def require_str_list(params: Dict[str, Any], key: str) -> List[str]:
    value = params.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise invalid(f"'{key}' must be a non-empty list of non-empty strings", key)
    return value


def optional_dict(params: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    value = params.get(key)
    if value is not None and not isinstance(value, dict):
        raise invalid(f"'{key}' must be an object", key)
    return value


def optional_str(params: Dict[str, Any], key: str) -> Optional[str]:
    value = params.get(key)
    if value is not None and (not isinstance(value, str) or not value):
        raise invalid(f"'{key}' must be a non-empty string", key)
    return value


def positive_int(params: Dict[str, Any], key: str, default: Optional[int] = None) -> int:
    value = params.get(key, default)
    # bool is an int subclass; True must not pass as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise invalid(f"'{key}' must be a positive integer", key)
    return value


def is_vector(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in value)
    )


async def call_provider(vector: Any, code: str, awaitable: Awaitable[Any]) -> Any:
    """Await a provider call; an unexpected error becomes the category's code with the fixed message.
    Its own text goes to the log only: it can carry SDK or internal details."""
    try:
        return await awaitable
    except KirakException:
        raise
    except Exception as exc:
        vector.logger.error(f"Vector provider call failed: {exc.__class__.__name__}: {exc}", exc_info=True)
        raise provider_error(code, KIND_UNEXPECTED) from exc


async def embed_texts(vector: Any, provider_name: Optional[str], texts: List[str]) -> List[List[float]]:
    """Embed texts with one batch call and check the provider returned one vector per text."""
    provider = vector._get_embedding_provider(provider_name)
    embeddings = await call_provider(vector, EMBEDDING_ERROR, provider.embed_documents(texts))
    if not isinstance(embeddings, list) or len(embeddings) != len(texts) or not all(map(is_vector, embeddings)):
        raise KirakException(
            f"Embedding provider '{provider.instance_name}' returned an unexpected result "
            f"for {len(texts)} text(s)",
            code=EMBEDDING_ERROR,
            status_code=500,
        )
    return embeddings


async def embed_query_text(vector: Any, provider_name: Optional[str], text: str) -> List[float]:
    """Embed one search query; some models embed queries differently from documents."""
    provider = vector._get_embedding_provider(provider_name)
    embedding = await call_provider(vector, EMBEDDING_ERROR, provider.embed_query(text))
    if not is_vector(embedding):
        raise KirakException(
            f"Embedding provider '{provider.instance_name}' returned an unexpected result",
            code=EMBEDDING_ERROR,
            status_code=500,
        )
    return embedding


async def check_dimensions(vector: Any, store: Any, index: str, vectors: List[List[float]]) -> None:
    """
    Fail with a clear 400 when any vector's length differs from the index's declared dimension,
    instead of an opaque provider error. The dimension is cached per (store instance, index).
    """
    key = (store.instance_name, index)
    expected = vector._index_dimensions.get(key)
    if expected is None:
        description = await call_provider(vector, STORE_ERROR, store.describe_index(index))
        expected = description.get("dimensions")
        if not isinstance(expected, int):
            return  # the provider does not report a dimension; let the store decide
        vector._index_dimensions[key] = expected
    for values in vectors:
        if len(values) != expected:
            raise KirakException(
                f"Vector has {len(values)} dimensions but index '{index}' expects {expected}",
                code="VECTOR_DIMENSION_MISMATCH",
                status_code=400,
                details={"index": index, "expected": expected, "actual": len(values)},
            )
