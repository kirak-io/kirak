# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Upload file (document) operation."""

import mimetypes
from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError

from .failure import provider_failure
from .scope import scope_path, stored_path


async def _upload_file(
    storage,
    model_name: str,
    params: Dict[str, Any],
    current_user: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Validate and upload a document/file to the configured storage provider.

    Args:
        storage: Storage module instance
        model_name: Always "storage" (required by dispatch signature)
        params: {
            "file": bytes -- raw file content,
            "filename": str -- original filename,
            "path": str -- logical storage path,
            "provider": str -- optional provider instance name (default if omitted),
        }
        current_user: Optional authenticated user (unused, reserved for future RBAC)

    Returns:
        Canonical success envelope with
        data = { "url": str, "path": str, "filename": str, "size": int, "mime_type": str,
                 "provider": str }

        "path" is the stored key (after per-user scoping). For a private instance the "url"
        is signed and expires, so persist "path" (plus "provider") and call get_url to make
        a fresh URL when serving the file; do not store the URL.
    """
    # Resolve first so an unlisted provider fails before any work is done.
    provider = storage._get_provider(params.get("provider"))
    try:
        file_bytes: bytes = params.get("file")
        filename: str = params.get("filename", "file")
        path: str = params.get("path", "")

        if not file_bytes:
            raise ValidationError("file bytes are required")

        if not path:
            raise ValidationError("path is required")

        path = scope_path(path, current_user)

        # Validate extension and size
        from ..processors.file_validator import validate_file
        is_valid, error_msg = validate_file(file_bytes, filename, storage.config)
        if not is_valid:
            raise ValidationError(error_msg)
        path = stored_path(path, filename)

        # Determine MIME type
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or "application/octet-stream"

        url = await provider.upload(file_bytes, path, content_type=mime_type)

        return create_success_response(
            data={
                "url": url,
                "path": path,
                "filename": filename,
                "size": len(file_bytes),
                "mime_type": mime_type,
                "provider": provider.instance_name,
            },
            message="File uploaded successfully",
        )

    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"File upload failed: {e}", exc_info=True)
        raise provider_failure(provider, "File upload failed", e) from e
