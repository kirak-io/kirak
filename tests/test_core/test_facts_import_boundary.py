# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The facts layer (catalog, env, validation) must not load the web runtime or the MCP SDK.

Every `kirak validate`, `kirak catalog` and `kirak env` runs in a fresh process: Studio runs
one per call on uploaded bundles, coding agents run them after every edit. Loading FastAPI,
the CRUD engine and the MCP SDK cost about 5 s of each call for about 0.3 s of work. Each
case runs in a fresh interpreter, so imports made by other tests cannot hide one."""
import json
import subprocess
import sys

import pytest

from kirak.validation import KINDS

# Loaded only by an app (create_kirak_app, Kirak(...)) or by the command that serves MCP.
RUNTIME = ("kirak.kirak_instance", "fastapi", "starlette", "graphql", "mcp")

PROBE = """
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
{call}
print(json.dumps(sorted(m for m in {runtime!r} if m in sys.modules)))
"""

CALLS = {
    "import kirak": "import kirak",
    "installed_catalog": "from kirak import catalog; catalog.installed_catalog()",
    "project_catalog": "from kirak import catalog; catalog.project_catalog(root)",
    "env_requirements": "from kirak import catalog; catalog.env_requirements(root)",
    **{f"validate {kind}": f"from kirak.validation import validate_project; validate_project(root, {{}}, only={kind!r})"
       for kind in KINDS},
    "validate all": "from kirak.validation import validate_project; validate_project(root, {})",
}


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    """One file of every kind validate checks, with the settings that reach the AI and storage
    helpers (an agent budget, a storage provider). The agent names no output_schema: resolving
    one imports project code by design."""
    root = tmp_path_factory.mktemp("facts")
    (root / "kirak.json").write_text(json.dumps({
        "database": {"name": "app"},
        "modules": ["ai", "mcp", "integrations", "storage"],
        "storage": {"default_provider": "local", "providers": {"local": {"type": "local"}}},
        "integrations": {"providers": {"github": {"type": "oauth2", "client_id": "x", "profile": "github"}}},
    }), encoding="utf-8")
    for folder, name, data in (
        ("models", "orders", {"schema": {"email": {"type": "string"}}, "access": {"fetch": [{"role": "user"}]}}),
        ("agents", "helper", {"name": "helper", "model": "openai:gpt-4o", "instructions": "x",
                                "max_budget_usd": 1.0}),
        ("mcp", "support", {"name": "support", "description": "Support tools",
                            "tools": {"orders_fetch": {"operation": "orders.fetch"}}}),
    ):
        (root / folder).mkdir(exist_ok=True)
        (root / folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    return root


@pytest.mark.parametrize("name", list(CALLS))
def test_the_facts_layer_does_not_load_the_runtime(name, project):
    code = PROBE.format(call=CALLS[name], runtime=RUNTIME)
    done = subprocess.run([sys.executable, "-c", code, str(project)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == []
