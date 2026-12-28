# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from kirak.cli import _app
from kirak.cli.deploy.client import BearerAuth, PushedSecrets, push_env
from kirak.cli.deploy.env_push import collect_push_variables
from kirak.cli.deploy.state import save_deploy_state

runner = CliRunner()

_DECLARED = {"OPENAI_API_KEY", "STRIPE_SECRET_KEY"}


def _make_project(tmp_path, env_content: str = "") -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "kirak.json").write_text('{"name": "test"}')
    if env_content:
        (root / ".env").write_text(env_content)
    return root


# --- collect_push_variables ---

def test_collect_push_variables_returns_empty_when_no_env(tmp_path):
    root = _make_project(tmp_path)
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        to_push, skipped = collect_push_variables(root)
    assert to_push == {}
    assert skipped == []


def test_collect_push_variables_filters_to_declared(tmp_path):
    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\nDB_PASSWORD=secret\nSTRIPE_SECRET_KEY=sk_live_xyz\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        to_push, skipped = collect_push_variables(root)
    assert set(to_push.keys()) == {"OPENAI_API_KEY", "STRIPE_SECRET_KEY"}
    assert "DB_PASSWORD" in skipped


@pytest.mark.asyncio
async def test_a_deploy_does_not_push_the_keys_studio_sets_for_the_instance(tmp_path):
    """Studio makes the auth keys of each instance and keeps its own, so pushing the local ones
    only printed `Secrets already set in Studio, kept` on every deploy."""
    from kirak.cli.deploy import engine

    root = _make_project(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY=local\nKIRAK_AUTH_VERIFICATION_KEY=local\n"
                                   "OPENAI_API_KEY=sk-abc\n")
    declared = _DECLARED | {"KIRAK_AUTH_JWT_SECRET_KEY", "KIRAK_AUTH_VERIFICATION_KEY"}
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=declared), \
         patch("kirak.cli.deploy.client.push_env", AsyncMock(return_value=PushedSecrets())) as push:
        await engine._push_secrets(root, "p1", MagicMock(), None, MagicMock(), MagicMock())

    assert push.await_args.args[1] == {"OPENAI_API_KEY": "sk-abc"}


