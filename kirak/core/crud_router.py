# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from typing import List, Optional
from fastapi import APIRouter, Request, Body, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from .context import set_request_context
from .utils.route_parameters import refuse_or_keys, split_query


class GraphQLRequest(BaseModel):
    query: str
    variables: dict = {}

def get_router(kirak):
    router = APIRouter()

    from .operations.graphql import rate_limit_targets
    from .utils.crud_rate_limit import check_rate_limit as _rl
    from .utils.model_manager import ModelManager

    _NOT_FOUND = JSONResponse(
        content={"statusCode": 404, "status": "error", "error": "NOT_FOUND",
                 "message": "The requested resource does not exist", "data": None},
        status_code=404,
    )

    _slug_to_model = {
        cfg.get("slug"): name
        for name, cfg in (kirak.models or {}).items()
        if isinstance(cfg, dict) and cfg.get("slug") and cfg.get("slug") != name
    }
    # Keys whose slug differs from the key itself -- direct key access returns 404.
    _slug_replaced_keys = frozenset(_slug_to_model.values())

    def _resolve_model(url_segment: str) -> Optional[str]:
        if url_segment in _slug_to_model:
            return _slug_to_model[url_segment]
        model_key = ModelManager.resolve_model_name(kirak.models, url_segment) or url_segment
        if model_key in _slug_replaced_keys:
            return None  # blocked: this key is only reachable via its slug
        return model_key

    def _internal(model_name: Optional[str]) -> bool:
        """Return True when model_name is None (slug-blocked) or marked internal: true."""
        if model_name is None:
            return True
        cfg = ModelManager.get_model_config(kirak.models, model_name)
        return bool(cfg and cfg.get("internal"))

    def _with_rl_headers(response: JSONResponse, headers: dict) -> JSONResponse:
        """Attach rate limit quota headers to a JSON response."""
        for k, v in headers.items():
            response.headers[k] = v
        return response

    async def _run(model_name: str, operation: str, request: Request, params: dict) -> JSONResponse:
        """One CRUD route: the model's own 404, the rate limit, then the operation."""
        model_name = _resolve_model(model_name)
        if _internal(model_name):
            return _NOT_FOUND
        set_request_context(request)
        rl_resp, rl_hdrs = await _rl(kirak, model_name, operation, request)
        if rl_resp is not None:
            return rl_resp
        result = await kirak.dispatch(model_name, operation, params)
        return _with_rl_headers(JSONResponse(content=result), rl_hdrs)

    def _query(operation: str, request: Request) -> dict:
        """A GET or DELETE query string: options top-level, every other key a filter."""
        return split_query(operation, dict(request.query_params.items()))

    # Reads: filters and options in the query string (GET), or {"where": ..., <options>} in the
    # body (POST) for filters a URL cannot carry.
    for _operation in ("fetch", "search", "count", "exists"):
        def _routes(operation: str) -> None:
            @router.get(f"/{{model_name}}/{operation}", name=f"{operation}_route")
            async def read_route(model_name: str, request: Request):
                return await _run(model_name, operation, request, _query(operation, request))

            @router.post(f"/{{model_name}}/{operation}", name=f"{operation}_body_route")
            async def read_body_route(model_name: str, request: Request, payload: dict = Body(...)):
                refuse_or_keys(payload)
                return await _run(model_name, operation, request, payload)
        _routes(_operation)

    # Writes: {"where": ..., "data": ..., <options>} in the body.
    @router.post("/{model_name}/create")
    async def create_route(model_name: str, request: Request, payload: dict = Body(...)):
        return await _run(model_name, "create", request, payload)

    @router.put("/{model_name}/update")
    async def update_route(model_name: str, request: Request, payload: dict = Body(...)):
        return await _run(model_name, "update", request, payload)

    @router.put("/{model_name}/upsert")
    async def upsert_route(model_name: str, request: Request, payload: dict = Body(...)):
        return await _run(model_name, "upsert", request, payload)

    @router.patch("/{model_name}/restore")
    async def restore_route(model_name: str, request: Request, payload: dict = Body(...)):
        return await _run(model_name, "restore", request, payload)

    # Deletes: filters in the query string, as some clients and proxies drop a DELETE body.
    @router.delete("/{model_name}/delete")
    async def delete_route(model_name: str, request: Request):
        return await _run(model_name, "delete", request, _query("delete", request))

    @router.delete("/{model_name}/destroy")
    async def destroy_route(model_name: str, request: Request):
        return await _run(model_name, "destroy", request, _query("destroy", request))

    @router.post("/graphql")
    async def graphql_route(request: Request, payload: GraphQLRequest = Body(...)):
        """GraphQL endpoint for multi-model queries"""
        set_request_context(request)
        # Each queried model's limit, under the keys its REST route uses, so GraphQL is no way
        # around them. The quota headers are the tightest limit's.
        tightest: dict = {}
        for target_model, operation in rate_limit_targets(kirak.models, payload.query, payload.variables):
            rl_resp, rl_hdrs = await _rl(kirak, target_model, operation, request)
            if rl_resp is not None:
                return rl_resp
            if rl_hdrs and (not tightest or int(rl_hdrs["X-RateLimit-Remaining"]) < int(tightest["X-RateLimit-Remaining"])):
                tightest = rl_hdrs
        # public_only: no root field on an internal: true model, as for the REST routes.
        # GraphQLRequest has only query and variables, so a caller cannot unset it.
        result = await kirak.graphql({**payload.model_dump(), "public_only": True})
        return _with_rl_headers(JSONResponse(content=result), tightest)

    return router
