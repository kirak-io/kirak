# SPDX-License-Identifier: Apache-2.0
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy.state import save_deploy_state

runner = CliRunner()


def _make_unclaimed_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    save_deploy_state(root, {"preview_project_id": "proj_abc", "claim_code": "K7QM-3XRD", "claim_token": "ct_abc"})
    return root


def test_deploy_callback_accepts_discard_studio_changes():
    result = runner.invoke(_app, ["deploy", "--discard-studio-changes", "--help"])
    assert result.exit_code == 0


def test_deploy_callback_accepts_allow_data_loss():
    result = runner.invoke(_app, ["deploy", "--allow-data-loss", "--help"])
    assert result.exit_code == 0


def test_deploy_passes_a_prompter_to_the_engine_in_a_terminal(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("KIRAK_NO_INPUT", raising=False)
    root = _make_unclaimed_project(tmp_path)
    with patch("kirak.cli.commands.deploy._terminal", return_value=True), \
            patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=(None, []))) as execute:
        runner.invoke(_app, ["deploy", "--dir", str(root)])
    prompter = execute.call_args.kwargs["prompter"]
    with patch("kirak.cli.commands.deploy.typer.prompt", return_value="1") as prompt:
        assert prompter.confirm_data_loss(["column x"]) is False, "the first entry keeps the data"
    prompt.assert_called_once()
    assert prompt.call_args.kwargs["err"] is True


def test_without_a_terminal_no_one_is_asked(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("kirak.cli.commands.deploy._terminal", return_value=False), \
            patch("kirak.cli.deploy.engine.execute_deploy", new=AsyncMock(return_value=(None, []))) as execute:
        runner.invoke(_app, ["deploy", "--dir", str(root)])
    assert execute.call_args.kwargs["prompter"] is None


def test_claim_code_cmd_new_generates_fresh_code(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("kirak.cli.commands.deploy._patch_claim_code_hash", return_value=None):
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])
    assert result.exit_code == 0
    assert "ok     New claim code: " in result.output
    assert "Studio has it" in result.output


def test_claim_code_cmd_new_updates_state(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("kirak.cli.commands.deploy._patch_claim_code_hash", return_value=None):
        runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])

    from kirak.cli.deploy.state import load_deploy_state
    state = load_deploy_state(root)
    assert state is not None
    assert state["claim_code"] != "K7QM-3XRD"


def test_claim_code_cmd_new_json_envelope(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("kirak.cli.commands.deploy._patch_claim_code_hash", return_value=None):
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["ok"] is True
    assert data["data"]["rotated"] is True
    assert len(data["data"]["claim_code"]) == 9  # XXXX-XXXX


def test_claim_code_cmd_new_error_when_no_claim_token(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    save_deploy_state(root, {"claim_code": "K7QM-3XRD"})  # no claim_token
    result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])
    assert result.exit_code == 1


def test_claim_code_cmd_new_error_on_instance_expired(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    with patch("httpx.patch", return_value=MagicMock(status_code=404)):
        result = runner.invoke(_app, ["deploy", "claim-code", "--new", "--dir", str(root)])
    assert result.exit_code == 1
    assert "expired" in result.output.lower() or "expired" in (result.stderr or "").lower()


def test_claim_code_cmd_without_new_still_works(tmp_path):
    root = _make_unclaimed_project(tmp_path)
    result = runner.invoke(_app, ["deploy", "claim-code", "--dir", str(root)])
    assert result.exit_code == 0
    assert "K7QM-3XRD" in result.output


def test_claim_code_patch_sends_a_uuid_project_id_as_it_is():
    from kirak.cli.commands.deploy import _patch_claim_code_hash

    with patch("httpx.patch", return_value=MagicMock(status_code=200)) as mock_patch:
        assert _patch_claim_code_hash("0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90", "hash", "ct_abc") is None
    assert mock_patch.call_args.kwargs["json"]["project_id"] == "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90"
