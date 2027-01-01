# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Vector module and its built-in providers: one set of stores, one of embedding providers."""
from typing import Optional

from kirak.catalog.types import (
    ARRAY,
    DESTRUCTIVE,
    INTEGER,
    NUMBER,
    OBJECT,
    STRING,
    WRITE,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
    ProviderKindSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

_MAX_RETRIES = SettingSpec("max_retries", INTEGER, "Retries on rate limits and server errors.", default=3)
_TIMEOUT = SettingSpec("timeout", NUMBER, "Request timeout in seconds.", default=30.0)
_MODEL = SettingSpec("model", STRING, "Embedding model name.", required=True)
_DIMENSIONS = SettingSpec("dimensions", INTEGER, "Output vector length, for models that can shorten it.")


def _batch_size(maximum: Optional[int]) -> SettingSpec:
    limit = f" (at most {maximum})" if maximum else ""
    return SettingSpec("batch_size", INTEGER, f"Texts per request{limit}.", default=100)


PINECONE = ProviderSpec(
    type="pinecone",
    website="https://www.pinecone.io/",
    summary="Pinecone serverless indexes.",
    class_path="kirak.vector.providers.pinecone:PineconeStoreProvider",
    verifies="GET /indexes",
    settings=(
        SettingSpec("cloud", STRING, "Cloud of new indexes.", default="aws"),
        SettingSpec("region", STRING, "Region of new indexes.", default="us-east-1"),
        SettingSpec("api_version", STRING, "Pinecone API version.", default="2026-04"),
        SettingSpec("batch_size", INTEGER, "Vectors per upsert request (at most 1000).", default=100),
        SettingSpec("ready_timeout", INTEGER, "Seconds create_index waits for the index to be ready, and delete_index for it to be gone.", default=120),
        _MAX_RETRIES,
        _TIMEOUT,
    ),
    secrets=(SecretSpec("api_key", "Pinecone API key."),),
)
S3_VECTORS = ProviderSpec(
    type="s3_vectors",
    website="https://aws.amazon.com/s3/features/vectors/",
    summary="Amazon S3 Vectors indexes in an existing vector bucket.",
    class_path="kirak.vector.providers.s3_vectors:S3VectorsStoreProvider",
    verifies="GetVectorBucket on the configured bucket",
    pip_extra="vector-s3vectors",
    settings=(
        SettingSpec("bucket", STRING, "Existing vector bucket.", required=True),
        SettingSpec("region", STRING, "Bucket region.", required=True),
        SettingSpec("non_filterable_metadata_keys", ARRAY,
                    "Metadata keys stored but not usable in filters, for new indexes."),
        _MAX_RETRIES,
    ),
    secrets=(
        SecretSpec("access_key_id", "AWS access key ID. Optional: the AWS default credential chain is used when unset.",
                   required=False),
        SecretSpec("secret_access_key", "AWS secret access key. Set together with the access key ID.", required=False),
    ),
)

OPENAI = ProviderSpec(
    type="openai",
    website="https://openai.com/",
    summary="OpenAI embeddings, or any OpenAI-compatible endpoint through base_url.",
    class_path="kirak.vector.providers.embedding_openai:OpenAIEmbeddingProvider",
    verifies="GET /models; the configured model must be listed",
    settings=(
        _MODEL,
        SettingSpec("base_url", STRING, "API base URL.", default="https://api.openai.com/v1"),
        _DIMENSIONS,
        _batch_size(2048),
        _MAX_RETRIES,
        _TIMEOUT,
    ),
    secrets=(SecretSpec("api_key", "OpenAI API key."),),
)
GOOGLE = ProviderSpec(
    type="google",
    website="https://ai.google.dev/",
    summary="Google Gemini embeddings.",
    class_path="kirak.vector.providers.embedding_google:GoogleEmbeddingProvider",
    verifies="GET /models/<model>",
    settings=(_MODEL, _DIMENSIONS, _batch_size(100), _MAX_RETRIES, _TIMEOUT),
    secrets=(SecretSpec("api_key", "Gemini API key."),),
)
OLLAMA = ProviderSpec(
    type="ollama",
    website="https://ollama.com/",
    summary="Embeddings from a local or self-hosted Ollama server.",
    class_path="kirak.vector.providers.embedding_ollama:OllamaEmbeddingProvider",
    verifies="GET /api/tags; the configured model must be pulled",
    settings=(
        _MODEL,
        SettingSpec("base_url", STRING, "Ollama server URL.", default="http://localhost:11434"),
        _batch_size(None),
        _MAX_RETRIES,
        _TIMEOUT,
    ),
)

CATEGORY_PROVIDERS = {
    "store": (PINECONE, S3_VECTORS),
    "embedding": (OPENAI, GOOGLE, OLLAMA),
}

_STORE = ParamSpec("provider", STRING, "The store provider instance. Default: the default store.",
                   instances="vector.store")
_EMBEDDER = ParamSpec("embedding_provider", STRING, "The embedding provider instance for text. Default: the "
                      "default embedding provider.", instances="vector.embedding")
_EMBEDDING = ParamSpec("provider", STRING, "The embedding provider instance. Default: the default one.",
                       instances="vector.embedding")
_INDEX = ParamSpec("index", STRING, "Index name.", required=True)
_INDEX_NAME = ParamSpec("name", STRING, "Index name.", required=True)
_NAMESPACE = ParamSpec("namespace", STRING, "Namespace inside the index.")
_IDS = ParamSpec("ids", ARRAY, "Vector ids.", items=STRING)

# Results: kirak/vector/operations builds these for every store (kirak/vector/providers/base.py).
_INDEX_DESCRIPTION = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "dimensions": {"type": "integer"}, "metric": {"type": "string"}},
    "description": "The index, plus any store-specific fields.",
}
_VECTOR_ITEM = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "values": {"type": "array", "items": {"type": "number"}},
                   "metadata": {"type": "object"}},
}
_MATCH = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "score": {"type": "number"}, "metadata": {"type": "object"}},
}
_EMBEDDING_VALUES = {"type": "array", "items": {"type": "number"}}

