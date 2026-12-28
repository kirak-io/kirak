# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from .base_module import BaseModule
from typing import Any, Dict, List, Callable, Optional
from .crud_router import get_router
from .manifest import KirakManifest
from .operations.fetch import _fetch
from .operations.create import _create
from .operations.update import _update
from .operations.delete import _delete
from .operations.destroy import _destroy
from .operations.upsert import _upsert
from .operations.search import _search
from .operations.count import _count
from .operations.exists import _exists
from .operations.restore import _restore
from .operations.graphql import _graphql
from .utils.route_parameters import build_params, refuse_or_keys
from .utils.db_conn import active_connection, check_hook_write, exclusive_use

def _in_active_transaction(operation: Callable) -> Callable:
    """A write operation that joins the caller's transaction() block (utils/db_conn.py),
    so facade writes made in one block commit or roll back together."""
    async def run(kirak, model_name, params=None, current_user=None, conn=None):
        if conn is not None:
            return await operation(kirak, model_name, params, current_user, conn=conn)
        conn = active_connection()
        if conn is None:
            check_hook_write()
        with exclusive_use():
            return await operation(kirak, model_name, params, current_user, conn=conn)
    return run


def _reads_active_transaction(operation: Callable) -> Callable:
    """A read operation that uses the caller's transaction() connection, so it sees the
    block's uncommitted writes. Not checked like a hook's write: WAL lets SQLite readers
    run beside the writer."""
    async def run(kirak, model_name, params=None, current_user=None, conn=None):
        if conn is not None:
            return await operation(kirak, model_name, params, current_user, conn=conn)
        with exclusive_use():
            return await operation(kirak, model_name, params, current_user, conn=active_connection())
    return run


def _graphql_in_active_transaction(operation: Callable) -> Callable:
    """kirak.graphql() inside a transaction() block joins it (operations/graphql.py) and
    holds its connection like any other operation."""
    async def run(kirak, model_name, params=None, current_user=None):
        with exclusive_use():
            return await operation(kirak, model_name, params, current_user)
    return run


