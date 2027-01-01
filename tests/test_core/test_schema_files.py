# SPDX-License-Identifier: Apache-2.0
"""Tests for the packaged config-file schemas (kirak/schemas/) and `kirak schema`."""

import dataclasses
import json
import logging
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kirak import schemas
from kirak.__version__ import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = REPO_ROOT / "examples"


def _walk_properties(node, path="#"):
    """Yield (path, schema) for every entry under a "properties" or "definitions" block.

    "if" blocks are skipped: their properties state a condition, they do not declare keys.
    """
    if isinstance(node, dict):
        for block in ("properties", "definitions"):
            for key, child in (node.get(block) or {}).items():
                yield f"{path}/{block}/{key}", child
        for key, child in node.items():
            if key == "if":
                continue
            yield from _walk_properties(child, f"{path}/{key}")
    elif isinstance(node, list):
        for index, child in enumerate(node):
            yield from _walk_properties(child, f"{path}/{index}")


def _resolved_description(schema_name, child):
    if child.get("description"):
        return child["description"]
    ref = child.get("$ref", "")
    if ref.startswith("#/definitions/"):
        target = schemas.load_schema(schema_name)["definitions"][ref.split("/")[-1]]
        return target.get("description")
    return None


class TestPackagedSchemas:
    @pytest.mark.parametrize("name", schemas.SCHEMA_NAMES)
    def test_every_schema_is_a_draft7_schema(self, name):
        from jsonschema import Draft7Validator
        Draft7Validator.check_schema(schemas.load_schema(name))

    @pytest.mark.parametrize("name", schemas.SCHEMA_NAMES)
    def test_every_key_has_a_description(self, name):
        schema = schemas.load_schema(name)
        assert schema.get("description"), f"{name}: top-level description missing"
        missing = [
            path for path, child in _walk_properties(schema)
            if isinstance(child, dict) and not _resolved_description(name, child)
        ]
        assert missing == [], f"{name}: keys without a description: {missing}"

    def test_load_schema_returns_a_copy(self):
        schemas.load_schema("models")["title"] = "changed"
        assert schemas.load_schema("models")["title"] != "changed"

    def test_unknown_schema_name_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown schema"):
            schemas.load_schema("nope")

    def test_models_schema_resolves_the_model_schema_locally(self):
        errors = list(schemas.iter_errors("models", {"posts": {"table": "posts"}}))
        assert [e.message for e in errors] == ["'schema' is a required property"]


class TestManifestSchemaMatchesTheCode:
    """kirak.json is declared twice (schema file and dataclasses); they must agree."""

    def _sections(self):
        from kirak.core import manifest as m
        return {
            "database": m.DatabaseManifest, "branding": m.BrandingManifest, "cors": m.CorsManifest,
            "docs": m.DocsManifest, "openapi": m.OpenAPIManifest, "sdk": m.SdkManifest,
            "auth": m.AuthManifest, "rate_limit": m.RateLimitManifest, "cache": m.CacheManifest,
            "notifications": m.NotificationsManifest, "storage": m.StorageManifest,
            "scheduler": m.SchedulerManifest, "monitoring": m.MonitoringManifest, "ai": m.AIManifest,
            "payments": m.PaymentsManifest, "vector": m.VectorManifest,
        }

    def test_top_level_keys_match_the_manifest_dataclass(self):
        from kirak.core.manifest import KirakManifest
        fields = {f.name for f in dataclasses.fields(KirakManifest) if not f.name.startswith("_")}
        properties = set(schemas.load_schema("manifest")["properties"]) - {schemas.SCHEMA_KEY}
        assert fields == properties

    def test_every_section_matches_its_dataclass(self):
        properties = schemas.load_schema("manifest")["properties"]
        for section, cls in self._sections().items():
            fields = {f.name for f in dataclasses.fields(cls)}
            assert fields == set(properties[section]["properties"]), section

    def test_social_settings_match_the_known_social_fields(self):
        from kirak.core.manifest import GENERIC_SOCIAL_FIELDS, SOCIAL_PROVIDER_FIELDS
        social = schemas.load_schema("manifest")["properties"]["auth"]["properties"]["social"]
        known = set(GENERIC_SOCIAL_FIELDS) | {f for fields in SOCIAL_PROVIDER_FIELDS.values() for f in fields}
        assert set(social["additionalProperties"]["properties"]) == known


class TestSamplesStillValidate:
    @pytest.mark.parametrize("path", sorted(EXAMPLES.rglob("kirak.json")), ids=lambda p: str(p.relative_to(EXAMPLES)))
    def test_example_manifests(self, path):
        from kirak.core.manifest import _validate
        _validate(json.loads(path.read_text(encoding="utf-8")), path)

    @pytest.mark.parametrize("models_dir", sorted(EXAMPLES.rglob("models")), ids=lambda p: str(p.relative_to(EXAMPLES)))
    def test_example_models(self, models_dir):
        from kirak.core.models_schema import validate_models_config
        models = {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in models_dir.glob("*.json")}
        assert validate_models_config(models) == (True, "")

    def test_bundled_module_models(self):
        from kirak.core.models_schema import validate_models_config
        for path in (REPO_ROOT / "kirak").rglob("*_models.json"):
            assert validate_models_config(json.loads(path.read_text(encoding="utf-8"))) == (True, ""), path

    def test_example_agents(self):
        from kirak.ai.agent_loader import load_agents
        assert {a.name for a in load_agents(str(EXAMPLES / "agents"))} == {"customer-support", "knowledge-base"}

    def test_models_error_message_is_unchanged(self):
        from kirak.core.models_schema import validate_models_config
        ok, message = validate_models_config({"posts": {"table": "posts", "schema": {"title": {"type": "str"}}}})
        assert not ok
        assert message.startswith("Invalid models.json: 'str' is not one of [")
        assert message.endswith("at path 'posts.schema.title.type'")

    def test_a_model_without_fields_is_told_to_add_one(self):
        from kirak.core.models_schema import validate_models_config
        ok, message = validate_models_config({"posts": {"table": "posts", "schema": {}}})
        assert not ok
        assert message == "Model 'posts' has no fields. Add at least one to its 'schema'."

    def test_manifest_error_message_is_unchanged(self, tmp_path):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(json.dumps({"databse": {}}), encoding="utf-8")
        with pytest.raises(ValueError, match=r"kirak.json validation failed .*'databse' was unexpected"):
            load_manifest(tmp_path)


