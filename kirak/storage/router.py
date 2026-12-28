# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""FastAPI router for the Storage module."""

from fastapi import APIRouter, BackgroundTasks, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from kirak.auth.operations.get_current_user import require_access, resolve_caller
from kirak.core import access_levels
from kirak.core.exceptions import ValidationError
from kirak.core.route_operation import route_operation


_UPLOAD_RATE = 60  # req/min per user; cost control, not CRUD throughput


async def _check_upload_rate_limit(request: Request, caller: dict) -> tuple:
    """Per user: both upload routes refuse a guest before this runs."""
    from kirak.core.utils import crud_rate_limit
    key = f"storage:upload:user:{caller.get('user_id') or caller.get('id')}"
    db = None
    try:
        db = request.app.state.db
    except Exception:
        pass
    return await crud_rate_limit.enforce_rate_limit(key, _UPLOAD_RATE, 60, db=db)


def get_router(storage) -> APIRouter:
    """
    Build and return the Storage APIRouter.

    Endpoints (all require auth; accepts a Bearer JWT or API key):
        POST   /storage/upload/image   -- upload and process an image
        POST   /storage/upload/file    -- upload a document/binary file
        DELETE /storage/delete         -- delete a file (optionally with thumbnails)
        GET    /storage/url            -- get the URL for a file (signed when private)
        GET    /storage/list           -- list files under a prefix
    """
    router = APIRouter(tags=["storage"])

    async def _resolve_caller(request: Request) -> dict:
        caller = await resolve_caller(storage.auth, request)
        require_access(access_levels.USER, caller)
        return caller

    @router.post("/upload/image", openapi_extra=route_operation("storage.upload_image"))
    async def upload_image(
        request: Request,
        background_tasks: BackgroundTasks,
        file: UploadFile = File(...),
        path: str = Form(...),
        thumbnails: str = Form(None),  # "true" | JSON array string | absent
        provider: str = Form(None),
    ):
        """
        Upload an image with optional compression, resize, and thumbnail generation.

        Form fields:
            file       -- image file (multipart)
            path       -- logical storage path (e.g. images/articles/abc.jpg)
            thumbnails -- "true" to use env defaults, or JSON like
                         '[{"name":"sm","width":100,"height":100}]'
            provider   -- optional provider instance name (default provider if omitted)
        """
        caller = await _resolve_caller(request)
        rl_response, _ = await _check_upload_rate_limit(request, caller)
        if rl_response is not None:
            return rl_response
        file_bytes = await file.read()
        filename = file.filename or "image.jpg"

        # Parse thumbnails param
        thumb_param = None
        if thumbnails:
            t = thumbnails.strip().lower()
            if t == "true":
                thumb_param = True
            else:
                import json
                try:
                    thumb_param = json.loads(thumbnails)
                except Exception:
                    raise ValidationError(
                        "thumbnails must be 'true' or a JSON array of size objects")

        result = await storage.upload_image({
            "file": file_bytes,
            "path": path,
            "filename": filename,
            "thumbnails": thumb_param,
            "background_tasks": background_tasks,
            "provider": provider,
        })
        return JSONResponse(content=result)

    @router.post("/upload/file", openapi_extra=route_operation("storage.upload_file"))
    async def upload_file(
        request: Request,
        file: UploadFile = File(...),
        path: str = Form(...),
        provider: str = Form(None),
    ):
        """
        Upload a document or binary file (PDF, DOCX, etc.).

        Form fields:
            file     -- the file to upload (multipart)
            path     -- logical storage path (e.g. files/documents/report.pdf)
            provider -- optional provider instance name (default provider if omitted)
        """
        caller = await _resolve_caller(request)
        rl_response, _ = await _check_upload_rate_limit(request, caller)
        if rl_response is not None:
            return rl_response
        file_bytes = await file.read()
        filename = file.filename or "file"

        result = await storage.upload_file({
            "file": file_bytes,
            "path": path,
            "filename": filename,
            "provider": provider,
        })
        return JSONResponse(content=result)

    @router.delete("/delete", openapi_extra=route_operation("storage.delete"))
    async def delete_file(
        request: Request,
        path: str = Query(...),
        with_thumbnails: bool = Query(False),
        provider: str = Query(None),
    ):
        """
        Delete a file from storage.

        Query params:
            path            -- logical path to delete
            with_thumbnails -- also delete thumbnail variants (default: false)
            provider        -- the instance that holds the file (default provider if omitted)
        """
        await _resolve_caller(request)
        result = await storage.delete(
            {"path": path, "with_thumbnails": with_thumbnails, "provider": provider}
        )
        return JSONResponse(content=result)

    @router.get("/url", openapi_extra=route_operation("storage.get_url"))
    async def get_url(
        request: Request,
        path: str = Query(...),
        expires: int = Query(None),
        provider: str = Query(None),
    ):
        """
        Get the URL for a stored file.

        Query params:
            path    -- logical storage path
            expires -- optional presigned URL expiry in seconds (cloud providers only)
            provider -- the instance that holds the file (default provider if omitted)
        """
        await _resolve_caller(request)
        result = await storage.get_url({"path": path, "expires": expires, "provider": provider})
        return JSONResponse(content=result)

    @router.get("/list", openapi_extra=route_operation("storage.list"))
    async def list_files(
        request: Request,
        prefix: str = Query(""),
        provider: str = Query(None),
    ):
        """
        List files under a path prefix.

        Query params:
            prefix   -- path prefix to list under (e.g. images/articles/)
            provider -- the instance to list (default provider if omitted)
        """
        await _resolve_caller(request)
        result = await storage.list({"prefix": prefix, "provider": provider})
        return JSONResponse(content=result)

    return router
