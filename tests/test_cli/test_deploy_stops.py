# SPDX-License-Identifier: Apache-2.0
"""Deploy stops: validation problems in one block, a bundle over the limit, and removed bundles."""
import json
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy import errors
from kirak.cli.deploy.client import K1JobError
from kirak.core.problems import error, warning
from tests.test_cli.leak_harness import run_cli
from tests.test_cli.project_files import PROJECT_ID
from tests.test_cli.test_deploy_instances import _deploy

runner = CliRunner()


def _project(tmp_path, manifest: dict):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


# ---- Configuration problems stop the deploy in one block

@pytest.mark.asyncio
async def test_preflight_problems_are_counted_in_one_block_before_them(tmp_path, monkeypatch):
    from kirak.cli.commands.validate import validate_facts
    from kirak.cli.deploy.engine import run_preflight

    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    root = _project(tmp_path, {"debug": True})
    _data, found = validate_facts(code=True, directory=str(root))
    errors_found = [p for p in found if p.severity == "error"]

    problems = await run_preflight(root, None)

    summary = [p for p in problems if p.code == errors.VALIDATION_FAILED]
    assert len(summary) == 1 and summary[0].severity == "error"
    count = len(errors_found)
    noun = "problem" if count == 1 else "problems"
    assert summary[0].message == f"Your project has {count} {noun} to fix before it can be deployed."
    assert summary[0].hint == "To check again without deploying, run `kirak validate`."
    assert summary[0].next == "kirak validate"
    # Additive: every problem kirak validate found is still reported, after the block
    after = problems[problems.index(summary[0]) + 1:]
    assert [p for p in after if p.severity == "error"] == errors_found


@pytest.mark.asyncio
async def test_warnings_alone_do_not_stop_the_deploy(tmp_path, monkeypatch):
    from kirak.cli.deploy.engine import run_preflight

    monkeypatch.setenv("KIRAK_SKIP_VERSION_CHECK", "1")
    root = _project(tmp_path, {"database": {"name": "app"}})
    monkeypatch.chdir(root)
    assert run_cli(["db", "makemigrations"]).exit_code == 0

    problems = await run_preflight(root, None)
    assert all(p.severity == "warning" for p in problems)
    assert all(p.code != errors.VALIDATION_FAILED for p in problems)


def test_one_problem_is_singular():
    assert errors.validation_failed(1).message == "Your project has 1 problem to fix before it can be deployed."


_PROBLEMS = [
    warning("DEPLOY_JSON_TRACKED", ".kirak/deploy.json is tracked in git."),
    errors.validation_failed(2),
    error("schema_required", "'type' is a required property", "models/posts.json", "posts.schema.title"),
    error("unknown_key", "Unknown key 'debugg'", "kirak.json", "debugg"),
]


def test_the_text_is_the_block_then_the_problems_under_their_files(tmp_path):
    root = _project(tmp_path, {})
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(None, _PROBLEMS)):
        result = runner.invoke(_app, ["deploy", "--dir", str(root)])

    assert result.exit_code == 1
    lines = [line.rstrip() for line in result.output.splitlines()]
    start = lines.index("error  Your project has 2 problems to fix before it can be deployed.")
    assert lines[start - 1].startswith("warn   .kirak/deploy.json is tracked in git.")
    assert lines[start:] == [
        "error  Your project has 2 problems to fix before it can be deployed.",
        "       To check again without deploying, run `kirak validate`.",
        "       next: kirak validate",
        "       Code: VALIDATION_FAILED",
        "",
        "models/posts.json",
        "error  'type' is a required property (posts.schema.title)",
        "       Code: schema_required",
        "",
        "kirak.json",
        "error  Unknown key 'debugg'",
        "       Code: unknown_key",
    ]


def test_the_json_keeps_every_problem(tmp_path):
    root = _project(tmp_path, {})
    with patch("kirak.cli.deploy.engine.execute_deploy", return_value=(None, _PROBLEMS)):
        result = runner.invoke(_app, ["deploy", "--json", "--dir", str(root)])

    problems = json.loads(result.stdout)["problems"]
    assert [p["code"] for p in problems] == ["DEPLOY_JSON_TRACKED", "VALIDATION_FAILED", "schema_required",
                                             "unknown_key"]
    assert problems[2]["file"] == "models/posts.json"


@pytest.mark.asyncio
async def test_studios_validation_failed_counts_its_total_in_the_same_block(tmp_path):
    sent = [{"severity": "error", "code": "schema_required", "message": "missing", "file": "models/posts.json",
             "path": "posts"}]
    refused = AsyncMock(side_effect=K1JobError(errors.VALIDATION_FAILED, "kirak validate found problems",
                                               problems=sent, total=120))

    data, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": refused},
                                         file_instances={"i1": {"name": "production", "type": "essential"}})

    assert data is None
    assert [p.code for p in problems] == [errors.VALIDATION_FAILED, "schema_required"]
    assert problems[0].message == "Your project has 120 problems to fix before it can be deployed."
    assert problems[0].next == "kirak validate"
    assert (problems[1].file, problems[1].path) == ("models/posts.json", "posts")


