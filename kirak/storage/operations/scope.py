# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Per-caller path scoping shared by every storage operation."""

import re
from typing import Any, Optional

from kirak.core.access_levels import ADMIN_ROLES, GUEST_ROLE
from kirak.core.exceptions import AuthenticationError, PermissionDenied, ValidationError

_SEGMENT_SEPARATORS = re.compile(r"[/\\]")


def scope_path(path: str, current_user: Optional[Any]) -> str:
    """
    Return the key an operation may touch for this caller.

    A guest is refused: dispatch() cannot tell an anonymous caller (an MCP guest, an agent
    run for one) from code that set no identity, so in-process code sets one (system for
    work no user owns). The admin tier uses the path as given. Any other caller is confined
    to keys under "{user_id}/", so users cannot read, overwrite, list or delete each other's
    files; one without a user id is refused rather than left unscoped. ".." is refused for
    every caller: on the local provider it would resolve out of the caller's directory.
    """
    if ".." in _SEGMENT_SEPARATORS.split(path):
        raise ValidationError("path must not contain '..' segments")
    role = (current_user or {}).get("role", GUEST_ROLE)
    if role == GUEST_ROLE:
        raise AuthenticationError("Authentication required")
    if role in ADMIN_ROLES:
        return path
    # get_auth_dependency resolves a caller to "user_id"; "id" / "sub" come from a user context set in code.
    user_id = current_user.get("user_id") or current_user.get("id") or current_user.get("sub")
    if not user_id:
        raise PermissionDenied("A signed-in caller without a user id cannot use storage", resource="storage", role=role)
    user_prefix = f"{user_id}/"
    if path.startswith(user_prefix):
        return path
    return f"{user_prefix}{path.lstrip('/')}"


def stored_path(path: str, filename: str) -> str:
    """The key an upload is stored under, ending in the uploaded file's extension, so the
    served file has the type it was validated as. A path with no extension takes it."""
    from ..processors.file_validator import file_extension

    name = _SEGMENT_SEPARATORS.split(path)[-1]
    if not name:
        raise ValidationError("path must name a file")
    file_ext = file_extension(filename)
    path_ext = file_extension(name)
    if not path_ext:
        return f"{path}.{file_ext}"
    if path_ext != file_ext:
        raise ValidationError(f"path extension '.{path_ext}' must match the file's '.{file_ext}'")
    return path
