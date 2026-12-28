"""kirak.core.runtime: run from config only, Kirak imports no Python that config names."""

import json
import sys
from pathlib import Path

import pytest

from kirak.core import runtime


class TestConfigOnly:
    """Run from config only, Kirak imports no Python that config names."""

    @pytest.fixture(autouse=True)
    def _config_only(self, monkeypatch):
        monkeypatch.setattr(runtime, "_config_only", True)

    def test_an_agent_output_schema_class_is_not_imported(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError

        module = tmp_path / "planted_schema.py"
        module.write_text("raise RuntimeError('imported')\n", encoding="utf-8")
        agents = tmp_path / "agents"
        agents.mkdir()
        (agents / "a.json").write_text(json.dumps({
            "name": "a", "model": "openai:gpt-4o", "output_schema": "planted_schema.Out"}), encoding="utf-8")
        sys.path.insert(0, str(tmp_path))
        try:
            with pytest.raises(AIConfigurationError, match="run from config only does not load"):
                load_agents(str(agents))
        finally:
            sys.path.remove(str(tmp_path))
        assert "planted_schema" not in sys.modules

    def test_a_project_template_is_not_imported(self, tmp_path):
        from kirak.notifications.utils.template_loader import load_template

        template = tmp_path / "welcome.py"
        template.write_text("raise RuntimeError('imported')\n", encoding="utf-8")
        with pytest.raises(ValueError, match="run from config only does not load"):
            load_template(template)

    def test_kirak_built_in_templates_still_load(self):
        import kirak.notifications
        from kirak.notifications.utils.template_loader import load_template

        built_in = Path(kirak.notifications.__file__).parent / "templates" / "email" / "welcome.py"
        assert callable(load_template(built_in))
