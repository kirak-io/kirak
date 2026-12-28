# SPDX-License-Identifier: Apache-2.0
"""An agent file and its instructions file saved with a UTF-8 BOM load, as
`kirak validate` accepts them."""
import json

from kirak.ai.agent_loader import load_agents

BOM = "\ufeff"


def test_an_agent_and_its_instructions_with_a_bom_load(tmp_path):
    agent = {"name": "helper", "model": "openai:gpt-4o", "instructions_file": "helper.md"}
    (tmp_path / "helper.json").write_text(BOM + json.dumps(agent), encoding="utf-8")
    # The BOM came before the frontmatter, so it was not stripped and reached the prompt.
    (tmp_path / "helper.md").write_text(BOM + "---\ntitle: Helper\n---\nBe brief.\n", encoding="utf-8")

    [definition] = load_agents(str(tmp_path))

    assert definition.name == "helper"
    assert definition.instructions == "Be brief."
