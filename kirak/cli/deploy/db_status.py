# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""What a deployed project's database is at, from Studio: for `kirak db status --deployed`."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from kirak.cli.deploy import client, instances


def fetch_deployed_db_status(root: Path, instance: Optional[str] = None) -> Dict[str, Any]:
    """{"target", "live_version", "migrated_version", "dialect", "applied"}: the migration files (version ->
    checksum) the deployed database of the instance `instance` names (or the project's only one) has applied.
    Studio's refusal (NOT_DEPLOYED, ...) is raised with its own code."""
    project_id, auth = client.project_auth(root)
    data = client.studio_request("GET", f"/api/deploy/projects/{project_id}/db-status", auth,
                                 params=instances.instance_params(root, instance) or None)
    if not isinstance(data.get("applied"), dict):
        raise client.K1Error(client.STUDIO_ERROR, "Studio's answer has no applied migrations.")
    return data