class TestSchemaKeyIsIgnored:
    SCHEMA_URL = ".kirak/models.schema.json"

    def _model(self):
        return {"table": "posts", "schema": {"title": {"type": "string"}}}

    def _kirak(self, tmp_path, models_path):
        from kirak.kirak_instance import Kirak
        return Kirak.__new__(Kirak)._load_models(str(models_path))

    def test_single_models_file(self, tmp_path):
        path = tmp_path / "models.json"
        path.write_text(json.dumps({"$schema": self.SCHEMA_URL, "posts": self._model()}), encoding="utf-8")
        assert set(self._kirak(tmp_path, path)) == {"posts"}

    def test_per_model_file(self, tmp_path):
        models = tmp_path / "models"
        models.mkdir()
        (models / "posts.json").write_text(json.dumps({"$schema": "../.kirak/model.schema.json", **self._model()}), encoding="utf-8")
        assert self._kirak(tmp_path, models) == {"posts": self._model()}

    def test_cli_model_loader(self, tmp_path, monkeypatch):
        from kirak.cli import migration_diff
        (tmp_path / "models.json").write_text(json.dumps({"$schema": self.SCHEMA_URL, "posts": self._model()}), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert "$schema" not in migration_diff._load_project_models()

    def test_kirak_json_and_local_override(self, tmp_path):
        from kirak.core.manifest import load_manifest
        (tmp_path / "kirak.json").write_text(json.dumps({"$schema": ".kirak/manifest.schema.json", "title": "A"}), encoding="utf-8")
        (tmp_path / "kirak.local.json").write_text(json.dumps({"$schema": ".kirak/manifest.schema.json", "title": "B"}), encoding="utf-8")
        assert load_manifest(tmp_path).title == "B"

    def test_agent_file(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        (tmp_path / "a.json").write_text(json.dumps({
            "$schema": "../.kirak/agent.schema.json", "name": "a", "model": "openai:gpt-4o", "instructions": "x",
        }), encoding="utf-8")
        assert load_agents(str(tmp_path))[0].name == "a"


class TestAgentSchema:
    def _load(self, tmp_path, **fields):
        from kirak.ai.agent_loader import load_agents
        data = {"name": "a", "model": "openai:gpt-4o", "instructions": "x", **fields}
        (tmp_path / "a.json").write_text(json.dumps(data), encoding="utf-8")
        return load_agents(str(tmp_path))[0]

    def _rejects(self, tmp_path, match, **fields):
        from kirak.ai.exceptions import AIConfigurationError
        with pytest.raises(AIConfigurationError, match=match):
            self._load(tmp_path, **fields)

    def test_unknown_key_is_rejected(self, tmp_path):
        self._rejects(tmp_path, r"'max_turn' was unexpected", max_turn=50)

    def test_wrong_type_is_rejected(self, tmp_path):
        self._rejects(tmp_path, r"'ten' is not of type 'integer' \(at 'max_turns'\)", max_turns="ten")

    def test_quality_threshold_range(self, tmp_path):
        self._rejects(tmp_path, r"quality_threshold", quality_threshold=4)

    def test_goal_condition_needs_a_reviewer(self, tmp_path):
        self._rejects(tmp_path, r"'goal_condition' requires 'reviewer_model'", goal_condition="len(output) > 1")

    def test_old_array_format_rejected(self, tmp_path):
        self._rejects(tmp_path, r"is not of type 'object'", tools=[{"ref": "order.fetch"}])

    def test_old_string_shorthand_rejected(self, tmp_path):
        self._rejects(tmp_path, r"is not of type 'object'", tools=["customer.list"])

    def test_invalid_tool_key_pattern_rejected(self, tmp_path):
        self._rejects(tmp_path, r"a tool key must be a name", tools={"customer.fetch": {"operation": "customer.fetch"}})

    def test_tool_operation_is_required(self, tmp_path):
        self._rejects(tmp_path, r"missing required fields: operation", tools={"customer_fetch": {}})

    def test_unknown_tool_key_is_rejected(self, tmp_path):
        self._rejects(tmp_path, r"'timout' was unexpected", tools={"order_list": {"operation": "order.list", "timout": 5}})

    def test_tool_fixed_and_params_are_kept(self, tmp_path):
        fixed = {"namespace": "support"}
        params = {"index": {"enum": ["kb"]}, "top_k": {"minimum": 1, "maximum": 20}}
        agent = self._load(tmp_path, tools={"kb_search": {"operation": "vector.search", "fixed": fixed, "params": params}})
        assert (agent.tools[0].fixed, agent.tools[0].params) == (fixed, params)

    def test_every_documented_key_loads(self, tmp_path):
        agent = self._load(
            tmp_path, description="d", tools={"customer_get": {"operation": "customer.get"}}, input_schema={"type": "object"},
            conversation=False, max_turns=3, max_budget_usd=0.5, require_tool_use=True, access="Guest",
            rate_limit_per_minute=10, goal_condition="True", max_iterations=2,
            reviewer_model="openai:gpt-4o-mini", quality_rubric="r", quality_threshold=3, temperature=0.2,
            thinking="low",
        )
        assert (agent.access, agent.max_iterations, agent.temperature, agent.thinking) == ("Guest", 2, 0.2, "low")

    @pytest.mark.parametrize("value", [True, False, "minimal", "xhigh"])
    def test_thinking_values_load(self, tmp_path, value):
        assert self._load(tmp_path, thinking=value).thinking == value

    @pytest.mark.parametrize("value", ["max", 1024, "LOW"])
    def test_invalid_thinking_rejected(self, tmp_path, value):
        self._rejects(tmp_path, r"'thinking' must be true, false", thinking=value)


class TestSchemaCommand:
    def _run(self, *args):
        from kirak.cli import _app
        return CliRunner().invoke(_app, ["schema", *args])

    def test_writes_every_schema_with_the_version_stamp(self, tmp_path):
        result = self._run("--dir", str(tmp_path))
        assert result.exit_code == 0, result.output
        for name in schemas.SCHEMA_NAMES:
            written = json.loads((tmp_path / ".kirak" / schemas.file_name(name)).read_text(encoding="utf-8"))
            assert written == {**schemas.load_schema(name), schemas.VERSION_KEY: __version__}

    def test_print_writes_one_schema_to_stdout(self, tmp_path):
        result = self._run("--print", "agent")
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {**schemas.load_schema("agent"), schemas.VERSION_KEY: __version__}

    def test_print_rejects_an_unknown_name(self):
        result = self._run("--print", "nope")
        assert result.exit_code == 2

    def test_exported_models_schema_resolves_its_sibling(self, tmp_path):
        """Editors resolve "$ref": "model.schema.json" next to the exported models schema."""
        self._run("--dir", str(tmp_path))
        exported = json.loads((tmp_path / ".kirak" / "models.schema.json").read_text(encoding="utf-8"))
        assert exported["additionalProperties"]["$ref"] == "model.schema.json"
        assert (tmp_path / ".kirak" / "model.schema.json").is_file()


class TestStaleExports:
    def _export(self, tmp_path, version):
        target = tmp_path / schemas.EXPORT_DIR
        target.mkdir(exist_ok=True)
        path = target / schemas.file_name("models")
        path.write_text(json.dumps(schemas.export_schema("models", version)), encoding="utf-8")
        return path

    def test_nothing_exported_is_not_stale(self, tmp_path):
        assert schemas.stale_exports(tmp_path, "1.0.0") == []

    def test_same_version_is_not_stale(self, tmp_path):
        self._export(tmp_path, "1.0.0")
        assert schemas.stale_exports(tmp_path, "1.0.0") == []

    def test_other_version_is_stale(self, tmp_path):
        path = self._export(tmp_path, "0.9.0")
        assert schemas.stale_exports(tmp_path, "1.0.0") == [path]

    def test_unreadable_export_is_stale(self, tmp_path):
        path = self._export(tmp_path, "1.0.0")
        path.write_text("{ broken", encoding="utf-8")
        assert schemas.stale_exports(tmp_path, "1.0.0") == [path]

    def test_startup_warns_once_about_stale_exports(self, tmp_path, caplog):
        from kirak.kirak_instance import Kirak
        self._export(tmp_path, "0.0.0-old")
        with caplog.at_level(logging.WARNING):
            Kirak._warn_if_exported_schemas_stale(tmp_path)
        messages = [r.getMessage() for r in caplog.records if "kirak schema" in r.getMessage()]
        assert len(messages) == 1

    def test_startup_is_quiet_when_exports_are_current(self, tmp_path, caplog):
        from kirak.kirak_instance import Kirak
        self._export(tmp_path, __version__)
        with caplog.at_level(logging.WARNING):
            Kirak._warn_if_exported_schemas_stale(tmp_path)
        assert not [r for r in caplog.records if "kirak schema" in r.getMessage()]
