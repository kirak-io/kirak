# SPDX-License-Identifier: Apache-2.0
"""`kirak new`: the scaffolded project is valid and carries what agents and editors need."""

import json
import os
import subprocess
import sys

import pytest
from cryptography.fernet import Fernet

from kirak.__version__ import __version__
from kirak.cli import output
from kirak.schemas import VERSION_KEY
from kirak.validation import validate_project
from tests.test_cli.leak_harness import run_cli

ALL_FILES = [
    ".env", ".env.example", ".gitattributes", ".gitignore", ".kirak/agent.schema.json", ".kirak/integration_profile.schema.json", ".kirak/manifest.schema.json",
    ".kirak/mcp.schema.json",
    ".kirak/model.schema.json", ".kirak/models.schema.json", ".kirak/spec.json", ".kirak/tools.schema.json", ".vscode/settings.json",
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", "KIRAK.md", "kirak.json", "main.py",
    "models/posts.json", "pyproject.toml", "src/__init__.py", "src/hooks.py",
]


@pytest.fixture(autouse=True)
def restore_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _env_values(path):
    """NAME -> value of each assignment in a .env file (comments skipped)."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


@pytest.fixture
def scaffolded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = run_cli(["new", "demo"])
    assert result.exit_code == 0, result.stdout + result.stderr
    return tmp_path / "demo"


class TestScaffold:
    def test_files(self, scaffolded):
        assert _files(scaffolded) == ALL_FILES
        assert (scaffolded / "migrations").is_dir()

    def test_project_has_no_errors(self, scaffolded):
        problems = validate_project(scaffolded, env_names=[])
        assert [p for p in problems if p.severity == "error"] == []
        assert {p.code for p in problems} == {"env_missing"}

    def test_monitoring_is_opt_in_through_modules(self, scaffolded):
        """Like every module, monitoring runs only when listed in modules; the scaffold
        wrote enabled / log_capture_enabled, which do nothing."""
        manifest = _json(scaffolded / "kirak.json")
        assert "monitoring" not in manifest["modules"]
        assert not {"enabled", "log_capture_enabled", "log_user_id"} & set(manifest["monitoring"])

    def test_main_py_runs_src_register_when_kirak_is_ready(self, scaffolded):
        """The project's Python lives in src/, imported from the project root as a package."""
        assert "from src import register" in (scaffolded / "main.py").read_text(encoding="utf-8")
        assert "on_kirak_ready=register" in (scaffolded / "main.py").read_text(encoding="utf-8")
        script = "from src import register; register(None)"
        result = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, ''); {script}"],
                                cwd=scaffolded, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    def test_src_code_has_no_problems(self, scaffolded, monkeypatch):
        monkeypatch.chdir(scaffolded)
        envelope = run_cli(["validate", "--code", "--json"]).envelope
        assert [p for p in envelope["problems"] if p["file"].startswith(("src/", "main.py"))] == []

    def test_vscode_resolves_imports_like_the_runtime(self, scaffolded):
        # Pylance would otherwise treat src/ as an import root and accept `from hooks import ...`.
        assert _json(scaffolded / ".vscode" / "settings.json")["python.analysis.autoSearchPaths"] is False

    def test_model_is_one_file_that_the_models_directory_loads(self, scaffolded, monkeypatch):
        monkeypatch.chdir(scaffolded)
        info = run_cli(["info", "--json"]).envelope["data"]
        assert info["models"]["names"] == ["posts"]

    def test_schema_keys_point_to_exported_schemas(self, scaffolded):
        manifest = _json(scaffolded / "kirak.json")
        model = _json(scaffolded / "models" / "posts.json")
        assert (scaffolded / manifest["$schema"]).resolve() == (scaffolded / ".kirak" / "manifest.schema.json").resolve()
        assert (scaffolded / "models" / model["$schema"]).resolve() == (scaffolded / ".kirak" / "model.schema.json").resolve()
        assert list(manifest)[0] == "$schema" and list(model)[0] == "$schema"
        assert _json(scaffolded / ".kirak" / "model.schema.json")[VERSION_KEY] == __version__

    def test_sample_model_is_owner_only(self, scaffolded):
        """The sample model is what every project starts from: users reach only their own rows
        on every operation, create fills in the owner (so a client cannot post as someone
        else), and destructive operations are admin-only."""
        access = _json(scaffolded / "models" / "posts.json")["access"]
        owner = "user_id = {user_id}"
        for operation in ("fetch", "search", "count", "exists", "create", "update", "delete"):
            rules = {rule["role"]: rule.get("condition") for rule in access[operation]}
            assert rules["user"] == owner, operation
            assert "admin" in rules and rules["admin"] is None, operation
        for operation in ("restore", "upsert"):
            assert [rule["role"] for rule in access.get(operation, [{"role": "admin"}])] == ["admin"], operation
        assert not any(rule["role"] in ("guest", "*") for rules in access.values() for rule in rules)

    def test_sample_model_allows_no_destroy(self, scaffolded):
        """A soft-delete model refuses destroy to everyone but system, so a rule would mislead."""
        model = _json(scaffolded / "models" / "posts.json")
        assert model["soft_delete"] is True and "destroy" not in model["access"]

    def test_sample_model_can_be_searched(self, scaffolded):
        model = _json(scaffolded / "models" / "posts.json")
        assert model["schema"]["title"]["searchable"] is True

    def test_sample_model_has_index_on_user_id(self, scaffolded):
        model = _json(scaffolded / "models" / "posts.json")
        indexes = model.get("indexes", [])
        assert any("user_id" in entry.get("columns", []) for entry in indexes)

    def test_vscode_maps_each_file_kind_to_an_existing_schema(self, scaffolded):
        mappings = _json(scaffolded / ".vscode" / "settings.json")["json.schemas"]
        assert {m["fileMatch"][0] for m in mappings} == {"/kirak.json", "/models/*.json", "/agents/*.json", "/mcp/*.json"}
        for mapping in mappings:
            assert (scaffolded / mapping["url"]).is_file()

    def test_env_example_lists_what_the_project_needs(self, scaffolded):
        lines = (scaffolded / ".env.example").read_text(encoding="utf-8").splitlines()
        assert "KIRAK_AUTH_JWT_SECRET_KEY=" in lines
        assert "KIRAK_AUTH_VERIFICATION_KEY=" in lines
        assert "# KIRAK_REDIS_URL=" in lines
        assert not any("PAYMENT" in line for line in lines)

    def test_env_sets_every_required_variable_so_the_app_starts(self, scaffolded):
        values = _env_values(scaffolded / ".env")
        problems = validate_project(scaffolded, env_names=[k for k, v in values.items() if v])
        assert [p for p in problems if p.severity == "error"] == []
        Fernet(values["KIRAK_AUTH_VERIFICATION_KEY"].encode())
        assert len(values["KIRAK_AUTH_JWT_SECRET_KEY"].encode()) >= 32

    def test_env_auth_config_accepts_the_generated_values(self, scaffolded, monkeypatch):
        for name, value in _env_values(scaffolded / ".env").items():
            monkeypatch.setenv(name, value)
        from kirak.auth.config import AuthConfig
        AuthConfig()

    def test_each_project_gets_its_own_secrets(self, scaffolded, tmp_path):
        assert run_cli(["new", "other"]).exit_code == 0
        mine = _env_values(scaffolded / ".env")
        other = _env_values(tmp_path / "other" / ".env")
        assert mine["KIRAK_AUTH_JWT_SECRET_KEY"] != other["KIRAK_AUTH_JWT_SECRET_KEY"]
        assert mine["KIRAK_AUTH_VERIFICATION_KEY"] != other["KIRAK_AUTH_VERIFICATION_KEY"]

    def test_the_snapshot_is_committed_and_names_its_merge_driver(self, scaffolded):
        assert "models_snapshot" not in (scaffolded / ".gitignore").read_text(encoding="utf-8")
        assert (scaffolded / ".gitattributes").read_text(encoding="utf-8") == (
            "migrations/models_snapshot.json merge=kirak-snapshot\n")

    def test_env_is_gitignored_and_says_it_is_for_development(self, scaffolded):
        assert ".env" in (scaffolded / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert "development" in (scaffolded / ".env").read_text(encoding="utf-8").lower()

    @pytest.mark.parametrize("database", ["mysql", "postgres"])
    def test_a_server_database_leaves_the_password_to_fill_in(self, tmp_path, monkeypatch, database):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", database])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _env_values(tmp_path / "demo" / ".env")["DB_PASSWORD"] == ""
        assert "DB_PASSWORD" in result.stdout.split("Next steps:")[1]

    def test_next_steps_do_not_copy_the_example(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo"])
        assert "cp .env.example" not in result.stdout
        assert "DB_PASSWORD" not in _env_values(tmp_path / "demo" / ".env")

    def test_agents_md_is_short_ascii_and_names_the_facts_commands(self, scaffolded):
        text = (scaffolded / "AGENTS.md").read_text(encoding="utf-8")
        assert text.isascii()
        assert len(text.splitlines()) <= 90
        for command in ("kirak info", "kirak validate --strict --code --json", "kirak env", "--dry-run", ".venv"):
            assert command in text
        for rule in ("Kirak first", "raw SQL", "run_as", "as_system()", "kirak providers MODULE"):
            assert rule in text
        assert "KIRAK.md" in text
        assert "spec.json" in text

    def test_agents_md_has_the_agent_deploy_rules(self, scaffolded):
        """It mirrors the agent guide: no blocking login or deploy, data.needs, and every stop that asks."""
        text = (scaffolded / "AGENTS.md").read_text(encoding="utf-8")
        for rule in ("--no-input", "kirak login --no-wait", "kirak login --wait", "kirak deploy --no-wait",
                     "kirak logs --deploy ID --json", "`next`", "data.needs", "INSTANCE_REQUIRED", "DRAFT_WAITING",
                     "--allow-data-loss"):
            assert rule in text
        assert "--force" not in text

    def test_claude_md_and_gemini_md_import_agents_md_and_kirak_md(self, scaffolded):
        """Claude Code and Gemini CLI read only their own file, so each imports both docs."""
        assert (scaffolded / "CLAUDE.md").read_text(encoding="utf-8").split() == ["@AGENTS.md", "@KIRAK.md"]
        assert (scaffolded / "GEMINI.md").read_text(encoding="utf-8").split() == ["@./AGENTS.md", "@./KIRAK.md"]

    def test_agent_files_is_what_kirak_new_writes(self, scaffolded):
        """agent_files() is public so other tools (Kirak Studio) write the same files."""
        from kirak.cli.commands.new import agent_files

        for name, text in agent_files().items():
            assert (scaffolded / name).read_text(encoding="utf-8") == text

    def test_kirak_md_has_required_sections(self, scaffolded):
        text = (scaffolded / "KIRAK.md").read_text(encoding="utf-8")
        assert text.isascii()
        assert text.startswith("# demo")
        for section in ("## Overview", "## Roles", "## Models", "## Modules", "## Design Notes"):
            assert section in text

    def test_spec_json_is_valid_and_has_project_name(self, scaffolded):
        spec = json.loads((scaffolded / ".kirak" / "spec.json").read_text(encoding="utf-8"))
        assert spec["version"] == 1
        assert spec["status"] == "drafting"
        assert spec["app"]["name"] == "demo"
        assert spec["app"]["phase"] == "mvp"
        assert spec["roles"] == []
        assert spec["entities"] == []

    def test_existing_directory_is_refused(self, scaffolded, monkeypatch):
        result = run_cli(["new", "demo"])
        assert result.exit_code == 1
        assert "Code: directory_exists" in result.stderr  # An error block like every other

    def test_name_is_needed_without_here(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new"])
        assert result.exit_code == output.EXIT_USAGE
        assert "Code: bad_argument" in result.stderr
        assert _files(tmp_path) == []

    @pytest.mark.parametrize("name", ["bad name!", "my app", "_app", "app.", "caf\u00e9"])
    def test_a_name_that_is_not_a_package_name_is_refused(self, tmp_path, monkeypatch, name):
        # The name becomes pyproject.toml's name, and `pip install .` refuses an invalid one.
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", name])
        assert result.exit_code == output.EXIT_USAGE
        assert "is not a valid project name" in result.stderr
        assert "Code: bad_argument" in result.stderr
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("name", ["app", "my-app", "my_app", "App2", "my.app"])
    def test_package_names_are_accepted(self, tmp_path, monkeypatch, name):
        monkeypatch.chdir(tmp_path)
        assert run_cli(["new", name]).exit_code == 0
        assert f'name = "{name}"' in (tmp_path / name / "pyproject.toml").read_text(encoding="utf-8")


class TestDatabase:
    def test_sqlite_is_the_default(self, scaffolded):
        assert _json(scaffolded / "kirak.json")["database"] == {"type": "sqlite", "name": "demo.db"}
        assert '"kirak>=' in (scaffolded / "pyproject.toml").read_text(encoding="utf-8")

    def test_mysql(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", "mysql"])
        assert result.exit_code == 0, result.stdout + result.stderr
        scaffolded = tmp_path / "demo"
        assert _json(scaffolded / "kirak.json")["database"] == {
            "type": "mysql", "host": "localhost", "port": 3306, "name": "demo", "user": "demo_app",
            "pool_min": 1, "pool_max": 10,
        }
        assert '"kirak[mysql]>=' in (scaffolded / "pyproject.toml").read_text(encoding="utf-8")

    def test_postgres(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", "postgres"])
        assert result.exit_code == 0, result.stdout + result.stderr
        database = _json(tmp_path / "demo" / "kirak.json")["database"]
        assert (database["type"], database["port"], database["user"]) == ("postgres", 5432, "postgres")
        assert '"kirak[postgres]>=' in (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")

    def test_sqlite_is_a_file_next_to_kirak_json(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", "sqlite"])
        assert result.exit_code == 0, result.stdout + result.stderr
        assert _json(tmp_path / "demo" / "kirak.json")["database"] == {
            "type": "sqlite", "name": "demo.db",
        }
        assert '"kirak>=' in (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
        assert "*.db\n" in (tmp_path / "demo" / ".gitignore").read_text(encoding="utf-8")

    @pytest.mark.parametrize("database", ["mysql", "postgres", "sqlite"])
    def test_runtime_output_is_gitignored(self, tmp_path, monkeypatch, database):
        """The monitoring store (var/kirak/metrics.db: audit emails, IPs) and kirak.log are
        written into the project on every engine, not only with a SQLite database."""
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", database])
        assert result.exit_code == 0, result.stdout + result.stderr
        lines = (tmp_path / "demo" / ".gitignore").read_text(encoding="utf-8").splitlines()
        # Anchored: only the project root's folders, not a nested var/ or logs/ in app code.
        assert "/var/" in lines
        assert "/logs/" in lines

    @pytest.mark.parametrize("database, name", [("mysql", "my_api"), ("postgres", "my_api"), ("sqlite", "my_api.db")])
    def test_the_database_name_needs_no_quoting(self, tmp_path, monkeypatch, database, name):
        # "my-api" needed backticks / double quotes in CREATE DATABASE.
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "my-api", "--database", database])
        assert _json(tmp_path / "my-api" / "kirak.json")["database"]["name"] == name
        assert ("CREATE DATABASE my_api;" in result.stdout) == (database != "sqlite")

    def test_unknown_database_is_a_usage_error(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo", "--database", "oracle"])
        assert result.exit_code == output.EXIT_USAGE
        assert "Code: bad_argument" in result.stderr
        assert _files(tmp_path) == []

    def test_pyproject_is_installable_and_next_steps_start_with_it(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["new", "demo"])
        # Without packages = [], setuptools refuses the flat layout (src/, models/, migrations/).
        assert "[tool.setuptools]\npackages = []\n" in (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
        steps = result.stdout.split("Next steps:")[1].splitlines()
        assert steps[2].strip().startswith("pip install .")


class TestHere:
    def test_scaffolds_into_the_current_directory_named_after_it(self, tmp_path, monkeypatch):
        root = tmp_path / "my-app"
        root.mkdir()
        monkeypatch.chdir(root)
        assert run_cli(["new", "--here"]).exit_code == 0
        assert _files(root) == ALL_FILES
        assert _json(root / "kirak.json")["project_name"] == "my-app"

    def test_a_directory_name_that_is_not_a_package_name_needs_a_name(self, tmp_path, monkeypatch):
        root = tmp_path / "My Project"
        root.mkdir()
        monkeypatch.chdir(root)
        result = run_cli(["new", "--here"])
        assert result.exit_code == output.EXIT_USAGE
        assert "kirak new <name> --here" in result.stderr and list(root.iterdir()) == []
        assert run_cli(["new", "my-project", "--here"]).exit_code == 0

    def test_keeps_existing_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "AGENTS.md").write_text("# mine\n", encoding="utf-8")
        (tmp_path / "README.md").write_text("readme\n", encoding="utf-8")
        (tmp_path / ".env").write_text("MY_SECRET=x\n", encoding="utf-8")
        result = run_cli(["new", "app", "--here"])
        assert result.exit_code == 0
        assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "# mine\n"
        assert (tmp_path / ".env").read_text(encoding="utf-8") == "MY_SECRET=x\n"
        assert (tmp_path / "README.md").exists()
        assert "Kept existing AGENTS.md" in result.stdout
        assert _json(tmp_path / "kirak.json")["project_name"] == "app"

    def test_refuses_an_existing_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "kirak.json").write_text("{}", encoding="utf-8")
        result = run_cli(["new", "--here"])
        assert result.exit_code == 1
        assert "Code: project_exists" in result.stderr
        assert _files(tmp_path) == ["kirak.json"]

    def test_not_a_project_message_mentions_here(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        problems = run_cli(["info", "--json"]).envelope["problems"]
        assert "kirak new --here" in problems[0]["hint"]


def test_scaffold_gitignore_keeps_deploy_temp_files_out_of_git():
    from kirak.cli.commands.new import _GITIGNORE

    assert ".kirak/*.tmp" in _GITIGNORE.splitlines()