OPERATIONS = (
    OperationSpec(
        "create_index", "Create an index. Admin or system only.", effect=WRITE,
        params=(
            _INDEX_NAME,
            ParamSpec("dimensions", INTEGER, "Length of every vector in the index.", required=True),
            ParamSpec("metric", STRING, "Similarity metric.", enum=("cosine", "euclidean", "dotproduct"),
                      default="cosine"),
            _STORE,
        ),
        result=_INDEX_DESCRIPTION,
    ),
    OperationSpec(
        "delete_index", "Delete an index and every vector in it. Admin or system only.", effect=DESTRUCTIVE,
        params=(_INDEX_NAME, _STORE),
        result={"type": "object", "properties": {"name": {"type": "string"}, "deleted": {"type": "boolean"}}},
    ),
    OperationSpec("list_indexes", "The store's indexes.", params=(_STORE,),
                  result={"type": "object", "properties": {"indexes": {"type": "array", "items": _INDEX_DESCRIPTION}}}),
    OperationSpec("describe_index", "An index's dimensions, metric and size.", params=(_INDEX_NAME, _STORE),
                  result=_INDEX_DESCRIPTION),
    OperationSpec(
        "upsert", "Insert or replace vectors. Each item has id, then values or text (embedded here), and "
        "optional metadata. Admin or system only.", effect=WRITE,
        params=(
            _INDEX,
            ParamSpec("vectors", ARRAY, "Items: {\"id\", \"values\" (list of numbers) or \"text\", "
                      "\"metadata\" (object)}.", required=True, items=OBJECT),
            _NAMESPACE, _STORE, _EMBEDDER,
        ),
        result={"type": "object", "properties": {"upserted": {"type": "integer"}},
                "description": "How many were written, plus any store-specific fields."},
    ),
    OperationSpec(
        "delete", "Delete vectors by ids or by a metadata filter; exactly one of the two. Admin or system only.",
        effect=DESTRUCTIVE,
        params=(
            _INDEX, _IDS,
            ParamSpec("filter", OBJECT, "Metadata filter selecting the vectors to delete."),
            _NAMESPACE, _STORE,
        ),
        result={"type": "object", "properties": {"deleted": {"type": ["integer", "null"]}},
                "description": "The number of ids deleted; null for a delete by filter (the store does not say)."},
    ),
    OperationSpec(
        "fetch", "Vectors by id, with their metadata.",
        params=(_INDEX, ParamSpec("ids", ARRAY, "Vector ids.", required=True, items=STRING), _NAMESPACE, _STORE),
        result={"type": "object", "properties": {"vectors": {"type": "array", "items": _VECTOR_ITEM}},
                "description": "The vectors found; unknown ids are left out."},
    ),
    OperationSpec(
        "search", "The vectors most similar to a query: give vector or text (embedded here).",
        params=(
            _INDEX,
            ParamSpec("text", STRING, "Query text."),
            ParamSpec("vector", ARRAY, "Query vector.", items=NUMBER),
            ParamSpec("top_k", INTEGER, "Number of matches.", default=10),
            ParamSpec("filter", OBJECT, "Metadata filter."),
            _NAMESPACE, _STORE, _EMBEDDER,
        ),
        result={"type": "object", "properties": {"matches": {"type": "array", "items": _MATCH}},
                "description": "The matches, most similar first."},
    ),
    OperationSpec(
        "embed", "The embedding of one text.",
        params=(ParamSpec("text", STRING, "The text.", required=True), _EMBEDDING),
        result={"type": "object", "properties": {"embedding": _EMBEDDING_VALUES, "dimensions": {"type": "integer"}}},
    ),
    OperationSpec(
        "embed_batch", "The embeddings of several texts, in order.",
        params=(ParamSpec("texts", ARRAY, "The texts.", required=True, items=STRING), _EMBEDDING),
        result={"type": "object", "properties": {"embeddings": {"type": "array", "items": _EMBEDDING_VALUES},
                                                 "dimensions": {"type": "integer"}}},
    ),
)

MODULE = ModuleSpec(
    name="vector",
    summary="Vector stores and embeddings for retrieval (RAG): indexes, upsert, delete, fetch, search "
            "and embed. No HTTP endpoints; call it from your own routes, hooks and agent tools.",
    manifest_section="vector",
    hook_model="vector",
    operations=OPERATIONS,
    provider_kinds=tuple(
        ProviderKindSpec(
            name=category,
            registry_kind=f"vector_{category}",
            manifest_path=f"vector.{category}",
            env_prefix=f"KIRAK_VECTOR_{category.upper()}",
            providers=providers,
        )
        for category, providers in CATEGORY_PROVIDERS.items()
    ),
)
