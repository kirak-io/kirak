# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
General asset resolver for Kirak modules.

Resolution order for resolve_asset(module, *parts, assets_path=None):
  1. {assets_path}/{module}/{*parts}          -- if assets_path is configured in kirak.json
     OR {project_root}/assets/{module}/{*parts} -- convention default (no config needed)
  2. {kirak_pkg}/{module}/{*parts}            -- core default

Set assets_path in kirak.json to point Kirak at a non-standard assets directory.
Otherwise, drop files under assets/{module}/ in the project root to override any
core module asset with zero configuration.
"""
import os
from pathlib import Path
from typing import Optional

_KIRAK_PKG = Path(__file__).parent.parent


def _project_root() -> Path:
    return Path(os.getcwd())


def _safe_join(base: Path, *parts: str) -> Path:
    """Join parts onto base, raising ValueError on path traversal."""
    base_resolved = base.resolve()
    candidate = base_resolved
    for part in parts:
        candidate = (candidate / part).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError:
        raise ValueError(f"Path traversal detected in asset path: {parts!r}")
    return candidate


def resolve_asset(module: str, *parts: str, assets_path: Optional[str] = None) -> Path:
    """
    Resolve an asset path for the given module.

    If assets_path is provided (from kirak.json), it replaces the default
    assets/ convention as the developer override root.

    Raises FileNotFoundError if not found in either location.
    """
    if assets_path:
        root = Path(assets_path) if Path(assets_path).is_absolute() else _project_root() / assets_path
    else:
        root = _project_root() / "assets"

    dev_path = _safe_join(root / module, *parts)
    if dev_path.exists():
        return dev_path

    core_path = _safe_join(_KIRAK_PKG / module, *parts)
    if core_path.exists():
        return core_path

    dev_checked = str(root / module / "/".join(parts))
    core_checked = f"kirak/{module}/{'/'.join(parts)}"
    raise FileNotFoundError(
        f"Asset not found for module '{module}': {'/'.join(parts)}. "
        f"Checked: {dev_checked}, {core_checked}"
    )
