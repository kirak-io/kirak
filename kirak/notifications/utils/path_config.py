# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import os
from pathlib import Path


def _resolve_base_path(configured_path: str) -> str:
    p = Path(configured_path)
    if p.is_absolute():
        return str(p)
    return str(Path(os.getcwd()) / p)


def _safe_join(base_dir: str, name: str, kind: str) -> str:
    """Join base_dir and name, raising ValueError on path traversal."""
    base_resolved = Path(base_dir).resolve()
    full_path = (base_resolved / name).resolve()
    try:
        full_path.relative_to(base_resolved)
    except ValueError:
        raise ValueError(f"Path traversal detected in {kind} name: '{name}'")
    return str(full_path)


def get_attachment_path(attachment_name: str, base_path: str) -> str:
    resolved = _resolve_base_path(base_path)
    base = Path(resolved)
    if not base.exists():
        raise FileNotFoundError(f"Attachment directory not found: {resolved}")
    return _safe_join(resolved, attachment_name, "attachment")
