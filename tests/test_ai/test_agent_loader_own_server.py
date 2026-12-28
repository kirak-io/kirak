# SPDX-License-Identifier: Apache-2.0
"""A toolset with no 'url' names the project's own MCP server, looked up in the mcp/
folder next to the agents/ folder the agent was loaded from, not in the working directory."""
import json

import pytest

from kirak.ai import agent_loader
from kirak.ai.agent_loader import load_agents
from kirak.ai.exceptions import AIConfigurationError

AGENT = {"name": "helper", "model": "openai:gpt-4o", "instructions": "Be brief.",
         "toolsets": {"catalog": {}}}


@pytest.fixture
def project(tmp_path, monkeypatch):
    # The FastMCP client is an optional extra; its presence is not what is tested here.
    monkeypatch.setattr(agent_loader, "_validate_toolsets_env", lambda entries, path: None)
    root = tmp_path / "project"
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "helper.json").write_text(json.dumps(AGENT), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return root


def test_the_server_file_is_found_next_to_the_agents_folder(project):
    (project / "mcp").mkdir()
    (project / "mcp" / "catalog.json").write_text("{}", encoding="utf-8")

    [definition] = load_agents(str(project / "agents"))

    assert [t.name for t in definition.toolsets] == ["catalog"]


def test_a_server_file_in_the_working_directory_does_not_count(project, tmp_path):
    (tmp_path / "elsewhere" / "mcp").mkdir()
    (tmp_path / "elsewhere" / "mcp" / "catalog.json").write_text("{}", encoding="utf-8")

    with pytest.raises(AIConfigurationError, match="mcp/catalog.json does not exist"):
        load_agents(str(project / "agents"))
