# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Links a module's HTTP route to the operation it runs, for /docs and openapi.json.

    @router.post("/initiate", openapi_extra=route_operation("payments.initiate_payment"))

The route's JSON body is then described from the operation's params in kirak.catalog.
Params the route fills itself (from the path, the request or the caller) are named in
`filled`, so they are not listed as body fields. A path parameter named differently from
the param it fills is mapped in `path`, which also marks that param filled:

    @router.post("/{name}/connect", openapi_extra=route_operation(
        "integrations.start_connect", path={"name": "integration"}))

A route that runs no operation declares its 200 answer itself:

    @router.get("/agents", openapi_extra=route_answer({"type": "array", "items": AGENT}))

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from typing import Any, Dict, Optional

OPERATION_KEY = "x-kirak-operation"
FILLED_KEY = "x-kirak-route-fills"
PATH_FILLS_KEY = "x-kirak-route-path-fills"


def route_operation(ref: str, *filled: str, path: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """openapi_extra for a route that runs <module>.<operation>. path maps a path parameter to the
    operation param it fills."""
    extra: Dict[str, Any] = {OPERATION_KEY: ref}
    if filled:
        extra[FILLED_KEY] = list(filled)
    if path:
        extra[PATH_FILLS_KEY] = dict(path)
    return extra


def success_envelope(data_schema: Dict[str, Any]) -> Dict[str, Any]:
    """The JSON Schema of Kirak's success envelope with `data_schema` as its data."""
    return {
        "type": "object",
        "required": ["statusCode", "status", "message", "data"],
        "properties": {
            "statusCode": {"type": "integer"},
            "status": {"type": "string", "enum": ["success"]},
            "message": {"type": "string"},
            "data": data_schema,
            "pagination": {"type": ["object", "null"]},
        },
    }


def route_answer(schema: Dict[str, Any], envelope: bool = True) -> Dict[str, Any]:
    """openapi_extra for a route that runs no operation: its 200 answer is the success envelope
    with `schema` as its data, or `schema` itself with envelope=False (a route that answers
    plain JSON). FastAPI merges it into the route's described 200 answer."""
    answer = success_envelope(schema) if envelope else schema
    return {"responses": {"200": {"content": {"application/json": {"schema": answer}}}}}
