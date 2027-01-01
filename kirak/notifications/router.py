# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from fastapi import APIRouter, Request, Body, Depends, Query
from fastapi.responses import JSONResponse
from typing import Optional

from kirak.auth.operations.get_current_user import require_access, resolve_caller
from kirak.core import access_levels
from kirak.core.access_levels import ADMIN_ROLES
from kirak.core.exceptions import KirakException, PermissionDenied
from kirak.catalog.specs.notifications import INBOX_RECORD
from kirak.core.route_operation import route_answer, route_operation


# What the routes that run no catalog operation answer with (route_answer)
_INBOX = {"type": "array", "items": INBOX_RECORD}
_COUNT = {"type": "object", "required": ["count"],
          "properties": {"count": {"type": "integer", "description": "Unread notifications.", "examples": [3]}}}
_UPDATED = {"type": "object", "required": ["updated_count"], "properties": {
    "updated_count": {"type": "integer", "description": "Notifications marked read.", "examples": [1]},
    "id": {"type": ["integer", "string", "array", "null"], "items": {"type": ["integer", "string"]},
           "description": "The one marked, or a list when it is not exactly one.", "examples": [12]},
}}
_DELETED = {"type": "object", "required": ["deleted_count"],
            "properties": {"deleted_count": {"type": "integer", "examples": [1]}}}
_SWITCHES = {"type": "object", "additionalProperties": {"type": "boolean"}}
_PREFERENCES = {"type": "object", "required": ["channels", "events"], "properties": {
    "channels": {**_SWITCHES, "description": "Each channel (email, sms, push, im, webhook, in_app): on or off.",
                 "examples": [{"email": True, "sms": False, "push": True, "im": True, "webhook": True,
                               "in_app": True}]},
    "events": {"type": "object", "description": "Each declared event type (notifications.event_types) with "
               "the user's value per channel: the user's switch, else the type's default; always on when "
               "locked. Empty when no event types are declared.",
               "additionalProperties": {"type": "object", "properties": {
                   "label": {"type": "string"}, "description": {"type": ["string", "null"]},
                   "default": {"type": "boolean"}, "locked": {"type": "boolean"}, "channels": _SWITCHES}},
               "examples": [{"order_updates": {"label": "Order updates", "description": None, "default": True,
                                               "locked": False, "channels": {"email": True, "push": False}}}]},
}}
_EVENT_TYPES = {"type": "array", "description": "The declared event types, in declaration order.", "items": {
    "type": "object", "required": ["name", "label", "channels", "default", "locked"], "properties": {
        "name": {"type": "string", "examples": ["order_updates"]},
        "label": {"type": "string", "examples": ["Order updates"]},
        "description": {"type": ["string", "null"]},
        "channels": {"type": "array", "items": {"type": "string"}, "examples": [["email", "push"]]},
        "default": {"type": "boolean", "description": "Each channel's value for a user who never set it."},
        "locked": {"type": "boolean", "description": "Always sent; users cannot change it."},
    }}}
_EVENT_PREFERENCE_SAVED = {"type": "object", "required": ["event_type", "channels"], "properties": {
    "event_type": {"type": "string", "examples": ["order_updates"]},
    "channels": {**_SWITCHES, "description": "The channels just saved.", "examples": [{"push": False}]},
}}
_PREFERENCE_SAVED = {"type": "object", "properties": {
    "id": {"type": ["integer", "string", "null"], "description": "The preference's id.", "examples": [7]},
    "updated_count": {"type": "integer", "description": "1 when the user had set it before; absent when it "
                      "was just created."},
}}
_MULTI_RESULTS = {"type": "object", "required": ["results"], "properties": {"results": {
    "type": "object",
    "description": "Each channel's answer: its send's success envelope, or an error envelope for a channel "
                   "that failed or that the user turned off.",
    "additionalProperties": {"type": "object", "required": ["status"],
                             "properties": {"status": {"type": "string", "enum": ["success", "error"]}}},
    "examples": [{"email": {"statusCode": 200, "status": "success", "message": "Success",
                            "data": {"message": "Email sent via Resend", "id": "4f2a8c1e"}},
                  "sms": {"statusCode": 403, "status": "error", "error": "PREFERENCE_DENIED",
                          "message": "User has disabled sms notifications"}}],
}}}

