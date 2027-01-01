# SPDX-License-Identifier: Apache-2.0
"""Tests for kirak.validation and `kirak validate`."""
import io
import json
import os
import re
from pathlib import Path

import pytest

from kirak.cli import output
from kirak.core.problem_codes import PROBLEM_CODES
from kirak.validation import validate_project
from tests.test_cli.leak_harness import CANARY_PROCESS_TOKEN, assert_no_leak, run_cli, secret_project

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "kirak"
ALL_EXTRAS = ["all", "all-databases", "all-payments", "all-notifications", "all-ai", "storage", "monitoring",
              "vector-s3vectors", "scheduler-redis", "scheduler-rabbitmq", "all-vector", "all-scheduler"]

VALID_MODEL = {"table": "posts", "schema": {"title": {"type": "string"}}, "access": {"fetch": [{"role": "*"}]},
               # created_at is implicit, so an override that replaces "schema" still has it.
               "indexes": [{"columns": ["created_at"]}]}


def _project(tmp_path, manifest=None, models=None, agents=None, layout="dir"):
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    base = {"database": {"name": "app"}}
    base.update(manifest or {})
    (root / "kirak.json").write_text(json.dumps(base), encoding="utf-8")
    models = {"posts": VALID_MODEL} if models is None else models
    if layout == "dir":
        (root / "models").mkdir(exist_ok=True)
        for name, config in models.items():
            (root / "models" / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")
    else:
        (root / "models.json").write_text(json.dumps(models), encoding="utf-8")
    if agents:
        (root / "agents").mkdir(exist_ok=True)
        for name, data in agents.items():
            (root / "agents" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def _codes(problems, severity=None):
    return [p.code for p in problems if severity is None or p.severity == severity]


def _validate(root, **kwargs):
    kwargs.setdefault("available_extras", ALL_EXTRAS)
    return validate_project(root, **kwargs)


class TestValidProject:
    def test_no_problems(self, tmp_path):
        assert _validate(_project(tmp_path)) == []



class TestModels:
    def test_every_error_is_reported(self, tmp_path):
        root = _project(tmp_path, models={
            "posts": {"table": "posts", "schema": {"a": {"type": "strng"}, "b": {"type": "nope"}}},
            "tags": {"table": "tags"},
        })
        problems = _validate(root)
        assert _codes(problems) == ["schema_enum", "schema_enum", "schema_required"]
        assert {p.file for p in problems} == {"models/posts.json", "models/tags.json"}

    @pytest.mark.parametrize("config,code", [
        ({**VALID_MODEL, "auth": {}}, "schema_additional_properties"),
        ({**VALID_MODEL, "schema": {"id": {"type": "integer"}}}, "reserved_field"),
        ({**VALID_MODEL, "schema": {"or": {"type": "string"}}}, "reserved_field"),
        ({**VALID_MODEL, "schema": {"or_groups": {"type": "string"}}}, "reserved_field"),
        ({**VALID_MODEL, "rate_limit": {"max_requests": 5, "create": {"max_requests": 1}}}, "rate_limit_shape"),
        ({**VALID_MODEL, "access": {"fetch": [{"role": "user", "condition": "1=1; DROP"}]}}, "access_condition"),
        ({**VALID_MODEL, "schema": {"price": {"type": "decimal", "precision": 4, "scale": 6}}}, "scale_exceeds_precision"),
        ({**VALID_MODEL, "schema": {"owner": {"type": "integer", "foreign_key": True,
                                              "relationship": {"model": "ghosts", "foreign_key": "id"}}}},
         "relationship_target_missing"),
    ])
    def test_meaning_checks(self, tmp_path, config, code):
        assert code in _codes(_validate(_project(tmp_path, models={"posts": config})))

    @pytest.mark.parametrize("key", ["read_roles", "write_roles", "create_roles", "update_roles", "requried", "acess"])
    def test_an_unknown_field_property_is_an_error(self, tmp_path, key):
        """The legacy field roles (never enforced) and misspelled properties used to be
        accepted and silently ignored."""
        model = {**VALID_MODEL, "schema": {"title": {"type": "string", key: ["admin"]}}}
        problems = _validate(_project(tmp_path, models={"posts": model}))
        assert _codes(problems) == ["schema_additional_properties"]
        assert f"'{key}' was unexpected" in problems[0].message

    def test_every_documented_field_property_is_accepted(self, tmp_path):
        model = {**VALID_MODEL, "schema": {
            "code": {"type": "string", "required": True, "unique": True, "searchable": True, "sortable": False,
                     "label": "Code", "description": "Two letters, a dash, four digits", "max_length": 7,
                     "min_length": 7, "pattern": "^[A-Z]{2}-[0-9]{4}$", "default": "AA-0000"},
            "qty": {"type": "integer", "min_value": 0, "max_value": 99, "enum": [1, 2], "values": [1, 2]},
            "price": {"type": "decimal", "precision": 10, "scale": 2},
            "seen_at": {"type": "datetime", "on_update": "CURRENT_TIMESTAMP"},
        }}
        assert _validate(_project(tmp_path, models={"posts": model})) == []

    def test_model_level_indexes_are_accepted(self, tmp_path):
        model = {
            **VALID_MODEL,
            "indexes": [
                {"columns": ["title"]},
                {"columns": ["title", "id"], "unique": True},
            ],
        }
        assert _validate(_project(tmp_path, models={"posts": model})) == []

    def test_index_with_unknown_column_is_an_error(self, tmp_path):
        model = {**VALID_MODEL, "indexes": [{"columns": ["ghost_column"]}]}
        problems = _validate(_project(tmp_path, models={"posts": model}))
        assert "index_unknown_column" in _codes(problems)

    def test_a_model_with_no_indexes_is_an_error(self, tmp_path):
        model = {k: v for k, v in VALID_MODEL.items() if k != "indexes"}
        problems = _validate(_project(tmp_path, models={"posts": model}))
        assert "index_missing" in _codes(problems)

    def test_a_model_with_an_empty_indexes_list_is_an_error(self, tmp_path):
        model = {**VALID_MODEL, "indexes": []}
        problems = _validate(_project(tmp_path, models={"posts": model}))
        assert "index_missing" in _codes(problems)

    def test_the_primary_key_and_unique_fields_do_not_count_as_an_index(self, tmp_path):
        """'defined' means at least one `indexes` entry; a unique field's automatic
        index is not enough."""
        model = {"table": "posts", "schema": {"sku": {"type": "string", "unique": True}},
                 "access": {"fetch": [{"role": "*"}]}}
        problems = _validate(_project(tmp_path, models={"posts": model}))
        assert "index_missing" in _codes(problems)

    def test_password_type_is_refused_with_the_replacement(self, tmp_path):
        config = {**VALID_MODEL, "schema": {"pin": {"type": "password"}}}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["password_type_unsupported"]  # not also schema_enum
        assert "\"read\": []" in problems[0].message and problems[0].path == "posts.schema.pin.type"

    def test_relationship_to_a_builtin_model_is_fine(self, tmp_path):
        config = {**VALID_MODEL, "schema": {"owner": {"type": "uuid", "foreign_key": True,
                                                       "relationship": {"model": "users", "foreign_key": "id"}}}}
        assert _validate(_project(tmp_path, models={"posts": config})) == []

    @pytest.mark.parametrize("id_type,field,fits", [
        ("integer", {"type": "integer"}, True),
        ("integer", {"type": "uuid"}, False),
        ("integer", {"type": "string"}, False),
        (None, {"type": "uuid"}, True),
        (None, {"type": "integer"}, False),
        ("uuid", {"type": "uuid"}, True),
        # A relationship is a SQL JOIN, and PostgreSQL compares a UUID only with a UUID.
        ("uuid", {"type": "string"}, False),
        ("uuid", {"type": "string", "max_length": 36}, False),
        ("uuid", {"type": "integer"}, False),
        ("uuid7", {"type": "uuid"}, True),
        ("uuid7", {"type": "string", "max_length": 36}, False),
        ("uuid7", {"type": "integer"}, False),
    ])
    def test_a_relationship_field_must_hold_the_related_id(self, tmp_path, id_type, field, fits):
        """An integer field pointing at a UUID-keyed model passed validate and startup; its column
        could not hold the related id, so the link was refused or matched the wrong rows."""
        companies = {**VALID_MODEL, "table": "companies", **({"id_type": id_type} if id_type else {})}
        employees = {**VALID_MODEL, "table": "employees", "schema": {"company_id": {
            **field, "foreign_key": True, "relationship": {"model": "companies", "foreign_key": "id"}}}}
        problems = _validate(_project(tmp_path, models={"companies": companies, "employees": employees}))
        if fits:
            assert problems == []
        else:
            assert _codes(problems) == ["relationship_type_mismatch"]
            assert problems[0].path == "employees.schema.company_id.type"
            assert problems[0].file == "models/employees.json"

    def test_a_relationship_to_another_field_needs_that_fields_type(self, tmp_path):
        companies = {**VALID_MODEL, "table": "companies", "schema": {"code": {"type": "string", "unique": True}}}
        employees = {**VALID_MODEL, "table": "employees", "schema": {"company_code": {
            "type": "integer", "foreign_key": True, "relationship": {"model": "companies", "foreign_key": "code"}}}}
        problems = _validate(_project(tmp_path, models={"companies": companies, "employees": employees}))
        assert _codes(problems) == ["relationship_type_mismatch"]
        employees["schema"]["company_code"]["type"] = "string"
        assert _validate(_project(tmp_path, models={"companies": companies, "employees": employees})) == []

    def test_a_relationship_to_a_builtin_model_is_checked_too(self, tmp_path):
        config = {**VALID_MODEL, "schema": {"owner": {"type": "integer", "foreign_key": True,
                                                       "relationship": {"model": "users", "foreign_key": "id"}}}}
        assert _codes(_validate(_project(tmp_path, models={"posts": config}))) == ["relationship_type_mismatch"]

    def test_every_builtin_relationship_holds_its_related_id(self):
        """Kirak's own models (integration_connections.user_id -> users.id, ...) pass the related-id check."""
        from kirak.catalog import specs
        from kirak.validation import _builtin_model_configs
        from kirak.validation.models import _relationship_type_problem

        configs = _builtin_model_configs([module.name for module in specs.MODULES], {})
        relationships = [(name, field_name, field) for name, config in configs.items()
                         for field_name, field in (config.get("schema") or {}).items() if field.get("relationship")]
        assert relationships
        assert [_relationship_type_problem(name, field_name, field, configs, "builtin")
                for name, field_name, field in relationships] == [None] * len(relationships)

    def test_builtin_model_name_is_a_warning(self, tmp_path):
        users = {"table": "users", "schema": {"email": {"type": "string"}}, "access": {"fetch": [{"role": "*"}]},
                 "indexes": [{"columns": ["email"]}]}
        problems = _validate(_project(tmp_path, models={"users": users}))
        assert _codes(problems) == ["model_name_reserved"] and problems[0].severity == "warning"

    def test_strict(self, tmp_path):
        root = _project(tmp_path, models={"posts": {"table": "posts", "schema": {"t": {"type": "string"}},
                                                     "indexes": [{"columns": ["t"]}]}})
        assert _validate(root) == []
        assert _codes(_validate(root, strict=True)) == ["access_condition"]

    def test_single_file_layout(self, tmp_path):
        problems = _validate(_project(tmp_path, models={"posts": {"table": "posts"}}, layout="file"))
        assert [(p.code, p.file) for p in problems] == [("schema_required", "models.json")]

    def test_a_whole_models_file_in_the_models_directory(self, tmp_path):
        # kirak db read models/models.json, validate skipped it and reported nothing.
        root = _project(tmp_path, models={})
        (root / "models" / "models.json").write_text(json.dumps({"posts": {"table": "posts"}}), encoding="utf-8")
        problems = _validate(root)
        assert [(p.code, p.file) for p in problems] == [("schema_required", "models/models.json")]

    def test_an_empty_models_directory_does_not_hide_models_json(self, tmp_path):
        root = _project(tmp_path, models={"posts": {"table": "posts"}}, layout="file")
        (root / "models").mkdir()
        assert [(p.code, p.file) for p in _validate(root)] == [("schema_required", "models.json")]

    def test_unsafe_condition_message_shows_the_grammar(self, tmp_path):
        config = {**VALID_MODEL, "access": {"fetch": [{"role": "*", "condition": "status = 'published'"}]}}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["access_condition"]
        assert "<field> <operator> {variable} [AND|OR ...]" in problems[0].message

    def test_unknown_access_operation_is_an_error(self, tmp_path):
        config = {**VALID_MODEL, "access": {"fetch": [{"role": "*"}], "serch": [{"role": "*"}]}}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["schema_enum"]
        assert "'serch'" in problems[0].message

    @pytest.mark.parametrize("condition", [
        "owner_id = {user_id}", "id > 0", "created_at IS NOT NULL", "owner_id = {user_id} OR title LIKE {q}",
    ])
    def test_condition_on_a_field_of_the_model_is_fine(self, tmp_path, condition):
        config = {"table": "posts", "schema": {"title": {"type": "string"}, "owner_id": {"type": "integer"}},
                  "access": {"fetch": [{"role": "user", "condition": condition}]},
                  "indexes": [{"columns": ["owner_id"]}]}
        assert _validate(_project(tmp_path, models={"posts": config})) == []

    @pytest.mark.parametrize("condition, field", [
        ("ownerid = {user_id}", "ownerid"),
        ("owner_id = {user_id} AND statuss = {s}", "statuss"),
        ("deleted_at IS NULL", "deleted_at"),
    ])
    def test_condition_on_an_unknown_field_is_an_error(self, tmp_path, condition, field):
        config = {"table": "posts", "schema": {"owner_id": {"type": "integer"}},
                  "access": {"fetch": [{"role": "user", "condition": condition}]},
                  "indexes": [{"columns": ["owner_id"]}]}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["access_condition_field"]
        assert f"'{field}'" in problems[0].message and problems[0].path == "posts.access.fetch"

    def test_deleted_at_is_a_field_with_soft_delete(self, tmp_path):
        config = {"table": "posts", "soft_delete": True, "schema": {"t": {"type": "string"}},
                  "access": {"restore": [{"role": "user", "condition": "deleted_at IS NOT NULL"}]},
                  "indexes": [{"columns": ["t"]}]}
        assert _validate(_project(tmp_path, models={"posts": config})) == []

    def test_table_of_a_builtin_model_is_an_error(self, tmp_path):
        config = {**VALID_MODEL, "table": "users"}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["table_reserved"] and problems[0].severity == "error"
        assert problems[0].path == "posts.table"

    @pytest.mark.parametrize("field_type", ["integer", "json", "date"])
    def test_searchable_on_a_type_search_skips_is_a_warning(self, tmp_path, field_type):
        config = {**VALID_MODEL, "schema": {"title": {"type": "string", "searchable": True},
                                            "body": {"type": field_type, "searchable": True}}}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["searchable_ignored"] and problems[0].severity == "warning"
        assert problems[0].path == "posts.schema.body.searchable"

    @pytest.mark.parametrize("field_type", ["string", "text", "email"])
    def test_searchable_text_types_are_fine(self, tmp_path, field_type):
        config = {**VALID_MODEL, "schema": {"title": {"type": field_type, "searchable": True}}}
        assert _validate(_project(tmp_path, models={"posts": config})) == []

    @pytest.mark.parametrize("field", [
        {"type": "string", "default": {}},
        {"type": "text", "default": []},
        {"type": "integer", "default": "5"},
        {"type": "integer", "default": True},
        {"type": "float", "default": "1.5"},
        {"type": "boolean", "default": 0},
        {"type": "multiselect", "default": "a"},
        {"type": "multiselect", "default": [1]},
    ])
    def test_a_default_that_does_not_fit_the_field_type_is_an_error(self, tmp_path, field):
        # It was written into the migration as invalid SQL.
        config = {**VALID_MODEL, "schema": {"title": {"type": "string"}, "value": field}}
        problems = _validate(_project(tmp_path, models={"posts": config}))
        assert _codes(problems) == ["default_type_mismatch"] and problems[0].path == "posts.schema.value.default"

    @pytest.mark.parametrize("field", [
        {"type": "json", "default": {}},
        {"type": "json", "default": ["read"]},
        {"type": "json", "default": 3},
        {"type": "multiselect", "default": []},
        {"type": "multiselect", "default": ["a"]},
        {"type": "string", "default": ""},
        {"type": "integer", "default": 0},
        {"type": "float", "default": 1},
        {"type": "decimal", "default": "0.00"},
        {"type": "boolean", "default": False},
        {"type": "timestamp", "default": "CURRENT_TIMESTAMP"},
        {"type": "date", "default": "2026-01-01"},
    ])
    def test_a_default_that_fits_the_field_type_is_fine(self, tmp_path, field):
        config = {**VALID_MODEL, "schema": {"title": {"type": "string"}, "value": field}}
        assert _validate(_project(tmp_path, models={"posts": config})) == []


class TestNoModels:
    """An app with no model file starts (the loader returns zero models), so validate accepts it."""

    def test_a_models_folder_with_no_model_files_is_valid(self, tmp_path):
        assert _validate(_project(tmp_path, models={})) == []

    def test_a_missing_models_folder_is_valid(self, tmp_path):
        root = _project(tmp_path, models={})
        (root / "models").rmdir()
        assert _validate(root) == []

    def test_startup_accepts_what_validate_accepts(self, tmp_path):
        from kirak.kirak_instance import Kirak
        root = _project(tmp_path, models={})
        assert Kirak._load_models(None, str(root / "models")) == {}
        (root / "models").rmdir()
        assert Kirak._load_models(None, str(root / "models")) == {}

    def test_a_whole_models_file_may_be_empty(self, tmp_path):
        from kirak.kirak_instance import Kirak
        root = _project(tmp_path, models={}, layout="file")
        assert Kirak._load_models(None, str(root / "models.json")) == {}
        assert _validate(root) == []

    def test_a_draft_model_counts(self, tmp_path):
        assert _validate(_project(tmp_path, models={}), overrides={"model:posts": VALID_MODEL}) == []


class TestManifest:
    def test_an_unknown_module_is_reported_with_schema_errors(self, tmp_path):
        problems = _validate(_project(tmp_path, manifest={"log_level": "LOUD", "modules": ["paymentz"]}))
        assert sorted(_codes(problems)) == ["schema_enum", "unknown_module"]

    def test_modules_that_are_not_a_list_are_only_a_schema_error(self, tmp_path):
        problems = _validate(_project(tmp_path, manifest={"modules": "payments"}))
        assert _codes(problems) == ["schema_type"]

    @pytest.mark.parametrize("manifest,code", [
        ({"databse": {}}, "schema_additional_properties"),
        ({"monitoring": {"enabled": True}}, "schema_additional_properties"),
        ({"monitoring": {"sinks": []}}, "schema_min_items"),
        ({"monitoring": {"sinks": ["stdout", "stdout"]}}, "schema_unique_items"),
        ({"monitoring": {"sinks": ["kafka"]}}, "schema_enum"),
        ({"log_output": "syslog"}, "schema_enum"),
        ({"monitoring": {"log_ship_url": "https://collector.example/logs"}}, "schema_additional_properties"),
        ({"modules": ["fax"]}, "unknown_module"),
        ({"database": {"name": ""}}, "database_name_missing"),
        ({"database": {"name": "a", "pool_min": 5, "pool_max": 2}}, "database_pool"),
        ({"modules": ["payments"]}, "no_providers"),
        ({"modules": ["vector"]}, "no_providers"),
        ({"modules": ["payments"], "payments": {"providers": {"a": {"type": "stripe"}}}}, "default_provider_missing"),
        ({"modules": ["payments"], "payments": {"default_provider": "b", "providers": {"a": {"type": "stripe"}}}},
         "default_provider_unknown"),
        ({"modules": ["payments"], "payments": {"default_provider": "a", "providers": {"a": {"type": "stripe", "name": "x"}}}},
         "reserved_provider_key"),
        ({"modules": ["payments"], "payments": {"default_provider": "a", "providers": {"a": {"type": "square"}}}},
         "provider_setting_missing"),
        # A required setting written as null or "" is not set either
        ({"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "aws", "aws_bucket": None}}}}, "provider_setting_missing"),
        ({"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "aws", "aws_bucket": " "}}}}, "provider_setting_missing"),
        # boto3 builds no SES or SNS client without a region, and the app did not start.
        ({"modules": ["notifications"], "notifications": {"email": {"default_provider": "a",
                                                                "providers": {"a": {"type": "aws_ses"}}}}},
         "provider_setting_missing"),
        ({"modules": ["notifications"], "notifications": {"sms": {"default_provider": "a",
                                                              "providers": {"a": {"type": "aws_sns"}}}}},
         "provider_setting_missing"),
        ({"modules": ["payments"], "payments": {"default_provider": "a",
                                                "providers": {"a": {"type": "stripe", "secret_key": "sk"}}}},
         "secret_in_manifest"),
        ({"modules": ["scheduler"], "scheduler": {"default_provider": "a", "providers": {
            "a": {"type": "database"}, "b": {"type": "database"}}}}, "single_database_scheduler"),
        ({"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "local", "upload_dir": "m", "visibility": "secret"}}}}, "storage_visibility_invalid"),
        ({"auth": {"social_providers": ["not-a-provider"]}}, "unknown_social_provider"),
        ({"auth": {"social_providers": ["github"]}}, "social_credentials_missing"),
        ({"auth": {"social_providers": ["telegram"]}}, "social_provider_no_redirect"),
        ({"auth": {"social": {"google": {"team_id": "x"}}}}, "social_setting_not_allowed"),
    ])
    def test_errors(self, tmp_path, manifest, code):
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert code in _codes(problems, "error"), problems

    def test_private_local_storage_without_a_signing_key_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KIRAK_STORAGE_URL_SIGNING_KEY", raising=False)
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        manifest = {"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "local", "upload_dir": "m"}}}}  # no visibility -> private
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert "storage_signing_key_missing" in _codes(problems, "error")

    def test_public_local_storage_needs_no_signing_key(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KIRAK_STORAGE_URL_SIGNING_KEY", raising=False)
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        manifest = {"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "local", "upload_dir": "m", "visibility": "public"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert "storage_signing_key_missing" not in _codes(problems, "error")

    def test_private_local_storage_with_a_signing_key_is_fine(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KIRAK_STORAGE_URL_SIGNING_KEY", "a-key")
        manifest = {"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "local", "upload_dir": "m"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert "storage_signing_key_missing" not in _codes(problems, "error")

    @pytest.mark.parametrize("process_key, env_names, missing", [
        (None, ["KIRAK_STORAGE_URL_SIGNING_KEY"], False),
        (None, ["KIRAK_AUTH_JWT_SECRET_KEY"], False),
        ("a-key", [], True),
    ])
    def test_signing_key_is_looked_up_in_env_names(self, tmp_path, monkeypatch, process_key, env_names, missing):
        """The names the runtime will have decide, not this process's environment."""
        monkeypatch.delenv("KIRAK_AUTH_JWT_SECRET_KEY", raising=False)
        monkeypatch.delenv("KIRAK_STORAGE_URL_SIGNING_KEY", raising=False)
        if process_key:
            monkeypatch.setenv("KIRAK_STORAGE_URL_SIGNING_KEY", process_key)
        manifest = {"modules": ["storage"], "storage": {"default_provider": "a", "providers": {
            "a": {"type": "local", "upload_dir": "m"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), env_names=env_names)
        assert ("storage_signing_key_missing" in _codes(problems, "error")) is missing

    def test_a_provider_name_with_a_capital_letter_is_accepted(self, tmp_path):
        """matWerk is a social-core backend name; the auth.social block key may use it as it is."""
        manifest = {"auth": {"social_providers": ["matWerk"], "social": {"matWerk": {"client_id": "x"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert not [p for p in _codes(problems, "error") if p.startswith("schema_")], problems

    def test_unknown_provider_setting_is_a_warning(self, tmp_path):
        manifest = {"modules": ["payments"], "payments": {"default_provider": "a",
                                                          "providers": {"a": {"type": "stripe", "sucess_url": "/ok"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("unknown_provider_setting", "warning", "payments.providers.a.sucess_url"),
        ]

    def test_social_block_takes_the_settings_its_backend_reads(self, tmp_path):
        manifest = {"auth": {"social_providers": ["auth0"],
                             "social": {"auth0": {"client_id": "a", "domain": "acme.eu.auth0.com"},
                                        "saml": {"org_info": {"en-US": {"name": "acme"}}, "sp_entity_id": "x"}}}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_mobile_sign_in_audiences_are_accepted(self, tmp_path):
        manifest = {"auth": {"social_providers": ["google-oauth2", "apple-id"], "social": {
            "google-oauth2": {"client_id": "web", "audience": ["web", "ios"]},
            "apple-id": {"client_id": "com.example.app.service", "key_id": "K1", "team_id": "T1",
                         "audience": ["com.example.app"]}}}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_social_provider_without_client_id_is_an_error(self, tmp_path):
        manifest = {"auth": {"social_providers": ["github"]}}
        problems = _validate(_project(tmp_path, manifest=manifest), only="manifest")
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("social_credentials_missing", "error", "auth.social.github.client_id"),
        ]
        assert "SOCIAL_AUTH_GITHUB_SECRET" in problems[0].message  # says where the secret goes

    def test_a_backend_setting_it_cannot_start_without_is_an_error(self, tmp_path):
        manifest = {"auth": {"social_providers": ["github-enterprise"],
                             "social": {"github-enterprise": {"client_id": "abc"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), only="manifest")
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("social_credentials_missing", "error", "auth.social.github-enterprise.url"),
        ]
        assert "SOCIAL_AUTH" not in problems[0].message  # the secret hint is only for client_id

    def test_that_setting_is_accepted_in_kirak_json(self, tmp_path):
        manifest = {"auth": {"social_providers": ["github-enterprise"], "social": {
            "github-enterprise": {"client_id": "abc", "url": "https://ghe.example.com"}}}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_social_provider_with_client_id_is_accepted(self, tmp_path):
        manifest = {"auth": {"social_providers": ["github"], "social": {"github": {"client_id": "abc"}}}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_apple_needs_key_id_and_team_id_in_kirak_json(self, tmp_path):
        manifest = {"auth": {"social_providers": ["apple-id"],
                             "social": {"apple-id": {"client_id": "com.example.service"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), only="manifest")
        assert sorted((p.code, p.path) for p in problems) == [
            ("social_credentials_missing", "auth.social.apple-id.key_id"),
            ("social_credentials_missing", "auth.social.apple-id.team_id"),
        ]

    def test_social_provider_that_takes_no_client_credentials_is_accepted(self, tmp_path):
        manifest = {"auth": {"social_providers": ["steam"]}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_a_block_without_the_provider_enabled_is_not_checked(self, tmp_path):
        manifest = {"auth": {"social": {"github": {}}}}
        assert _codes(_validate(_project(tmp_path, manifest=manifest), only="manifest")) == []

    def test_the_missing_secret_stays_a_warning(self, tmp_path, monkeypatch):
        # The secret is read from the environment, which is often empty where validate runs (CI).
        monkeypatch.delenv("SOCIAL_AUTH_GITHUB_SECRET", raising=False)
        manifest = {"auth": {"social_providers": ["github"], "social": {"github": {"client_id": "abc"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), env_names=[])
        assert _codes(problems, "error") == []
        assert any(p.code == "env_missing" and p.severity == "warning" and "SOCIAL_AUTH_GITHUB_SECRET" in p.message
                   for p in problems)

    def test_social_block_rejects_other_keys(self, tmp_path):
        manifest = {"auth": {"social": {"auth0": {"client_id": "a", "domian": "typo"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), only="manifest")
        assert [(p.code, p.path) for p in problems] == [("social_setting_not_allowed", "auth.social.auth0")]
        assert "domain" in problems[0].message  # the allowed list names the backend's settings

    def test_social_secret_setting_points_to_the_environment(self, tmp_path):
        manifest = {"auth": {"social": {"azuread-b2c-oauth2": {"client_assertion": "x"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest), only="manifest")
        assert [(p.code, p.path) for p in problems] == [
            ("social_setting_not_allowed", "auth.social.azuread-b2c-oauth2.client_assertion"),
        ]
        assert "SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION" in problems[0].message

    def test_unknown_provider_type_is_a_warning(self, tmp_path):
        """The app may register the type in its own code (register_provider in on_kirak_ready),
        which validate cannot see; startup checks provider types only after that callback."""
        manifest = {"modules": ["payments"], "payments": {"default_provider": "a",
                                                          "providers": {"a": {"type": "acme_pay", "merchant": "m"}}}}
        problems = _validate(_project(tmp_path, manifest=manifest))
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("unknown_provider_type", "warning", "payments.providers.a.type"),
        ]
        assert "register_provider" in problems[0].message

    def test_extras_decide_installed(self, tmp_path):
        manifest = {"modules": ["payments", "ai"],
                    "payments": {"default_provider": "a", "providers": {"a": {"type": "razorpay"}}}}
        problems = validate_project(_project(tmp_path, manifest=manifest), available_extras=["payments-square"])
        assert sorted(_codes(problems)) == ["database_driver_not_installed", "module_not_installed", "provider_not_installed"]

    @pytest.mark.parametrize("db_type, installed, missing", [
        (None, ["postgres"], "mysql"),  # mysql is the default type
        ("mysql", ["postgres"], "mysql"),
        ("postgres", ["mysql"], "postgres"),
        ("postgresql", ["mysql"], "postgres"),
    ])
    def test_database_driver_not_installed(self, tmp_path, db_type, installed, missing):
        manifest = {"database": {"name": "app", **({"type": db_type} if db_type else {})}}
        problems = validate_project(_project(tmp_path, manifest=manifest), available_extras=installed)
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("database_driver_not_installed", "error", "database.type"),
        ]
        assert f'pip install "kirak[{missing}]"' in problems[0].message

    @pytest.mark.parametrize("installed", [["mysql"], ["all-databases"]])
    def test_database_driver_installed(self, tmp_path, installed):
        assert validate_project(_project(tmp_path), available_extras=installed) == []

    def test_database_driver_is_checked_by_import_without_extras(self, tmp_path, monkeypatch):
        from kirak.catalog import assemble

        monkeypatch.setattr(assemble, "_importable", lambda name: name != "asyncmy")
        assert _codes(validate_project(_project(tmp_path))) == ["database_driver_not_installed"]

    def test_local_override_is_merged(self, tmp_path):
        root = _project(tmp_path)
        (root / "kirak.local.json").write_text(json.dumps({"database": {"name": ""}}), encoding="utf-8")
        assert _codes(_validate(root)) == ["database_name_missing"]

    def test_invalid_json(self, tmp_path):
        root = _project(tmp_path)
        (root / "kirak.json").write_text("{ nope", encoding="utf-8")
        assert _codes(_validate(root)) == ["invalid_json"]


class TestAgents:
    AGENT = {"name": "helper", "model": "openai:gpt-4o", "instructions": "x"}

    def test_valid(self, tmp_path):
        assert _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": self.AGENT})) == []

    def test_schema_problems_all_at_once(self, tmp_path):
        agent = {"name": "Bad Name", "model": "gpt-4o", "max_turn": 3}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"bad": agent}))
        assert set(_codes(problems)) == {"schema_pattern", "schema_additional_properties", "schema_required"}

    def test_duplicate_names_and_missing_instructions_file(self, tmp_path):
        other = {**self.AGENT, "instructions_file": "missing.md"}
        other.pop("instructions")
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"a": self.AGENT, "b": other}))
        assert _codes(problems) == ["duplicate_agent", "instructions_file_missing"]

    def test_model_providers(self, tmp_path):
        agent = {**self.AGENT, "model": "groq:llama", "reviewer_model": "anthropic:claude"}
        root = _project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent})
        problems = validate_project(root, available_extras=["ai-openai", "mysql"])
        assert [(p.code, p.severity) for p in problems] == [
            ("unknown_model_provider", "warning"), ("model_provider_not_installed", "error"),
        ]

    @pytest.mark.parametrize("model, ai, warned", [
        ("openai-chat:google.gemma-4-31b", {}, True),
        ("openai-chat:google.gemma-4-31b",
         {"model_prices": {"openai-chat:google.gemma-4-31b": {"input": 0.14, "output": 0.4}}}, False),
        ("openai:gpt-4o", {}, False),
    ])
    def test_a_budget_on_a_model_with_no_price_is_reported(self, tmp_path, model, ai, warned):
        # The runs of an unpriced model have no cost, so max_budget_usd never stops one.
        agent = {**self.AGENT, "model": model, "max_budget_usd": 1.0}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"], "ai": ai}, agents={"helper": agent}))
        assert ("budget_not_enforced" in _codes(problems, "warning")) is warned, problems

    def test_agents_without_ai_module(self, tmp_path):
        assert _codes(_validate(_project(tmp_path, agents={"helper": self.AGENT}))) == ["agents_without_ai_module"]

    def test_valid_tools_map(self, tmp_path):
        agent = {**self.AGENT, "tools": {"posts_fetch": {"operation": "posts.fetch"}}}
        assert _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent})) == []

    def test_guest_agent_with_write_tool_refused(self, tmp_path):
        """A write tool needs approval unless it says otherwise, and a Guest cannot approve."""
        agent = {**self.AGENT, "access": "Guest", "tools": {"posts_create": {"operation": "posts.create"}}}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert _codes(problems) == ["guest_agent_with_confirmation_tools"]

    def test_guest_agent_with_write_tool_and_explicit_false_is_valid(self, tmp_path):
        tools = {"posts_create": {"operation": "posts.create", "requires_confirmation": False}}
        agent = {**self.AGENT, "access": "Guest", "tools": tools}
        assert _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent})) == []

    def test_bad_tool_ref(self, tmp_path):
        agent = {**self.AGENT, "tools": {"nope_fetch": {"operation": "nope.fetch"}}}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert "unknown_tool_ref" in _codes(problems)

    def test_old_array_format_rejected(self, tmp_path):
        agent = {**self.AGENT, "tools": ["posts.fetch"]}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert any("schema_" in c for c in _codes(problems))

    def test_external_toolset_is_valid(self, tmp_path):
        agent = {**self.AGENT, "toolsets": {"github": {"url": "https://mcp.example.com/github/"}}}
        assert _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent})) == []

    def test_kirak_own_toolset_ok_when_mcp_file_exists(self, tmp_path):
        root = _project(tmp_path, manifest={"modules": ["ai", "mcp"]},
                        agents={"helper": {**self.AGENT, "toolsets": {"catalog": {}}}})
        (root / "mcp").mkdir()
        mcp_server = {"name": "catalog", "description": "catalog server", "tools": {}}
        (root / "mcp" / "catalog.json").write_text(json.dumps(mcp_server), encoding="utf-8")
        assert _validate(root) == []

    def test_kirak_own_toolset_error_when_no_mcp_file(self, tmp_path):
        agent = {**self.AGENT, "toolsets": {"catalog": {}}}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert "unknown_mcp_toolset" in _codes(problems)

    def test_toolset_schema_rejects_unknown_keys(self, tmp_path):
        agent = {**self.AGENT, "toolsets": {"svc": {"token": "secret"}}}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert any("schema_" in c for c in _codes(problems))

    def test_valid_output_schema_is_accepted(self, tmp_path):
        agent = {**self.AGENT, "output_schema": "pathlib.Path"}
        assert _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent})) == []

    def test_output_schema_module_not_importable(self, tmp_path):
        agent = {**self.AGENT, "output_schema": "kirak_no_such_module_xyz.Answer"}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("output_schema_unresolvable", "error", "output_schema"),
        ]
        assert "kirak_no_such_module_xyz" in problems[0].message

    def test_output_schema_class_not_in_module(self, tmp_path):
        agent = {**self.AGENT, "output_schema": "pathlib.NoSuchClass"}
        problems = _validate(_project(tmp_path, manifest={"modules": ["ai"]}, agents={"helper": agent}))
        assert [(p.code, p.severity, p.path) for p in problems] == [
            ("output_schema_unresolvable", "error", "output_schema"),
        ]
        assert "NoSuchClass" in problems[0].message


class TestOverrides:
    def test_draft_is_checked_with_the_project_and_nothing_is_written(self, tmp_path):
        root = _project(tmp_path)
        before = sorted(p.name for p in root.rglob("*"))
        draft = {**VALID_MODEL, "schema": {"author": {"type": "uuid", "foreign_key": True,
                                                     "relationship": {"model": "posts", "foreign_key": "id"}}}}
        assert _validate(root, overrides={"model:comments": draft}) == []
        assert sorted(p.name for p in root.rglob("*")) == before

    def test_manifest_draft_meets_the_real_models(self, tmp_path):
        root = _project(tmp_path)
        problems = _validate(root, overrides={"manifest": {"strict_access": True, "database": {"name": "a"}}})
        assert problems == []
        root2 = _project(tmp_path / "b", models={"posts": {"table": "posts", "schema": {"t": {"type": "string"}},
                                                           "indexes": [{"columns": ["t"]}]}})
        problems = _validate(root2, overrides={"manifest": {"strict_access": True, "database": {"name": "a"}}})
        assert _codes(problems) == ["access_condition"]

    def test_unknown_override(self, tmp_path):
        assert _codes(_validate(_project(tmp_path), overrides={"modles": {}})) == ["unknown_override"]


class TestStartupAgrees:
    """Startup reports the same problems (all of them) for the checks it makes."""

    def test_models(self, tmp_path):
        from kirak.core.models_schema import validate_models_config
        models = {"posts": {"table": "posts", "schema": {"a": {"type": "strng"}, "id": {"type": "integer"}}}}
        ok, message = validate_models_config(models)
        problems = _validate(_project(tmp_path, models=models, layout="file"))
        assert not ok and message.splitlines() == [p.message for p in problems]

    def test_manifest(self, tmp_path):
        from kirak.core.manifest import load_manifest
        root = _project(tmp_path, manifest={"debug": True, "databse": {}, "log_level": "LOUD"})
        with pytest.raises(ValueError) as exc:
            load_manifest(root)
        lines = str(exc.value).splitlines()
        assert len(lines) == 2 and "'databse', 'debug'" in lines[0] and "'LOUD'" in lines[1]

    def test_agents(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        root = _project(tmp_path, agents={"bad": {"name": "Bad", "model": "x", "max_turn": 1, "instructions": "i"}})
        with pytest.raises(AIConfigurationError) as exc:
            load_agents(str(root / "agents"))
        errors = [p for p in _validate(root, only="agents") if p.severity == "error"]
        assert len(str(exc.value).splitlines()) == len(errors)

    def test_agents_bad_output_schema(self, tmp_path):
        from kirak.ai.agent_loader import load_agents
        from kirak.ai.exceptions import AIConfigurationError
        agent = {"name": "helper", "model": "openai:gpt-4o", "instructions": "x",
                 "output_schema": "kirak_no_such_module_xyz.Answer"}
        root = _project(tmp_path, agents={"helper": agent})
        with pytest.raises(AIConfigurationError):
            load_agents(str(root / "agents"))
        errors = [p for p in _validate(root, only="agents") if p.severity == "error"]
        assert any(p.code == "output_schema_unresolvable" for p in errors)


class TestEveryCodeIsDocumented:
    _CODE = re.compile(r'^[A-Z_]+ = "([a-z]+(?:_[a-z]+)+)"$', re.M)
    # Deploy and Studio codes are uppercase and named after themselves (NOT_LOGGED_IN = "NOT_LOGGED_IN"),
    # which leaves out constants such as API_KEY_ENV = "KIRAK_API_KEY"
    _DEPLOY_CODE = re.compile(r'^([A-Z][A-Z0-9_]*) = "\1"(?:\s+#.*)?$', re.M)
    _SOURCES = ["validation/models.py", "validation/manifest.py", "validation/agents.py", "validation/__init__.py",
                "catalog/project.py", "catalog/env.py", "catalog/assemble.py", "cli/output.py", "cli/project.py", "cli/commands/new.py",
                "cli/commands/validate.py", "cli/commands/gen.py", "cli/commands/db.py", "cli/migration_diff.py", "cli/runner.py", "cli/pending.py", "cli/commands/mcp.py", "cli/commands/integrations.py", "cli/mcp_dev/live.py", "core/provider_check.py",
                "core/tool_declarations.py", "core/access.py", "mcp/definitions.py",
                "validation/mcp.py", "validation/integrations.py", "validation/code.py",
                "integrations/profile_files.py", "upgrade/__init__.py"]
    _DEPLOY_SOURCES = ["cli/deploy/constants.py", "cli/deploy/client.py", "cli/deploy/engine.py", "cli/deploy/placement.py",
                       "cli/deploy/version_check.py", "cli/deploy/state.py", "cli/deploy/instances.py",
                       "cli/commands/deploy.py", "cli/commands/logs.py", "cli/commands/instance_type.py",
                       "cli/commands/login.py", "cli/auth/device_flow.py",
                       "cli/deploy/errors.py"]

    def test_codes(self):
        defined = set()
        for source in self._SOURCES:
            defined |= set(self._CODE.findall((PACKAGE_DIR / source).read_text(encoding="utf-8")))
        for source in self._DEPLOY_SOURCES:
            defined |= set(self._DEPLOY_CODE.findall((PACKAGE_DIR / source).read_text(encoding="utf-8")))
        assert defined - set(PROBLEM_CODES) == set()
        assert set(PROBLEM_CODES) - defined == set(), "documented codes nothing defines"


@pytest.fixture
def project(tmp_path, monkeypatch):
    saved = dict(os.environ)
    root = secret_project(tmp_path / "leaky")
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY_PROCESS_TOKEN)
    yield root
    os.environ.clear()
    os.environ.update(saved)


class TestCommand:
    def test_json_and_exit_codes(self, project):
        result = run_cli(["validate", "--json", "--extras", ",".join(ALL_EXTRAS)])
        assert result.envelope["data"]["checked"] == ["models", "manifest", "agents", "mcp", "integrations"]
        assert result.exit_code == output.EXIT_OK, result.stdout

    def test_errors_exit_1(self, project):
        (project / "kirak.json").write_text(json.dumps({"debug": True}), encoding="utf-8")
        result = run_cli(["validate", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS and not result.envelope["data"]["valid"]

    def test_file_and_override(self, project, tmp_path):
        draft = tmp_path / "draft.json"
        draft.write_text(json.dumps({"posts": {"table": "posts"}}), encoding="utf-8")
        result = run_cli(["validate", "models", "--file", str(draft), "--json"])
        assert [p["code"] for p in result.envelope["problems"]] == ["schema_required"]
        result = run_cli(["validate", "--override", f"models={draft}", "--json", "--extras", "all"])
        assert "schema_required" in [p["code"] for p in result.envelope["problems"]]

    def test_file_with_one_model_is_checked_as_that_model(self, project, tmp_path):
        draft = tmp_path / "posts.json"
        draft.write_text(json.dumps({"table": "posts", "schema": {"title": {"type": "strin"}}}), encoding="utf-8")
        result = run_cli(["validate", "models", "--file", str(draft), "--json"])
        problems = result.envelope["problems"]
        assert [p["code"] for p in problems] == ["schema_enum"]
        assert problems[0]["path"] == "posts.schema.title.type"

    def test_valid_one_model_draft_passes(self, project, tmp_path):
        draft = tmp_path / "reviews.json"
        draft.write_text(json.dumps(VALID_MODEL | {"table": "reviews"}), encoding="utf-8")
        result = run_cli(["validate", "models", "--file", str(draft), "--json", "--extras", ",".join(ALL_EXTRAS)])
        assert result.exit_code == output.EXIT_OK, result.stdout

    def test_one_model_from_stdin_needs_a_name(self, monkeypatch):
        from kirak.cli.commands.validate import _overrides
        from kirak.core.problems import UsageError
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(VALID_MODEL)))
        with pytest.raises(UsageError, match=r"--override model:<name>=-"):
            _overrides("models", "-", [])

    def test_several_kinds_in_one_run(self, project):
        manifest = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
        manifest["debug"] = True
        (project / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
        both = run_cli(["validate", "manifest,integrations", "--json"]).envelope
        assert both["data"]["checked"] == ["manifest", "integrations"]
        separate = [p for kind in ("manifest", "integrations")
                    for p in run_cli(["validate", kind, "--json"]).envelope["problems"]]
        assert both["problems"] and both["problems"] == separate

    def test_bad_arguments_exit_2(self, project, tmp_path):
        assert run_cli(["validate", "widgets", "--json"]).exit_code == output.EXIT_USAGE
        assert run_cli(["validate", "manifest,widgets", "--json"]).exit_code == output.EXIT_USAGE
        assert run_cli(["validate", "models,manifest", "--file", "x.json", "--json"]).exit_code == output.EXIT_USAGE
        assert run_cli(["validate", "--file", "x.json", "--json"]).exit_code == output.EXIT_USAGE
        assert run_cli(["validate", "--override", "models", "--json"]).exit_code == output.EXIT_USAGE

    def test_messages_are_not_masked_as_secrets(self, project):
        """The CLI masks key-value pairs such as `secret: x` in messages; its own wording must not look like one."""
        manifest = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
        manifest["payments"]["providers"]["main"]["secret_key"] = "sk_test_in_manifest"
        (project / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
        problems = run_cli(["validate", "manifest", "--json"]).envelope["problems"]
        messages = [p["message"] for p in problems if p["code"] == "secret_in_manifest"]
        assert len(messages) == 1
        assert "***" not in messages[0] and "KIRAK_PAYMENT_MAIN_SECRET_KEY" in messages[0]

    def test_no_secret_leaks(self, project, tmp_path):
        broken = tmp_path / "broken.json"
        broken.write_text("{ not json", encoding="utf-8")
        for args in (["validate"], ["validate", "--json"], ["validate", "models", "--file", str(broken), "--json"]):
            assert_no_leak(run_cli(args))
