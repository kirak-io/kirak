# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import Any, Dict, Optional, Tuple

from ..core.base_module import BaseModule
from ..core.context import reset_user_context, set_user_context
from ..core.exceptions import ConfigurationError
from ..core.providers import ProviderSet
from .providers.registry import CATEGORIES, create_vector_registries

ENV_PREFIX = "KIRAK_VECTOR"


class Vector(BaseModule):
    """
    Vector module: vector store and embedding providers for agentic RAG.

    Two independent provider categories, each declared under its own key in kirak.json:

        "vector": {
            "store":     {"default_provider": "pine",   "providers": {"pine": {"type": "pinecone"}}},
            "embedding": {"default_provider": "openai", "providers": {"openai": {"type": "openai"}}}
        }

    Either category may be left out (bring pre-computed vectors and skip "embedding"),
    but an enabled module needs at least one. Providers are loaded only when first used.
    Secrets come from KIRAK_VECTOR_<CATEGORY>_<INSTANCE>_<FIELD>.

    Operations (search, upsert, embed, ...) are Python methods only -- the module has no HTTP
    endpoints (see router()). Agents reach them through tools.
    """

    def __init__(self, kirak_instance=None, auth=None):
        super().__init__(auth=auth)
        self._kirak_instance = kirak_instance
        self._registries = create_vector_registries()
        self._provider_sets = self._build_provider_sets()

    def _setup_module(self):
        self.model_name = "vector"
        self.slug = "vector"
        self._default_model = "vector"  # Enables @kirak.vector.hook("before_search")
        # Declared index dimensions, keyed by (store instance name, index name); see _common.check_dimensions.
        self._index_dimensions: Dict[Tuple[str, str], int] = {}

        from .operations.embed import _embed, _embed_batch
        from .operations.indexes import _create_index, _delete_index, _describe_index, _list_indexes
        from .operations.vectors import _delete, _fetch, _search, _upsert

        self.operations = {
            "_create_index": _create_index,
            "_delete_index": _delete_index,
            "_list_indexes": _list_indexes,
            "_describe_index": _describe_index,
            "_upsert": _upsert,
            "_delete": _delete,
            "_fetch": _fetch,
            "_search": _search,
            "_embed": _embed,
            "_embed_batch": _embed_batch,
        }

    def _manifest_section(self) -> Any:
        from kirak.core.manifest import VectorManifest
        if self._kirak_instance and hasattr(self._kirak_instance, "manifest"):
            return self._kirak_instance.manifest.vector
        return VectorManifest()

    def _build_provider_sets(self) -> Dict[str, ProviderSet]:
        manifest = self._manifest_section()
        sets = {}
        for category in CATEGORIES:
            section = getattr(manifest, category) or {}
            sets[category] = ProviderSet(
                self._registries[category],
                section.get("default_provider"),
                section.get("providers"),
                module=self,
                env_prefix=f"{ENV_PREFIX}_{category.upper()}",
                required=False,
                config_section=f"vector.{category}",
            )
        return sets

    def provider_sets(self) -> list:
        return list(self._provider_sets.values())

    def validate_startup(self) -> None:
        if any(s.names for s in self._provider_sets.values()):
            return
        raise ConfigurationError(
            "The vector module is enabled but has no providers: configure "
            "vector.store and/or vector.embedding in kirak.json",
            config_key="vector",
        )

    def register_provider(self, category: str, type_name: str, cls: Optional[type] = None) -> Any:
        """
        Register a custom provider class for a category ("store" or "embedding"),
        usable as "type" in that category's kirak.json providers. Call from
        on_kirak_ready. Omit cls to use as a decorator.
        """
        if category not in self._registries:
            raise ValueError(f"Unknown vector provider category '{category}'. Use one of: {', '.join(CATEGORIES)}")
        return self._registries[category].register(type_name, cls)

    def _get_store_provider(self, name: Optional[str] = None):
        """Return the named store provider instance, or the store default when name is None."""
        return self._provider_sets["store"].get(name)

    def _get_embedding_provider(self, name: Optional[str] = None):
        """Return the named embedding provider instance, or the embedding default when name is None."""
        return self._provider_sets["embedding"].get(name)

    async def _run(self, operation: str, params: Optional[Dict[str, Any]], current_user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Run an operation through dispatch (hooks + caller resolution). A current_user passed
        explicitly (as the AI native-tool resolver does) becomes the user context for the call.
        """
        if current_user is None:
            return await self.dispatch(self.model_name, operation, params)
        token = set_user_context(current_user)
        try:
            return await self.dispatch(self.model_name, operation, params)
        finally:
            reset_user_context(token)

    # Index management and writes are admin/system only; reads need any authenticated caller.

    async def create_index(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Create an index. Params: name, dimensions, metric ("cosine" default, "euclidean",
        "dotproduct"; support varies by store), provider. Admin/system only.
        """
        return await self._run("create_index", params, current_user)

    async def delete_index(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Delete an index and all its vectors. Params: name, provider. Admin/system only."""
        return await self._run("delete_index", params, current_user)

    async def list_indexes(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """List the indexes of a store. Params: provider."""
        return await self._run("list_indexes", params, current_user)

    async def describe_index(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Describe one index (name, dimensions, metric). Params: name, provider."""
        return await self._run("describe_index", params, current_user)

    async def upsert(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Insert or replace vectors. Params: index, vectors (list of {"id", "values" or "text",
        "metadata"}; "text" is embedded first), namespace, provider, embedding_provider.
        Admin/system only.
        """
        return await self._run("upsert", params, current_user)

    async def delete(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Delete vectors. Params: index, exactly one of ids or filter, namespace, provider. Admin/system only."""
        return await self._run("delete", params, current_user)

    async def fetch(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Fetch vectors by id. Params: index, ids, namespace, provider."""
        return await self._run("fetch", params, current_user)

    async def search(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Find the stored items most similar to a query. Params: index, and exactly one of
        text (embedded with the embedding provider) or vector (list of numbers); optional
        top_k (default 10), filter (metadata filter), namespace, provider, embedding_provider.
        Returns matches with id, score and metadata, most similar first.
        """
        return await self._run("search", params, current_user)

    async def embed(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Embed one text as a search query. Params: text, provider (embedding instance)."""
        return await self._run("embed", params, current_user)

    async def embed_batch(self, params: Optional[Dict[str, Any]] = None, current_user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Embed several documents. Params: texts, provider (embedding instance)."""
        return await self._run("embed_batch", params, current_user)

    def router(self) -> Any:
        """
        No HTTP endpoints, on purpose: index management is infrastructure, embed would let any user
        spend the app's embedding quota, and raw search/fetch would expose the whole index. Apps call
        the methods above from their own routes, hooks and agent tools, with their own scoping.
        mount_routers() expects a router from every enabled module, so this one is empty.
        """
        from fastapi import APIRouter
        return APIRouter()