class CrudEngine(BaseModule):
    def __init__(self, models=None, db_pool=None, auth=None, manifest=None):
        """Initialize CRUD engine with slug='kirak' to ensure proper logging.

        manifest is stored directly on CrudEngine (not threaded through
        BaseModule, which is shared by every other module and has no need for
        it) because the six mutation operation functions and four read
        functions receive the CrudEngine instance itself as their `kirak`
        parameter when dispatched from a real REST/GraphQL request - not the
        outer Kirak facade - and resolve_cache_config()/invalidate_after_write()
        (kirak/core/utils/query_cache.py) read kirak.manifest.cache to resolve
        the framework-wide caching default from kirak.json. Without this,
        kirak.manifest raises AttributeError, silently caught by
        resolve_cache_config's try/except and treated as "caching disabled" -
        the kirak.json-level default never took effect for any model, only a
        model's own explicit "cache" block in models.json ever did.

        Without a manifest (a CrudEngine built directly, as in tests), the kirak.json
        defaults apply: bulk delete / destroy read bulk_chunk_size from it.
        """
        self.manifest = manifest if manifest is not None else KirakManifest()
        super().__init__(models=models, db_pool=db_pool, auth=auth, slug="kirak")

    def _setup_module(self):
        self.operations = {
            "_fetch": _reads_active_transaction(_fetch),
            "_create": _in_active_transaction(_create),
            "_update": _in_active_transaction(_update),
            "_delete": _in_active_transaction(_delete),
            "_destroy": _in_active_transaction(_destroy),
            "_upsert": _in_active_transaction(_upsert),
            "_search": _reads_active_transaction(_search),
            "_count": _reads_active_transaction(_count),
            "_exists": _reads_active_transaction(_exists),
            "_restore": _in_active_transaction(_restore),
            "_graphql": _graphql_in_active_transaction(_graphql)
        }

    async def process_request(self, request: Any) -> Dict:
        """Query parameters as sent. BaseModule guesses types from the text ("1" -> True,
        "007" -> 7), which corrupts filters on string fields; the CRUD operations convert
        each filter by its field's declared type instead (coerce_filter_value) and the
        control parameters (limit, offset, page) themselves."""
        from fastapi import Request
        if not isinstance(request, Request):
            return {}
        query = dict(request.query_params.items())
        refuse_or_keys(query)
        return query

    async def fetch(self, model_name: str, where: Optional[dict] = None, *, limit: Optional[int] = None,
                    offset: Optional[int] = None, page: Optional[int] = None, order_by: Any = None,
                    order: Optional[str] = None, select: Any = None,
                    or_groups: Optional[list] = None) -> Dict[str, Any]:
        """Records matching where, a page at a time: limit rows, 10 by default. When
        pagination["has_more"] is true more rows matched, so a read that can match many rows
        passes limit= or pages. or_groups: a list of filter dicts, one of which must match too
        (OR between them, AND within each)."""
        return await self.dispatch(model_name, "fetch", build_params(
            where=where, limit=limit, offset=offset, page=page, order_by=order_by, order=order, select=select,
            or_groups=or_groups))

    async def search(self, model_name: str, term: str, where: Optional[dict] = None, *,
                     limit: Optional[int] = None, offset: Optional[int] = None, page: Optional[int] = None,
                     order_by: Any = None, order: Optional[str] = None, select: Any = None,
                     or_groups: Optional[list] = None) -> Dict[str, Any]:
        """Records whose searchable fields match term, narrowed by where and or_groups."""
        return await self.dispatch(model_name, "search", build_params(
            search=term, where=where, limit=limit, offset=offset, page=page, order_by=order_by, order=order,
            select=select, or_groups=or_groups))

    async def count(self, model_name: str, where: Optional[dict] = None, *,
                    group_by: Optional[str] = None) -> Dict[str, Any]:
        """How many records match where, or per value of group_by."""
        return await self.dispatch(model_name, "count", build_params(where=where, group_by=group_by))

    async def exists(self, model_name: str, where: dict) -> Dict[str, Any]:
        """Whether any record matches where."""
        return await self.dispatch(model_name, "exists", build_params(where=where))

    async def create(self, model_name: str, data: Any, *, batch_size: Optional[int] = None,
                     chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Create one record, or several from a list."""
        return await self.dispatch(model_name, "create", build_params(
            data=data, batch_size=batch_size, chunk_size=chunk_size))

    async def update(self, model_name: str, where: Optional[dict] = None, data: Any = None, *,
                     batch_size: Optional[int] = None, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Set data on the records matching where. A list of records with ids (no where) is a bulk update."""
        return await self.dispatch(model_name, "update", build_params(
            where=where, data=data, batch_size=batch_size, chunk_size=chunk_size))

    async def upsert(self, model_name: str, where: dict, data: dict) -> Dict[str, Any]:
        """Insert the record where names, or update it with data when it exists. where is the
        primary key, one unique field, or one unique index."""
        return await self.dispatch(model_name, "upsert", build_params(where=where, data=data))

    async def delete(self, model_name: str, where: dict, *, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Soft delete the records matching where."""
        return await self.dispatch(model_name, "delete", build_params(where=where, chunk_size=chunk_size))

    async def destroy(self, model_name: str, where: dict, *, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Permanently delete the records matching where."""
        return await self.dispatch(model_name, "destroy", build_params(where=where, chunk_size=chunk_size))

    async def restore(self, model_name: str, where: dict, data: Optional[dict] = None) -> Dict[str, Any]:
        """Restore the soft-deleted records matching where, setting data on them."""
        return await self.dispatch(model_name, "restore", build_params(where=where, data=data))

    async def graphql(self, params: dict = None) -> Dict[str, Any]:
        return await self.dispatch("graphql", "graphql", params)
    
    def router(self) -> Any:
        return get_router(self)