@pytest.mark.asyncio
async def test_studios_validation_failed_without_a_list_keeps_its_own_block(tmp_path):
    refused = AsyncMock(side_effect=K1JobError(errors.VALIDATION_FAILED, "kirak validate found problems"))

    _, problems, _, _ = await _deploy(tmp_path, {"kirak.cli.deploy.client.track_progress": refused},
                                      file_instances={"i1": {"name": "production", "type": "essential"}})

    assert [p.code for p in problems] == [errors.VALIDATION_FAILED]
    assert problems[0].next == "kirak validate"


# ---- A bundle over the upload limit is never uploaded

def _large_project(tmp_path):
    from kirak.cli.deploy import bundler

    root = _project(tmp_path, {})
    (root / "data").mkdir()
    # Random-looking text: it does not compress below the limit
    import random
    rng = random.Random(1)
    (root / "data" / "rows.csv").write_text("".join(rng.choice("abcdefghij0123456789,\n") for _ in range(60_000)))
    (root / "big.json").write_text(json.dumps([rng.random() for _ in range(2_000)]))
    (root / "main.py").write_text("print('hi')\n")
    return root, bundler


def test_a_bundle_over_the_limit_names_its_largest_parts(tmp_path, monkeypatch):
    root, bundler = _large_project(tmp_path)
    monkeypatch.setattr(bundler, "MAX_UPLOAD_BYTES", 10_000)

    bundle, _manifest, problems = bundler.build_bundle(root)
    bundler.discard_bundle(bundle)

    assert [p.code for p in problems] == [errors.BUNDLE_TOO_LARGE]
    problem = problems[0]
    assert problem.message.startswith("The bundle is ") and "compressed; Kirak Studio takes up to " in problem.message
    assert "Nothing was uploaded." in problem.message
    assert "Move or delete large files" in problem.hint
    # The largest bundled parts, folders by their files' total, largest first
    assert problem.hint.index("data/ 0.1 MB") < problem.hint.index("big.json")
    assert "main.py" in problem.hint


def test_a_bundle_under_the_limit_has_no_problem(tmp_path):
    root, bundler = _large_project(tmp_path)

    bundle, _manifest, problems = bundler.build_bundle(root)
    bundler.discard_bundle(bundle)

    assert problems == []


def test_without_studio_s_limit_it_is_studio_s_default(tmp_path):
    from kirak.cli.deploy import bundler

    assert bundler.MAX_UPLOAD_BYTES == 30 * 1024 * 1024


def test_the_limit_studio_names_is_the_one_checked(tmp_path):
    root, bundler = _large_project(tmp_path)

    bundle, _manifest, problems = bundler.build_bundle(root, max_upload_bytes=10_000)
    bundler.discard_bundle(bundle)

    assert [p.code for p in problems] == [errors.BUNDLE_TOO_LARGE]
    assert "Kirak Studio takes up to 0.0 MB" in problems[0].message


@pytest.mark.asyncio
async def test_the_engine_checks_the_bundle_against_studio_s_limit(tmp_path):
    seen = []
    built = tmp_path / "b3.tar.gz"
    built.write_bytes(b"x")

    def build(*args, **kwargs):
        seen.append(kwargs.get("max_upload_bytes"))
        return built, {"files": {}}, [errors.too_large(errors.BUNDLE_TOO_LARGE, "too large", [])]

    await _deploy(tmp_path, {"kirak.cli.deploy.bundler.build_bundle": build,
                             "kirak.cli.deploy.engine.studio_upload_limit": lambda: 12_345},
                  file_instances={"i1": {"name": "production", "type": "essential"}})

    assert seen == [12_345]


@pytest.mark.asyncio
async def test_the_engine_stops_before_the_upload(tmp_path):
    too_large = errors.too_large(errors.BUNDLE_TOO_LARGE, "The bundle is 40.0 MB", [("data/", 41 * 1024 * 1024)])
    built = tmp_path / "b2.tar.gz"
    built.write_bytes(b"x")
    data, problems, mocks, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.bundler.build_bundle": lambda *a, **k: (built, {"files": {}}, [too_large])},
        file_instances={"i1": {"name": "production", "type": "essential"}})

    assert data is None and [p.code for p in problems] == [errors.BUNDLE_TOO_LARGE]
    mocks["upload_deploy"].assert_not_awaited()


@pytest.mark.asyncio
async def test_payload_too_large_from_studio_gets_the_same_block(tmp_path):
    from kirak.cli.deploy.client import K1Error

    refused = AsyncMock(side_effect=K1Error(errors.PAYLOAD_TOO_LARGE,
                                            "Request body too large: the limit is 32505856 bytes"))
    _, problems, _, _ = await _deploy(tmp_path, {
        "kirak.cli.deploy.client.upload_deploy": refused,
        "kirak.cli.deploy.bundler.build_bundle": lambda *a, **k: (tmp_path / "b.tar.gz",
                                                                   {"files": {"kirak.json": "h"}}, [])},
        file_instances={"i1": {"name": "production", "type": "essential"}})

    assert [p.code for p in problems] == [errors.PAYLOAD_TOO_LARGE]
    assert problems[0].message == "Request body too large: the limit is 32505856 bytes"
    assert "Move or delete large files" in problems[0].hint and "Largest bundled: kirak.json 0.0 MB" in problems[0].hint