@pytest.mark.asyncio
async def test_a_deploy_with_only_those_keys_pushes_nothing(tmp_path):
    from kirak.cli.deploy import engine

    root = _make_project(tmp_path, "KIRAK_AUTH_JWT_SECRET_KEY=local\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value={"KIRAK_AUTH_JWT_SECRET_KEY"}), \
         patch("kirak.cli.deploy.client.push_env", AsyncMock()) as push:
        await engine._push_secrets(root, "p1", MagicMock(), None, MagicMock(), MagicMock())

    push.assert_not_awaited()


def test_collect_push_variables_skips_empty_values(tmp_path):
    root = _make_project(tmp_path, "OPENAI_API_KEY=\nSTRIPE_SECRET_KEY=sk_live_xyz\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        to_push, skipped = collect_push_variables(root)
    assert "OPENAI_API_KEY" not in to_push
    assert "STRIPE_SECRET_KEY" in to_push


def test_collect_push_variables_includes_instance_and_social_secrets(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    manifest = {
        "modules": ["payments"],
        "payments": {"default_provider": "eu", "providers": {"eu": {"type": "stripe"}}},
        "auth": {"social_providers": ["discord"]},
    }
    (root / "kirak.json").write_text(json.dumps(manifest))
    (root / ".env").write_text(
        "KIRAK_PAYMENT_EU_SECRET_KEY=sk_live_xyz\n"
        "SOCIAL_AUTH_DISCORD_SECRET=discord-secret\n"
        "LOCAL_VAR=foo\n"
    )
    to_push, skipped = collect_push_variables(root)
    assert to_push == {
        "KIRAK_PAYMENT_EU_SECRET_KEY": "sk_live_xyz",
        "SOCIAL_AUTH_DISCORD_SECRET": "discord-secret",
    }
    assert skipped == ["LOCAL_VAR"]


def test_collect_push_variables_uses_custom_env_file(tmp_path):
    root = _make_project(tmp_path)
    custom = tmp_path / "prod.env"
    custom.write_text("OPENAI_API_KEY=sk-prod\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        to_push, _ = collect_push_variables(root, env_file=custom)
    assert to_push.get("OPENAI_API_KEY") == "sk-prod"


# --- push_env ---

@pytest.mark.asyncio
async def test_push_env_posts_variables():
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.aclose = AsyncMock()
    response = MagicMock()
    response.status_code = 200
    refused = [{"name": "BIG", "reason": "too_large", "limit_bytes": 65536}]
    response.json.return_value = {"data": {"saved": ["OPENAI_API_KEY"], "kept": ["OLD_KEY"], "refused": refused}}
    mock.post.return_value = response

    secrets = await push_env("42", {"OPENAI_API_KEY": "sk-abc", "OLD_KEY": "kept", "BIG": "x"}, BearerAuth("tok"),
                             _client=mock)
    assert secrets == PushedSecrets(saved=["OPENAI_API_KEY"], kept=["OLD_KEY"], refused=refused), "S23"
    mock.post.assert_called_once()
    call_kwargs = mock.post.call_args
    posted_json = call_kwargs.kwargs.get("json") or call_kwargs[1].get("json", {})
    assert posted_json["variables"]["OPENAI_API_KEY"] == "sk-abc"
    assert posted_json["project_id"] == "42"



@pytest.mark.asyncio
async def test_push_env_sends_a_uuid_project_id_as_it_is():
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.aclose = AsyncMock()
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"data": {"saved": []}}
    mock.post.return_value = response

    await push_env("0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90", {"OPENAI_API_KEY": "sk-abc"}, BearerAuth("tok"), _client=mock)
    assert mock.post.call_args.kwargs["json"]["project_id"] == "0193f7a2-6c1e-7b4d-9a2f-3e8c5d1b7a90"

@pytest.mark.asyncio
async def test_push_env_raises_on_401():
    from kirak.cli.deploy.client import K1Error
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.aclose = AsyncMock()
    response = MagicMock()
    response.status_code = 401
    response.json.return_value = {"code": "NOT_LOGGED_IN", "message": "auth required"}
    response.headers = {}
    mock.post.return_value = response

    with pytest.raises(K1Error) as exc_info:
        await push_env("42", {"OPENAI_API_KEY": "sk-abc"}, BearerAuth("bad"), _client=mock)
    assert exc_info.value.code == "SESSION_EXPIRED"


@pytest.mark.asyncio
async def test_push_env_unreachable_is_studio_unreachable():
    from kirak.cli.deploy.client import K1Error
    mock = AsyncMock(spec=httpx.AsyncClient)
    mock.aclose = AsyncMock()
    mock.post.side_effect = httpx.ConnectError("refused")

    with pytest.raises(K1Error) as exc_info:
        await push_env("42", {"OPENAI_API_KEY": "sk-abc"}, BearerAuth("tok"), _client=mock)
    assert exc_info.value.code == "STUDIO_UNREACHABLE"


# --- CLI command ---

def test_env_push_command_dry_run(tmp_path):
    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        result = runner.invoke(_app, ["env", "push", "--dry-run", "--dir", str(root)])
    assert result.exit_code == 0
    assert "Would push" in result.output
    assert "***" in result.output


def test_env_push_command_no_secrets(tmp_path):
    root = _make_project(tmp_path, "LOCAL_VAR=foo\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        result = runner.invoke(_app, ["env", "push", "--dry-run", "--dir", str(root)])
    assert result.exit_code == 0
    assert "No provider secrets" in result.output


def test_env_push_command_requires_auth(tmp_path):
    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED), \
         patch("kirak.cli.deploy.client.get_token", return_value=None):
        result = runner.invoke(_app, ["env", "push", "--dir", str(root)])
    assert result.exit_code == 1


def test_env_push_command_json_dry_run(tmp_path):
    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\n")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED):
        result = runner.invoke(_app, ["env", "push", "--dry-run", "--json", "--dir", str(root)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["ok"] is True
    assert "OPENAI_API_KEY" in data["data"]["pushed_variables"]
    assert data["data"]["dry_run"] is True


# --- the instance the secrets go to (W5-A1) ---

def _deployed(tmp_path, instances):
    from tests.test_cli.project_files import write_studio_file

    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\n")
    write_studio_file(root, "42", instances)
    return root


def _push(root, *args):
    pushed = AsyncMock(return_value=PushedSecrets(saved=["OPENAI_API_KEY"]))
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED), \
         patch("kirak.cli.deploy.client.get_token", return_value="tok"), \
         patch("kirak.cli.deploy.client.push_env", pushed):
        result = runner.invoke(_app, ["env", "push", *args, "--json", "--dir", str(root)])
    return result, pushed


def test_env_push_goes_to_the_projects_only_instance(tmp_path):
    from tests.test_cli.project_files import PRODUCTION

    result, pushed = _push(_deployed(tmp_path, None))
    assert result.exit_code == 0, result.output
    assert pushed.await_args.args[3] == PRODUCTION


def test_env_push_with_several_instances_needs_one_named(tmp_path):
    from tests.test_cli.project_files import PRODUCTION, STAGING

    root = _deployed(tmp_path, {PRODUCTION: {"name": "production", "type": "essential"},
                                STAGING: {"name": "staging", "type": "elastic"}})
    refused, not_sent = _push(root)
    named, pushed = _push(root, "--instance", "staging")

    assert refused.exit_code == 1
    assert [p["code"] for p in json.loads(refused.stdout)["problems"]] == ["INSTANCE_REQUIRED"]
    not_sent.assert_not_awaited()
    assert named.exit_code == 0, named.output
    assert pushed.await_args.args[3] == STAGING


def _push_answered(root, secrets, *args):
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED), \
         patch("kirak.cli.deploy.client.get_token", return_value="tok"), \
         patch("kirak.cli.deploy.client.push_env", AsyncMock(return_value=secrets)):
        return runner.invoke(_app, ["env", "push", *args, "--dir", str(root)])


def test_env_push_tells_kept_from_refused(tmp_path):
    """A key Studio already has is a plain line; a refused one names Studio's reason."""
    root = _deployed(tmp_path, None)
    secrets = PushedSecrets(kept=["OPENAI_API_KEY"],
                            refused=[{"name": "STRIPE_SECRET_KEY", "reason": "too_large", "limit_bytes": 65536}])

    text = _push_answered(root, secrets)
    data = json.loads(_push_answered(root, secrets, "--json").stdout)["data"]

    assert text.exit_code == 0, text.output
    assert ("Secrets already set in Studio, kept as they are there (change them in Studio): OPENAI_API_KEY"
            in text.output)
    assert "Secrets Studio did not save: STRIPE_SECRET_KEY (over its 64 KB limit)." in text.output
    assert data["kept"] == ["OPENAI_API_KEY"] and data["refused"] == secrets.refused


def test_env_push_of_a_claimed_preview_says_so_as_deploy_does(tmp_path):
    """Studio's `claimed` reason for the preview's claim token reads as `kirak deploy` words it."""
    from kirak.cli.deploy.client import K1Error

    root = _make_project(tmp_path, "OPENAI_API_KEY=sk-abc\n")
    save_deploy_state(root, {"preview_project_id": "42", "claim_token": "ct"})
    claimed = K1Error("NOT_LOGGED_IN", "This preview has been claimed: log in to deploy it", reason="claimed")
    with patch("kirak.cli.deploy.env_push._declared_secret_names", return_value=_DECLARED), \
         patch("kirak.cli.deploy.client.get_token", return_value=None), \
         patch("kirak.cli.deploy.client.push_env", AsyncMock(side_effect=claimed)):
        result = runner.invoke(_app, ["env", "push", "--json", "--dir", str(root)])

    problem = json.loads(result.stdout)["problems"][0]
    assert result.exit_code == 1
    assert problem["code"] == "NOT_LOGGED_IN"
    assert problem["message"] == "This preview has been claimed into an account."
    assert problem["hint"].startswith("Log in with the account that claimed it")
