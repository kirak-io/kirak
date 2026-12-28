# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The credentials of the customer's own cloud are added in Kirak Studio. The CLI neither reads nor sends them,
and masks the ones it finds where it runs."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from kirak.cli.project import developer_env, find_project_root
from kirak.core.redact import Redactor

PREFIX = "KIRAK_HOSTING_"  # every cloud credential's variable starts with it, whichever the cloud
def redactor(start: Optional[Path] = None) -> Redactor:
    """developer_redactor() that also masks every KIRAK_HOSTING_* variable, whatever the rest of its name."""
    from kirak.catalog.env import declared_secret_names

    env = developer_env(find_project_root(start))
    hosting_names = {name for name in env if name.startswith(PREFIX)}
    return Redactor.from_env(env, declared_secret_names() | hosting_names)
