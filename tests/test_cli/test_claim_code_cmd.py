# SPDX-License-Identifier: Apache-2.0
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy.state import load_deploy_state, save_deploy_state
from tests.test_cli.project_files import write_studio_file

runner = CliRunner()


def _make_unclaimed_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    # An unclaimed preview has no project.json: its project id is kept with its claim state
    save_deploy_state(root, {"preview_project_id": "proj_abc", "claim_code": "K7QM-3XRD", "claim_token": "ct_abc"})
    return root


def _make_claimed_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    write_studio_file(root, "proj_abc")
    # no claim_code in deploy state: already claimed
    return root


def test_claim_code_prints_code(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result = runner.invoke(_app, ["deploy", "claim-code", "--dir", str(root)])
    assert result.exit_code == 0
    assert result.stdout == "ok     Claim code: K7QM-3XRD\n"


def test_claim_code_json_envelope(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result = runner.invoke(_app, ["deploy", "claim-code", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["ok"] is True
    assert data["data"]["claim_code"] == "K7QM-3XRD"


def test_claim_code_error_when_no_deploy(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    result = runner.invoke(_app, ["deploy", "claim-code", "--dir", str(root)])
    assert result.exit_code == 1


def test_claim_code_error_when_already_claimed(tmp_path):
    root = _make_claimed_project(tmp_path)
    result = runner.invoke(_app, ["deploy", "claim-code", "--dir", str(root)])
    assert result.exit_code == 1


def test_claim_code_json_error_when_no_deploy(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    result = runner.invoke(_app, ["deploy", "claim-code", "--json", "--dir", str(root)])
    data = json.loads(result.output)
    assert data["ok"] is False
    assert any(p["code"] == "NO_UNCLAIMED_DEPLOY" for p in data["problems"])


def _studio_answer(status_code, body=None):
    response = MagicMock(status_code=status_code)
    if body is None:
        response.json.side_effect = ValueError("not JSON")
    else:
        response.json.return_value = body
    return response


def _rotate(root, answer):
    patcher = patch("httpx.patch", side_effect=answer) if isinstance(answer, Exception) \
        else patch("httpx.patch", return_value=answer)
    with patcher as mock_patch:
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--json", "--dir", str(root)])
    return result, mock_patch


def _local_code(root):
    return load_deploy_state(root)["claim_code"]


def test_claim_code_rotate_saves_the_new_code_on_success(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result, mock_patch = _rotate(root, _studio_answer(200, {"status": "success", "data": {}}))
    data = json.loads(result.stdout)
    assert result.exit_code == 0
    assert data["data"]["rotated"] is True
    assert data["data"]["claim_code"] == _local_code(root) != "K7QM-3XRD"
    assert mock_patch.call_args.kwargs["json"]["project_id"] == "proj_abc"


def test_claim_code_json_is_the_shared_envelope(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result = runner.invoke(_app, ["deploy", "claim-code", "--json", "--dir", str(root)])
    assert result.stdout.startswith("{\n  ")


@pytest.mark.parametrize("answer, code", [
    (_studio_answer(403, {"status": "error", "error": "NOT_ALLOWED", "message": "Wrong claim token."}), "NOT_ALLOWED"),
    (_studio_answer(500), "STUDIO_ERROR"),
    (_studio_answer(404, {"error": "PROJECT_NOT_FOUND", "message": "No such project"}), "PROJECT_NOT_FOUND"),
])
def test_refused_rotation_keeps_the_old_code(tmp_path, answer, code):
    root = _make_unclaimed_project(tmp_path)
    result, _ = _rotate(root, answer)
    data = json.loads(result.stdout)
    assert result.exit_code == 1
    assert data["ok"] is False
    assert [p["code"] for p in data["problems"]] == [code]
    assert _local_code(root) == "K7QM-3XRD"


def test_refusal_carries_studio_message(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result, _ = _rotate(root, _studio_answer(403, {"error": "NOT_ALLOWED", "message": "Wrong claim token."}))
    assert "Wrong claim token." in json.loads(result.stdout)["problems"][0]["message"]


def test_unreachable_studio_is_reported_not_a_traceback(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result, _ = _rotate(root, httpx.ConnectError("connection refused"))
    data = json.loads(result.stdout)
    assert result.exit_code == 1
    assert [p["code"] for p in data["problems"]] == ["STUDIO_UNREACHABLE"]
    assert _local_code(root) == "K7QM-3XRD"


def test_rotation_without_project_id_sends_nothing(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    save_deploy_state(root, {"claim_code": "K7QM-3XRD", "claim_token": "ct_abc"})
    result, mock_patch = _rotate(root, _studio_answer(200, {}))
    data = json.loads(result.stdout)
    assert result.exit_code == 1
    assert [p["code"] for p in data["problems"]] == ["NO_PROJECT"]
    mock_patch.assert_not_called()
    assert _local_code(root) == "K7QM-3XRD"


def test_rotation_text_is_an_ok_line_with_the_new_code(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("httpx.patch", return_value=_studio_answer(200, {"status": "success", "data": {}})):
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [f"ok     New claim code: {_local_code(root)}",
                                          "       Studio has it; the old code no longer works."]


def test_t_claim_a_refusal_is_the_shared_error_block(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    answer = _studio_answer(403, {"error": "NOT_ALLOWED", "message": "Wrong claim token."})
    with patch("httpx.patch", return_value=answer):
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.splitlines() == ["error  Studio refused the new claim code (HTTP 403). Wrong claim token.",
                                          "       Code: NOT_ALLOWED"]
