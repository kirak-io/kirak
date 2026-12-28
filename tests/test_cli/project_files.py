# SPDX-License-Identifier: Apache-2.0
"""Studio's .kirak/project.json for the CLI tests, in the shape Studio writes."""
import json
from pathlib import Path
from typing import Dict, Optional

from kirak.cli.deploy.state import write_project_json

PROJECT_ID = "0193f7a2-0000-7000-8000-000000000001"
PRODUCTION = "0193f7b0-0000-7000-8000-000000000002"
STAGING = "0193f7c4-0000-7000-8000-000000000003"


def studio_text(project_id: str = PROJECT_ID, instances: Optional[Dict[str, Dict[str, str]]] = None) -> str:
    """Studio's text for the project: {instance id: {name, type}}; one Essential "production" by default."""
    if instances is None:
        instances = {PRODUCTION: {"name": "production", "type": "essential"}}
    return json.dumps({"project_id": project_id, "instances": dict(sorted(instances.items()))}, indent=2) + "\n"


def write_studio_file(root: Path, project_id: str = PROJECT_ID,
                      instances: Optional[Dict[str, Dict[str, str]]] = None) -> str:
    text = studio_text(project_id, instances)
    assert write_project_json(root, text, project_id) is None
    return text


def instance_list(project_id: str = PROJECT_ID, instances: Optional[Dict[str, Dict[str, str]]] = None,
                  status: str = "running") -> dict:
    """Studio's GET .../instances data for the same instances."""
    text = studio_text(project_id, instances)
    rows = [{"id": instance_id, "name": entry["name"], "target": entry["type"], "status": status,
             "url": f"https://{entry['name']}.kirak.dev"}
            for instance_id, entry in json.loads(text)["instances"].items()]
    return {"project_id": project_id, "instances": rows, "new_instance": [], "project_json": text}
