# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Upload image operation with compress, resize, and thumbnail generation."""

import mimetypes
from typing import Any, Dict, List, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, ValidationError

from .failure import provider_failure
from .scope import scope_path, stored_path


async def _predict_thumbnail_urls(provider, original_path: str, sizes: List[Dict]) -> Dict[str, str]:
    """
    Pre-compute thumbnail URLs before they are generated.

    Naming is deterministic (filename_sm.jpg etc.), so each thumbnail's URL can be minted
    now, even in background mode. get_url signs each path on a private instance; the serve
    route returns 404 until the background task has stored the file.
    """
    from ..processors.image_processor import build_thumbnail_path

    thumbnails: Dict[str, str] = {}
    for size in sizes:
        name = size["name"]
        thumb_path = build_thumbnail_path(original_path, name)
        thumbnails[name] = await provider.get_url(thumb_path)
    return thumbnails


async def _generate_and_upload_thumbnails(
    storage,
    provider,
    processed_bytes: bytes,
    filename: str,
    original_path: str,
    sizes: List[Dict],
    mime_type: str,
) -> Dict[str, str]:
    """
    Generate and upload all thumbnail variants. Used for both sync and background modes.
    """
    from ..processors.image_processor import build_thumbnail_path, generate_thumbnail_bytes

    thumbnails: Dict[str, str] = {}

    for size in sizes:
        name = size["name"]
        width = size["width"]
        height = size["height"]

        thumb_bytes = generate_thumbnail_bytes(
            processed_bytes,
            filename,
            width,
            height,
            quality=storage.config.image_compress_quality,
        )
        thumb_path = build_thumbnail_path(original_path, name)
        thumb_url = await provider.upload(thumb_bytes, thumb_path, content_type=mime_type)
        thumbnails[name] = thumb_url

    return thumbnails


def _resolve_thumbnail_sizes(storage, thumbnails_param) -> List[Dict]:
    """Return the sizes to generate (empty for none); refuse a request that cannot be served."""
    from ..processors.image_processor import THUMBNAIL_NAME_PATTERN, parse_thumbnail_sizes

    if thumbnails_param is True:
        if not storage.config.default_thumbnails:
            raise ValidationError(
                "thumbnails=True requires storage.default_thumbnails to be set in kirak.json. "
                "Example: sm:100x100,md:300x300,lg:600x600"
            )
        sizes = parse_thumbnail_sizes(storage.config.default_thumbnails)
    else:
        sizes = thumbnails_param or []

    for size in sizes:
        if not THUMBNAIL_NAME_PATTERN.fullmatch(size["name"]):
            raise ValidationError(
                f"Thumbnail name '{size['name']}' may use only letters, digits, '_' and '-'"
            )
    return sizes


async def _upload_image(
    storage,
    model_name: str,
    params: Dict[str, Any],
    current_user: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Validate, process, and upload an image to the configured storage provider.

    Pipeline: validate -> compress -> resize -> upload original -> thumbnails

    Args:
        storage: Storage module instance
        model_name: Always "storage" (required by dispatch signature)
        params: {
            "file": bytes -- raw image content,
            "filename": str -- original filename,
            "path": str -- logical storage path,
            "thumbnails": True | list[{name, width, height}] | None,
            "background_tasks": FastAPI BackgroundTasks instance | None,
            "provider": str -- optional provider instance name (default if omitted),
        }
        current_user: Optional authenticated user (reserved for future RBAC)

    Returns:
        Canonical success envelope with data = {
            "provider": str,                  # instance that stored the files
            "original": str,                  # URL of the original (signed on a private instance)
            "path": str,                      # stored key of the original, after per-user scoping
            "thumbnails": {"sm": str, ...},   # only if thumbnails requested
            "processing": True,               # only in background mode
        }

        For a private instance "original" (and each thumbnail URL) is signed and expires, so
        persist "path" (plus "provider") and call get_url to serve the image; do not store
        the URL. Thumbnail paths are the original path with a _<name> suffix.
    """
    # Resolve first so an unlisted provider fails before any processing.
    provider = storage._get_provider(params.get("provider"))
    try:
        file_bytes: bytes = params.get("file")
        filename: str = params.get("filename", "image.jpg")
        path: str = params.get("path", "")
        thumbnails_param = params.get("thumbnails")  # True | list | None
        background_tasks = params.get("background_tasks")

        if not file_bytes:
            raise ValidationError("file bytes are required")

        if not path:
            raise ValidationError("path is required")

        path = scope_path(path, current_user)

        # Validate extension and size
        from ..processors.file_validator import validate_image
        is_valid, error_msg = validate_image(file_bytes, filename, storage.config)
        if not is_valid:
            raise ValidationError(error_msg)
        path = stored_path(path, filename)

        # Determine MIME type
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or "image/jpeg"

        # Process: compress + resize original
        from ..processors.image_processor import process_image
        try:
            processed_bytes, _ = process_image(file_bytes, filename, storage.config)
        except (OSError, SyntaxError) as e:  # Pillow's errors for a corrupt or truncated image
            raise ValidationError(f"The image could not be decoded ({e})") from e

        # Check the sizes before storing anything: a refused request must leave no files behind
        sizes = _resolve_thumbnail_sizes(storage, thumbnails_param)

        # Upload original
        original_url = await provider.upload(processed_bytes, path, content_type=mime_type)

        if not sizes:
            return create_success_response(
                data={"original": original_url, "path": path, "provider": provider.instance_name},
                message="Image uploaded successfully")

        # Background mode -- return predicted URLs immediately, process async
        if storage.config.thumbnail_mode == "background" and background_tasks is not None:
            predicted = await _predict_thumbnail_urls(provider, path, sizes)
            background_tasks.add_task(
                _generate_and_upload_thumbnails,
                storage,
                provider,
                processed_bytes,
                filename,
                path,
                sizes,
                mime_type,
            )
            return create_success_response(
                data={
                    "processing": True,
                    "original": original_url,
                    "path": path,
                    "thumbnails": predicted,
                    "provider": provider.instance_name,
                },
                message="Image uploaded; thumbnails processing",
            )

        # Sync mode -- generate and upload all thumbnails before returning
        thumbnail_urls = await _generate_and_upload_thumbnails(
            storage, provider, processed_bytes, filename, path, sizes, mime_type
        )

        return create_success_response(
            data={"original": original_url, "path": path, "thumbnails": thumbnail_urls,
                  "provider": provider.instance_name},
            message="Image uploaded successfully",
        )

    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"Image upload failed: {e}", exc_info=True)
        raise provider_failure(provider, "Image upload failed", e) from e