def get_router(notifications):
    """
    Create FastAPI router for notifications module.

    Send endpoints require admin/system role.
    Inbox and preference endpoints require any valid JWT, scoped to the
    caller's own user_id (admins may access any user_id).

    Every module method now raises KirakException on failure; the global
    KirakException handler renders the canonical envelope, so no endpoint
    here needs its own try/except.
    """
    router = APIRouter()

    async def _admin_or_system(request: Request) -> None:
        require_access(access_levels.ADMIN, await resolve_caller(notifications.auth, request))

    async def _require_auth(request: Request) -> dict:
        caller = await resolve_caller(notifications.auth, request)
        require_access(access_levels.USER, caller)
        return caller

    def _check_ownership(caller: dict, user_id: str) -> None:
        if caller.get("role") in ADMIN_ROLES:
            return
        if str(caller.get("user_id")) != str(user_id):
            raise PermissionDenied("Access denied: you can only access your own notifications")

    @router.post("/send-email", openapi_extra=route_operation("notifications.send_email"))
    async def send_email(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_email(payload)
        return JSONResponse(result)

    @router.post("/send-sms", openapi_extra=route_operation("notifications.send_sms"))
    async def send_sms(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_sms(payload)
        return JSONResponse(result)

    @router.post("/send-push", openapi_extra=route_operation("notifications.send_push"))
    async def send_push(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_push(payload)
        return JSONResponse(result)

    @router.post("/send-im", openapi_extra=route_operation("notifications.send_im"))
    async def send_im(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_im(payload)
        return JSONResponse(result)

    @router.post("/send-webhook", openapi_extra=route_operation("notifications.send_webhook"))
    async def send_webhook(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_webhook(payload)
        return JSONResponse(result)

    @router.post("/send-inbox", openapi_extra=route_operation("notifications.send_inbox"))
    async def send_inbox(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_inbox(payload)
        return JSONResponse(result)

    @router.post("/send-multi", openapi_extra=route_answer(_MULTI_RESULTS))
    async def send_multi(request: Request, payload: dict = Body(...), _: None = Depends(_admin_or_system)):
        result = await notifications.send_multi(payload)
        return JSONResponse(result)

    @router.get("/inbox/unread", openapi_extra=route_answer(_INBOX))
    async def get_unread_notifications(
        request: Request,
        user_id: str = Query(..., description="User ID"),
        limit: int = Query(50, description="Maximum number of notifications to fetch"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.fetch_unread({"user_id": user_id, "limit": limit})
        return JSONResponse(result)

    @router.get("/inbox", openapi_extra=route_answer(_INBOX))
    async def get_all_notifications(
        request: Request,
        user_id: str = Query(..., description="User ID"),
        limit: int = Query(50, description="Maximum number of notifications to fetch"),
        offset: int = Query(0, description="Number of notifications to skip"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.fetch_all({"user_id": user_id, "limit": limit, "offset": offset})
        return JSONResponse(result)

    @router.get("/inbox/count/unread", openapi_extra=route_answer(_COUNT))
    async def get_unread_count(
        request: Request,
        user_id: str = Query(..., description="User ID"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.count_unread({"user_id": user_id})
        return JSONResponse(result)

    @router.put("/inbox/{notification_id}/read", openapi_extra=route_answer(_UPDATED))
    async def mark_notification_read(
        request: Request,
        notification_id: str,
        user_id: str = Query(..., description="User ID"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.mark_read({"notification_id": notification_id, "user_id": user_id})
        return JSONResponse(result)

    @router.put("/inbox/read-all", openapi_extra=route_answer(_UPDATED))
    async def mark_all_read(
        request: Request,
        user_id: str = Query(..., description="User ID"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.mark_all_read({"user_id": user_id})
        return JSONResponse(result)

    @router.delete("/inbox/{notification_id}", openapi_extra=route_answer(_DELETED))
    async def delete_notification(
        request: Request,
        notification_id: str,
        user_id: str = Query(..., description="User ID"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.inbox.delete({"notification_id": notification_id, "user_id": user_id})
        return JSONResponse(result)

    @router.get("/event-types", openapi_extra=route_answer(_EVENT_TYPES))
    async def get_event_types(request: Request, _: dict = Depends(_require_auth)):
        result = await notifications.preferences.list_event_types()
        return JSONResponse(result)

    @router.get("/preferences", openapi_extra=route_answer(_PREFERENCES))
    async def get_preferences(
        request: Request,
        user_id: str = Query(..., description="User ID"),
        auth: dict = Depends(_require_auth),
    ):
        _check_ownership(auth, user_id)
        result = await notifications.preferences.get_all_preferences({"user_id": user_id})
        return JSONResponse(result)

    @router.put("/preferences/channel/{channel}", openapi_extra=route_answer(_PREFERENCE_SAVED))
    async def update_channel_preference(
        request: Request,
        channel: str,
        payload: dict = Body(...),
        auth: dict = Depends(_require_auth),
    ):
        user_id = payload.get('user_id')
        enabled = payload.get('enabled')
        if user_id is None:
            raise KirakException("user_id is required", code="MISSING_USER_ID", status_code=400)
        if enabled is None:
            raise KirakException("enabled field is required", code="MISSING_ENABLED", status_code=400)
        _check_ownership(auth, user_id)
        result = await notifications.preferences.set_channel_preference(
            {"user_id": user_id, "channel": channel, "enabled": enabled})
        return JSONResponse(result)

    @router.put("/preferences/event/{event_type}", openapi_extra=route_answer(_EVENT_PREFERENCE_SAVED))
    async def update_event_preference(
        request: Request,
        event_type: str,
        payload: dict = Body(...),
        auth: dict = Depends(_require_auth),
    ):
        user_id = payload.get('user_id')
        if user_id is None:
            raise KirakException("user_id is required", code="MISSING_USER_ID", status_code=400)
        _check_ownership(auth, user_id)
        result = await notifications.preferences.set_event_preference(
            {"user_id": user_id, "event_type": event_type, "channels": payload.get('channels')})
        return JSONResponse(result)

    @router.post("/preferences/reset", openapi_extra=route_answer({"type": "object", "properties": {}}))
    async def reset_preferences(request: Request, payload: dict = Body(...), auth: dict = Depends(_require_auth)):
        user_id = payload.get('user_id')
        if user_id is None:
            raise KirakException("user_id is required", code="MISSING_USER_ID", status_code=400)
        _check_ownership(auth, user_id)
        result = await notifications.preferences.reset_to_defaults({"user_id": user_id})
        return JSONResponse(result)

    return router
