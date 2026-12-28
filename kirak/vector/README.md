# kirak.vector

Vector store and embedding providers for agentic RAG. **Using the module** (operations,
configuration, access rules, hooks, HTTP endpoints) is documented in
[`docs/modules/vector.md`](../../docs/modules/vector.md); this file is a map of the package for
people changing it.

## Layout

```
vector/
  __init__.py            registers the module: Kirak.register_module("vector", ...)
  vector.py              Vector(BaseModule): provider sets, register_provider, public methods
  operations/
    _common.py           access checks, param checks, provider-error wrapping,
                         embedding helpers, the dimension check and its cache
    indexes.py           create_index, delete_index, list_indexes, describe_index
    vectors.py           upsert, delete, fetch, search
    embed.py             embed, embed_batch
  providers/
    base.py              VectorStoreProvider, EmbeddingProvider (the contracts)
    registry.py          CATEGORIES, STORE_BUILTINS, EMBEDDING_BUILTINS
    _http.py             JSON-over-HTTP with retries (REST providers)
    _http_embedding.py   batching base for REST embedding providers
    pinecone.py          store, REST API
    s3_vectors.py        store, Kirak's AWS client (kirak[vector-s3vectors])
    embedding_openai.py  embedding, REST API
    embedding_google.py  embedding, Gemini REST API
    embedding_ollama.py  embedding, local Ollama server
```

## How a call flows

```
kirak.vector.search(params, current_user=None)       (from app code, a hook or an agent tool)
  -> Vector._run: sets current_user as the user context when given
  -> BaseModule.dispatch: resolves the caller, runs before_search hooks
  -> operations/vectors._search:
       authorize_reader -> validate params
       -> embedding provider .embed_query(text)       (when "text" is given)
       -> check_dimensions (describe_index once per store instance + index, then cached)
       -> store provider .query(...)
  -> after_search hooks -> {"statusCode", "status", "data": {"matches": [...]}}
```

The module deliberately has no HTTP endpoints (`Vector.router()` returns an empty router; see
its docstring and `docs/modules/vector.md`). Do not add routes here: apps expose what they need
from their own routes, with their own scoping.

Operations own everything provider-independent (access rules, validation, auto-embedding,
the dimension check); providers only talk to their backend. Keep new cross-provider behaviour
in `operations/`, not in a provider.

## Adding a built-in provider

1. Add a class under `providers/` subclassing `VectorStoreProvider` or `EmbeddingProvider`
   (REST embedding providers can extend `HttpEmbeddingProvider`; REST stores can use
   `_http.request_json` for retries).
2. Add one line to `STORE_BUILTINS` or `EMBEDDING_BUILTINS` in `providers/registry.py`, with
   the pip extra if it needs a package (and add that extra to `pyproject.toml`).
3. Add tests; `tests/test_vector/test_builtin_conformance.py` picks up the new entry.
4. Document it in `docs/modules/vector.md` and the `vector` section of
   `docs/reference/configuration.md`.
