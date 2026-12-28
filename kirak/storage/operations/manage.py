# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Delete, get_url and list operations, and reading a file: act on stored keys, scoped to the caller."""

from typing import Any, Dict, Optional

from kirak.core.error_response import create_success_response
from kirak.core.exceptions import KirakException, NotFoundError

from .failure import provider_failure
from .scope import scope_path


async def _delete(
    storage,
    model_name: str,
    params: Dict[str, Any],
    current_user: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Delete a file, and optionally every thumbnail variant of it, at any size.

    Args:
        params: {"path": str, "with_thumbnails": bool, "provider": str | None}

    Returns:
        Canonical success envelope with data = {"path": str} (the scoped key).
    """
    provider = storage._get_provider(params.get("provider"))
    path = scope_path(params["path"], current_user)
    try:
        await provider.delete(path)

        if params.get("with_thumbnails"):
            from ..processors.image_processor import thumbnail_prefix
            for item in await provider.list_files(thumbnail_prefix(path)):
                await provider.delete(item["path"])

        return create_success_response(data={"path": path}, message="File deleted")

    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"Delete failed for path '{path}': {e}", exc_info=True)
        raise provider_failure(provider, "Failed to delete file", e) from e


async def _get_url(
    storage,
    model_name: str,
    params: Dict[str, Any],
    current_user: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Public URL of a file, or a presigned one when expires is set.

    Args:
        params: {"path": str, "expires": int | None, "provider": str | None}

    Returns:
        Canonical success envelope with data = {"url": str}.
    """
    provider = storage._get_provider(params.get("provider"))
    path = scope_path(params["path"], current_user)
    try:
        url = await provider.get_url(path, expires=params.get("expires"))
        return create_success_response(data={"url": url}, message="URL generated")
    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"get_url failed for path '{path}': {e}", exc_info=True)
        raise provider_failure(provider, "Failed to generate file URL", e) from e


async def _list(
    storage,
    model_name: str,
    params: Dict[str, Any],
    current_user: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    List files under a prefix.

    Args:
        params: {"prefix": str, "provider": str | None}

    Returns:
        Canonical success envelope with data = {"files": [{"path", "size", "url", ...}]}.
    """
    provider = storage._get_provider(params.get("provider"))
    prefix = scope_path(params.get("prefix", ""), current_user)
    try:
        files = await provider.list_files(prefix)
        return create_success_response(data={"files": files}, message=f"{len(files)} file(s)")
    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"list failed for prefix '{prefix}': {e}", exc_info=True)
        raise provider_failure(provider, "Failed to list files", e) from e



async def read_file(storage, path: str, provider_name: Optional[str], max_bytes: int,
                    current_user: Optional[Any]) -> bytes:
    """
    The bytes of the file at path, scoped to current_user like every storage operation.

    Kirak's own use (files sent to an AI model): not a module operation, so there is no public
    kirak.storage.read, no route and no hooks. NotFoundError when there is no file; ValidationError
    past max_bytes.
    """
    provider = storage._get_provider(provider_name)
    key = scope_path(path, current_user)
    try:
        content = await provider.read(key, max_bytes)
    except KirakException:
        raise
    except Exception as e:
        storage.logger.error(f"Read failed for path '{key}': {e}", exc_info=True)
        raise provider_failure(provider, "Failed to read file", e) from e
    if content is None:
        raise NotFoundError(f"No file at '{path}'", resource_type="file", resource_id=path)
    return content
