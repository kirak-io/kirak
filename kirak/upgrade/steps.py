# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The upgrade steps of every Kirak release (see kirak/upgrade/__init__.py).

A release that renames or removes something a project writes (a kirak.json key, a model
setting, an agent or MCP file field, a hook signature) adds one UpgradeStep per change here,
with that release's version, in the same change as the rename or removal:

    def _rename_log_dir(files: ProjectFiles) -> List[Problem]:
        manifest = files.manifest()
        if manifest is not None and "log_dir" in manifest:
            manifest["log_path"] = manifest.pop("log_dir")
        return []

    STEPS = (
        UpgradeStep("1.1.0", "rename-log-dir", "kirak.json: log_dir is now log_path", _rename_log_dir),
    )

A step edits JSON only; for Python files it returns needs_human(...) with the file and line.
"""
from __future__ import annotations

from typing import Tuple

from kirak.upgrade import UpgradeStep

STEPS: Tuple[UpgradeStep, ...] = ()
