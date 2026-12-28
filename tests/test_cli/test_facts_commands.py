# SPDX-License-Identifier: Apache-2.0
"""Tests for the facts foundation: the --json envelope, project discovery, redaction,
`kirak info` and `kirak db status --json` -- and that none of them leaks a secret."""

import json
import logging
import os

import pytest

from kirak.__version__ import __version__
from kirak.cli import output
from kirak.cli.project import NotAProjectError, find_project_root, require_project_root
from kirak.core.problems import ERROR, WARNING
from kirak.core.redact import Redactor, secret_values_from_env
from tests.test_cli.leak_harness import (
    CANARY_DB_PASSWORD,
    CANARY_PROCESS_TOKEN,
    CANARY_PROVIDER_SECRET,
    CANARY_URL_PASSWORD,
    assert_no_leak,
    run_cli,
    secret_project,
)


@pytest.fixture(autouse=True)
def restore_environ():
    """get_database_config() loads the project's .env into os.environ; undo it after each test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = secret_project(tmp_path / "proj")
    monkeypatch.chdir(root)
    monkeypatch.setenv("GITHUB_TOKEN", CANARY_PROCESS_TOKEN)
    return root


def _fake_status(rows):
    async def fake(migrations_dir):
        return rows
    return fake


# ---------------------------------------------------------------------------
# Envelope and exit codes
# ---------------------------------------------------------------------------

class TestEnvelope:
    def test_info_json_is_one_document_with_the_envelope(self, project):
        result = run_cli(["info", "--json"])
        assert result.exit_code == output.EXIT_OK
        env = result.envelope
        assert set(env) == {"kirak_version", "command", "ok", "data", "problems", "update_available"}
        assert env["update_available"] is None
        assert (env["kirak_version"], env["command"], env["ok"]) == (__version__, "info", True)

    def test_prints_and_logs_during_the_command_stay_off_stdout(self, project, monkeypatch):
        from kirak.cli.commands import info

        real = info.project_info

        def noisy(root, version):
            print("stray print from library code")
            logging.getLogger("kirak").warning("a warning while computing")
            return real(root, version)

        monkeypatch.setattr(info, "project_info", noisy)
        result = run_cli(["info", "--json"])
        assert result.envelope["command"] == "info"
        assert "stray print" in result.stderr

    def test_not_a_project_exits_2(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = run_cli(["info", "--json"])
        assert result.exit_code == output.EXIT_USAGE
        env = result.envelope
        assert env["ok"] is False and env["data"] is None
        assert env["problems"][0]["code"] == output.NOT_A_PROJECT

    @pytest.mark.parametrize("args", [["deploy"], ["deploy", "claim-code"], ["logs"], ["fmt"], ["env", "push"],
                                      ["instance-type"]])
    def test_not_a_project_is_an_error_line_not_a_traceback(self, tmp_path, monkeypatch, args):
        """These look for the project before output.run, so the main command reports it."""
        monkeypatch.chdir(tmp_path)
        result = run_cli(args)
        assert result.exit_code == output.EXIT_USAGE
        assert result.stdout == ""
        assert result.stderr.startswith("error  No Kirak project found")
        assert result.stderr.endswith("       Code: not_a_project\n")

    @pytest.mark.parametrize("args, command", [(["deploy", "--json"], "deploy"),
                                               (["deploy", "claim-code", "--json"], "deploy claim-code")])
    def test_not_a_project_with_json_is_one_envelope(self, tmp_path, monkeypatch, args, command):
        monkeypatch.chdir(tmp_path)
        result = run_cli(args)
        assert result.exit_code == output.EXIT_USAGE
        env = result.envelope
        assert (env["command"], env["ok"], env["data"]) == (command, False, None)
        assert [p["code"] for p in env["problems"]] == [output.NOT_A_PROJECT]

    def test_warnings_keep_exit_0_errors_give_1(self, project, monkeypatch):
        from kirak.cli.commands import db
        monkeypatch.setattr(db, "get_status", _fake_status([
            {"version": "0001", "name": "0001_initial", "status": "applied", "applied_at": "t"},
            {"version": "0002", "name": "0002_more", "status": "pending", "applied_at": ""},
        ]))
        result = run_cli(["db", "status", "--json"])
        assert result.exit_code == output.EXIT_OK
        # The project's models have no migration yet: a warning too
        assert [p["code"] for p in result.envelope["problems"]] == ["migration_pending", "models_not_migrated"]

        monkeypatch.setattr(db, "get_status", _fake_status([
            {"version": "0001", "name": "0001_initial", "status": "applied (MODIFIED)", "applied_at": "t"},
        ]))
        result = run_cli(["db", "status", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS
        problem = result.envelope["problems"][0]
        assert (problem["severity"], problem["code"], problem["file"]) == (
            ERROR, "migration_modified", "migrations/0001_initial.sql",
        )

    def test_command_failure_is_reported_in_the_envelope(self, project, monkeypatch):
        from kirak.cli.commands import db

        async def broken(migrations_dir):
            raise ConnectionError("database unreachable")

        monkeypatch.setattr(db, "get_status", broken)
        result = run_cli(["db", "status", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS
        assert result.envelope["problems"][0]["code"] == output.COMMAND_FAILED
        assert "database unreachable" in result.envelope["problems"][0]["message"]

    @pytest.mark.parametrize("message, code", [
        ("Connect call failed ('127.0.0.1', 1)", "db_unreachable"),
        ("password authentication failed for user \"app\"", "db_auth_failed"),
    ])
    def test_a_refused_connection_or_login_has_its_own_code(self, project, monkeypatch, message, code):
        from kirak.cli.commands import db

        async def refused(migrations_dir):
            raise ConnectionError(message)

        monkeypatch.setattr(db, "get_status", refused)
        result = run_cli(["db", "status", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS
        problem = result.envelope["problems"][0]
        assert (problem["code"], problem["message"]) == (code, message)
        assert problem["hint"]


# ---------------------------------------------------------------------------
# Project discovery
# ---------------------------------------------------------------------------

class TestProjectDiscovery:
    def test_from_the_root(self, project):
        assert find_project_root() == project.resolve()

    def test_from_a_subdirectory(self, project, monkeypatch):
        deeper = project / "models" / "nested"
        deeper.mkdir()
        monkeypatch.chdir(deeper)
        assert find_project_root() == project.resolve()
        assert run_cli(["info", "--json"]).envelope["data"]["project_root"] == str(project.resolve())

    def test_dir_option(self, project, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert run_cli(["info", "--json", "--dir", str(project / "models")]).exit_code == output.EXIT_OK

    def test_outside_any_project(self, tmp_path):
        with pytest.raises(NotAProjectError, match="No Kirak project found"):
            require_project_root(str(tmp_path))

    def test_db_commands_run_from_the_project_root(self, project, monkeypatch):
        from kirak.cli.commands import db
        seen = {}

        async def record(migrations_dir):
            seen["cwd"] = os.getcwd()
            seen["dir"] = migrations_dir
            return []

        monkeypatch.setattr(db, "get_status", record)
        monkeypatch.chdir(project / "models")
        run_cli(["db", "status", "--json"])
        assert os.path.samefile(seen["cwd"], project)
        assert seen["dir"] == project.resolve() / "migrations"


# ---------------------------------------------------------------------------
# kirak info
# ---------------------------------------------------------------------------

class TestInfo:
    def test_reports_models_agents_modules_and_migrations(self, project):
        (project / "agents").mkdir()
        (project / "agents" / "helper.json").write_text(json.dumps({"name": "helper"}), encoding="utf-8")
        (project / "migrations").mkdir()
        (project / "migrations" / "0001_initial.sql").write_text("-- sql", encoding="utf-8")
        data = run_cli(["info", "--json"]).envelope["data"]
        assert data["modules"] == ["payments"]
        assert data["models"] == {"layout": "directory", "path": "models/", "names": ["posts"]}
        assert data["agents"] == ["helper"]
        assert data["migrations"] == {"directory": True, "files": 1, "snapshot": False}
        assert data["mcp_servers"] == []

    def test_reports_mcp_servers(self, project):
        (project / "mcp").mkdir()
        (project / "mcp" / "support.json").write_text(json.dumps({
            "name": "support", "description": "d", "access": "Admin",
            "tools": {"posts_fetch": {"operation": "posts.fetch"}, "new_post": {"operation": "posts.create"}},
        }), encoding="utf-8")
        data = run_cli(["info", "--json"]).envelope["data"]
        assert data["mcp_servers"] == [{
            "name": "support", "path": "/mcp/support/", "file": "mcp/support.json", "access": "Admin",
            "tools": ["posts_fetch", "new_post"],
        }]

    def test_mcp_server_paths_follow_the_prefix(self, project):
        manifest = json.loads((project / "kirak.json").read_text(encoding="utf-8"))
        manifest["routes"] = {"module_prefixes": {"mcp": "/agents"}}
        (project / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
        (project / "mcp").mkdir()
        (project / "mcp" / "support.json").write_text(json.dumps({"name": "support", "description": "d"}),
                                                      encoding="utf-8")
        data = run_cli(["info", "--json"]).envelope["data"]
        assert data["mcp_servers"][0]["path"] == "/agents/support/"

    def test_single_models_file_and_local_override(self, project):
        import shutil
        shutil.rmtree(project / "models")
        (project / "models.json").write_text(json.dumps({"$schema": "x", "a": {}, "b": {}}), encoding="utf-8")
        (project / "kirak.local.json").write_text(json.dumps({"modules": ["storage"]}), encoding="utf-8")
        data = run_cli(["info", "--json"]).envelope["data"]
        assert data["models"]["names"] == ["a", "b"]
        assert (data["local_override"], data["modules"]) == (True, ["storage"])

    def test_invalid_json_is_an_error_problem_not_a_crash(self, project):
        (project / "agents").mkdir()
        (project / "agents" / "broken.json").write_text("{ nope", encoding="utf-8")
        result = run_cli(["info", "--json"])
        assert result.exit_code == output.EXIT_PROBLEMS
        problem = result.envelope["problems"][0]
        assert (problem["code"], problem["file"]) == ("invalid_json", "agents/broken.json")

    def test_stale_schema_export_is_a_warning(self, project):
        run_cli(["schema"])
        exported = project / ".kirak" / "agent.schema.json"
        exported.write_text(json.dumps({"x-kirak-version": "0.0.1"}), encoding="utf-8")
        result = run_cli(["info", "--json"])
        assert result.exit_code == output.EXIT_OK
        problem = result.envelope["problems"][0]
        assert (problem["severity"], problem["code"], problem["file"]) == (
            WARNING, "schemas_stale", ".kirak/agent.schema.json",
        )

    def test_missing_database_driver_is_a_warning(self, project, monkeypatch):
        from kirak.catalog import assemble

        monkeypatch.setattr(assemble, "_importable", lambda name: name != "asyncmy")
        result = run_cli(["info", "--json"])
        assert result.exit_code == output.EXIT_OK
        problem = result.envelope["problems"][0]
        assert (problem["severity"], problem["code"], problem["path"]) == (
            WARNING, "database_driver_not_installed", "database.type",
        )
        assert 'pip install "kirak[mysql]"' in problem["message"]

    def test_text_output(self, project):
        result = run_cli(["info"])
        assert result.exit_code == 0
        assert "Models:     1 model in models/: posts" in result.stdout


# ---------------------------------------------------------------------------
# kirak db status --json
# ---------------------------------------------------------------------------

class TestDbStatus:
    ROWS = [
        {"version": "0001", "name": "0001_initial", "status": "applied", "applied_at": "2026-09-25 10:00:00"},
        {"version": "0002", "name": "0002_more", "status": "pending", "applied_at": ""},
    ]

    def test_json_data(self, project, monkeypatch):
        from kirak.cli.commands import db
        monkeypatch.setattr(db, "get_status", _fake_status(self.ROWS))
        data = run_cli(["db", "status", "--json"]).envelope["data"]
        assert (data["applied"], data["pending"], data["migrations"]) == (1, 1, self.ROWS)

    def test_text_output_is_a_table(self, project, monkeypatch):
        from kirak.cli.commands import db
        monkeypatch.setattr(db, "get_status", _fake_status(self.ROWS))
        lines = run_cli(["db", "status"]).stdout.splitlines()
        assert lines[0].split() == ["VERSION", "NAME", "STATUS", "APPLIED", "AT"]
        assert lines[1].split() == ["0001", "0001_initial", "applied", "2026-09-25", "10:00:00"]
        assert lines[2].split() == ["0002", "0002_more", "pending"]

    def test_a_long_name_is_not_wrapped_off_a_terminal(self, project, monkeypatch):
        from kirak.cli.commands import db
        name = "0001_" + "x" * 300
        monkeypatch.setattr(db, "get_status", _fake_status([{**self.ROWS[0], "name": name}]))
        lines = run_cli(["db", "status"]).stdout.splitlines()
        assert len(lines) == 2 and name in lines[1] and "\x1b" not in lines[1]


class TestDbStatusDeployed:
    """kirak db status --deployed: the migration files the deployed database applied, from Studio,
    against migrations/."""

    INITIAL = "-- initial\n"
    TAGS = "-- tags\n"

    def _files(self, project):
        folder = project / "migrations"
        folder.mkdir(exist_ok=True)
        (folder / "20261201000000_initial.sql").write_text(self.INITIAL, encoding="utf-8")
        (folder / "20261202000000_tags.sql").write_text(self.TAGS, encoding="utf-8")

    def _deployed(self, monkeypatch, applied, migrated="3"):
        from kirak.cli.deploy import db_status

        asked = []

        def fetch(root, instance=None):
            asked.append(instance)
            return {"target": "essential", "live_version": "3", "migrated_version": migrated, "dialect": "postgresql",
                    "applied": applied}

        monkeypatch.setattr(db_status, "fetch_deployed_db_status", fetch)
        return asked

    @staticmethod
    def _checksum(content):
        from kirak.cli.runner import _file_checksum
        return _file_checksum(content)

    def test_instance_is_passed_to_studio(self, project, monkeypatch):
        asked = self._deployed(monkeypatch, {})
        assert run_cli(["db", "status", "--deployed", "--instance", "staging", "--json"]).exit_code == output.EXIT_OK
        assert asked == ["staging"]

    def test_instance_needs_deployed(self, project):
        assert run_cli(["db", "status", "--instance", "staging"]).exit_code == output.EXIT_USAGE

    def test_each_file_is_applied_pending_modified_or_missing_locally(self, project, monkeypatch):
        self._files(project)
        self._deployed(monkeypatch, {"20261201000000": self._checksum(self.INITIAL), "20261130000000": "gone",
                                     "20261202000000": "edited since"})
        data = run_cli(["db", "status", "--deployed", "--json"]).envelope["data"]
        assert (data["target"], data["live_version"], data["migrated_version"]) == ("essential", "3", "3")
        assert [(row["version"], row["status"]) for row in data["migrations"]] == [
            ("20261130000000", "missing locally"), ("20261201000000", "applied"),
            ("20261202000000", "applied (MODIFIED)")]

    def test_a_file_the_database_lacks_is_pending(self, project, monkeypatch):
        self._files(project)
        self._deployed(monkeypatch, {"20261201000000": self._checksum(self.INITIAL)})
        rows = run_cli(["db", "status", "--deployed", "--json"]).envelope["data"]["migrations"]
        assert rows[-1] == {"version": "20261202000000", "name": "20261202000000_tags", "status": "pending"}

    def test_text_output(self, project, monkeypatch):
        self._files(project)
        self._deployed(monkeypatch, {"20261201000000": self._checksum(self.INITIAL)}, migrated="4")
        lines = run_cli(["db", "status", "--deployed"]).stdout.splitlines()
        assert lines[0] == "Deployed: v3, migration files of v4 (essential)"
        assert lines[1].split() == ["VERSION", "NAME", "STATUS"]
        assert lines[2].split() == ["20261201000000", "20261201000000_initial", "applied"]
        assert lines[3].split() == ["20261202000000", "20261202000000_tags", "pending"]

    def test_a_pending_file_older_than_the_newest_applied_one_is_marked(self, project, monkeypatch):
        self._files(project)
        self._deployed(monkeypatch, {"20261202000000": self._checksum(self.TAGS)})
        rows = run_cli(["db", "status", "--deployed", "--json"]).envelope["data"]["migrations"]
        assert rows == [
            {"version": "20261201000000", "name": "20261201000000_initial", "status": "pending", "out_of_order": True},
            {"version": "20261202000000", "name": "20261202000000_tags", "status": "applied"}]
        lines = run_cli(["db", "status", "--deployed"]).stdout.splitlines()
        assert lines[2].split() == ["20261201000000", "20261201000000_initial", "pending", "(OUT", "OF", "ORDER)"]


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

class TestRedactor:
    def test_secret_names_and_url_passwords(self):
        values = secret_values_from_env({
            "DB_PASSWORD": "pw-value-1", "OPENAI_API_KEY": "sk-value-2", "TWILIO_ACCOUNT_SID": "AC-value-3",
            "KIRAK_REDIS_URL": "redis://:p%40ss-4@host:6379", "PATH": "/usr/bin", "DEBUG": "true",
        })
        assert values == {"pw-value-1", "sk-value-2", "AC-value-3", "p%40ss-4", "p@ss-4"}

    def test_social_login_client_assertion_is_a_secret(self):
        values = secret_values_from_env({"SOCIAL_AUTH_AZUREAD_B2C_OAUTH2_CLIENT_ASSERTION": "assertion-5"})
        assert values == {"assertion-5"}

    def test_shell_working_directory_is_not_a_secret(self):
        values = secret_values_from_env({"PWD": "/home/me/my-api", "OLDPWD": "/home/me", "DB_PWD": "pw-value-6"})
        assert values == {"pw-value-6"}

    def test_short_values_are_not_masked(self):
        assert Redactor(["abc"]).mask("abc") == "abc"

    def test_json_escaped_secret_is_masked(self):
        secret = 'quo"te\\slash'
        assert Redactor([secret]).mask(json.dumps({"x": secret})) == '{"x": "***"}'

    def test_longer_secret_containing_a_shorter_one_is_masked_whole(self):
        assert Redactor(["abcd", "abcdefgh"]).mask("abcdefgh") == "***"


# ---------------------------------------------------------------------------
# Leaks: every facts command, text and --json, success and error paths
# ---------------------------------------------------------------------------

class TestNoSecretLeaks:
    def test_info(self, project):
        assert_no_leak(run_cli(["info"]))
        assert_no_leak(run_cli(["info", "--json"]))

    def test_info_error_path(self, project, monkeypatch):
        from kirak.cli.commands import info

        def failing(root, version):
            raise RuntimeError(f"cannot read settings: password={CANARY_DB_PASSWORD} url=redis://:{CANARY_URL_PASSWORD}@h")

        monkeypatch.setattr(info, "project_info", failing)
        for args in (["info"], ["info", "--json"]):
            result = run_cli(args)
            assert result.exit_code == output.EXIT_PROBLEMS
            assert_no_leak(result)

    def test_db_status_success(self, project, monkeypatch):
        from kirak.cli.commands import db
        rows = [{"version": "0001", "name": f"0001_{CANARY_PROVIDER_SECRET}", "status": "applied", "applied_at": ""}]
        monkeypatch.setattr(db, "get_status", _fake_status(rows))
        assert_no_leak(run_cli(["db", "status", "--json"]))

    def test_db_status_error_paths(self, project, monkeypatch):
        from kirak.cli.commands import db

        async def failing(migrations_dir):
            raise ConnectionError(f"login failed for app with {CANARY_DB_PASSWORD} (token {CANARY_PROCESS_TOKEN})")

        monkeypatch.setattr(db, "get_status", failing)
        assert_no_leak(run_cli(["db", "status", "--json"]))

    def test_db_status_against_an_unreachable_database(self, project):
        """The real connection path: the driver's own error text must not carry the password."""
        assert_no_leak(run_cli(["db", "status", "--json"]))

    def test_schema(self, project):
        assert_no_leak(run_cli(["schema", "--print", "manifest"]))
        assert_no_leak(run_cli(["schema"]))
