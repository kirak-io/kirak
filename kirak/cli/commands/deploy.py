# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional

import click
import typer

from kirak.cli import output
from kirak.cli.deploy import placement
from kirak.cli.deploy.claim import generate_claim_code, hash_claim_code
from kirak.cli.deploy.constants import (
    CANCELLED, CANCELLED_MESSAGE, DRAFT_STATUS, NO_PROJECT, PROJECT_NOT_FOUND, STEP_PROJECT, STUDIO_ERROR,
    STUDIO_UNREACHABLE, STUDIO_URL,
)
from kirak.cli.deploy.state import load_deploy_state, project_id_of, save_deploy_state
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.problems import Problem, error, has_errors

deploy_app = typer.Typer(name="deploy", invoke_without_command=True)

PREVIEW_GONE = 404  # Studio's answer to a claim code rotation for an expired or deleted preview
NO_UNCLAIMED_DEPLOY = "NO_UNCLAIMED_DEPLOY"
NO_CLAIM_TOKEN = "NO_CLAIM_TOKEN"

NO_INPUT_ENV = "KIRAK_NO_INPUT"
CI_ENV = "CI"
_TRUE = ("1", "true", "yes", "on")
EXIT_INTERRUPTED = output.EXIT_INTERRUPTED


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE


def _terminal() -> bool:
    """Both ends a person uses: a PTY-run agent can have a terminal stdin while nobody reads stderr."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def _interactive(as_json: bool, no_input: bool) -> bool:
    """Whether a menu or a question may run. Off it, a missing choice stops with data.needs instead."""
    if as_json or no_input or _env_true(NO_INPUT_ENV) or _env_true(CI_ENV):
        return False
    return _terminal()


def _asked(ask: Callable[[], Any]) -> Any:
    """Click turns Ctrl+C at a prompt into Abort, which the facts runner would report as a failure: keep it Ctrl+C.
    typer.prompt raises typer's own Abort (Typer has its own copy of click), which is not click's."""
    try:
        return ask()
    except (typer.Abort, click.exceptions.Abort) as exc:
        raise KeyboardInterrupt from exc


def _prompter(root: Path, steps: Any) -> Any:
    """The questions of a deploy in a terminal, on stderr so stdout stays the result. Whatever reaches the terminal
    pauses `steps` (the StepList) first: its live display would draw over it."""
    from kirak.cli.deploy import hosting
    from kirak.cli.deploy.menus import Prompter

    redactor = hosting.redactor(root)

    def ask(prompt: str) -> str:
        steps.pause()
        return _asked(lambda: typer.prompt(prompt, default="", show_default=False, err=True))

    def show(renderable: Any) -> None:
        steps.pause()
        output.echo(renderable, redactor, err=True)

    return Prompter(ask, show)


def _render_problems(problems: list) -> Any:
    """The problems VALIDATION_FAILED counts follow its block, under one heading per file as kirak validate
    prints them; any other problem as usual."""
    from kirak.cli.commands.validate import problems_by_file
    from kirak.cli.deploy.errors import VALIDATION_FAILED

    index = next((i for i, problem in enumerate(problems) if problem.code == VALIDATION_FAILED), len(problems))
    counted = problems[index + 1:]
    if not counted:
        return output.problems_view(problems)
    from rich.console import Group

    return Group(output.problems_view(problems[:index + 1]), "", problems_by_file(counted))


def _interrupted(as_json: bool, job_id: Optional[str], redactor_for: Callable) -> None:
    """Ctrl+C: exit 130. After the upload the job goes on in Studio, so say how to follow it."""
    if job_id is None:
        problem = error(CANCELLED, CANCELLED_MESSAGE)
    else:
        from kirak.cli.deploy.engine import follow_command

        problem = error(CANCELLED, "Stopped waiting. The deploy continues in Studio.", next=follow_command(job_id))
    if as_json:
        text, _code = output.json_envelope("deploy", lambda: (None, [problem]), redactor_for)
        typer.echo(text)
    else:
        typer.echo(f"{problem.message}" + (f" Follow it: {problem.next}" if problem.next else ""), err=True)
    raise typer.Exit(code=EXIT_INTERRUPTED)


@deploy_app.callback()
def deploy(
    ctx: typer.Context,
    discard_studio_changes: bool = typer.Option(
        False,
        "--discard-studio-changes",
        help="Overwrite Studio UI edits when a STUDIO_AHEAD conflict occurs.",
    ),
    allow_data_loss: bool = typer.Option(
        False,
        "--allow-data-loss",
        help="Permit a migration that drops tables or columns, without asking.",
    ),
    no_wait: bool = typer.Option(
        False, "--no-wait",
        help="Return once the bundle is uploaded and the secrets pushed, with the job_id; follow it with kirak logs --deploy ID.",
    ),
    no_input: bool = typer.Option(
        False, "--no-input",
        help=f"Never ask: no menu or question, a missing choice stops with data.needs. Also {NO_INPUT_ENV} or {CI_ENV} set to a true value; --json implies it.",
    ),
    instance: Optional[str] = typer.Option(
        None, "--instance",
        help="Which of the project's instances to deploy, by name or id. Needed off a terminal when it has more than one. A name it does not have, with --type, makes that instance.",
    ),
    choose: bool = typer.Option(
        False, "--choose",
        help="Ask which instance to deploy to (or make a new one) even when the project has only one. Terminal only.",
    ),
    instance_type: Optional[str] = typer.Option(
        None, "--type",
        help="Where a new instance runs: edge, essential, elastic, dedicated (a dedicated server, with --size) or "
             "own-cloud (an instance in your own cloud, with --cloud). For a first deploy, or with --instance NAME "
             "the project does not have yet. Without it Kirak Studio takes the one type your plan includes, or "
             "keeps the upload as a draft for you to choose there. See --options.",
    ),
    size: Optional[str] = typer.Option(
        None, "--size",
        help="The size of a dedicated server (--type dedicated) or the instance type in your cloud (--type "
             "own-cloud), as --options lists them.",
    ),
    cloud: Optional[str] = typer.Option(
        None, "--cloud",
        help="Your cloud for --type own-cloud, one of the clouds --options lists. Its credentials are added in "
             "Kirak Studio. With --options, list the sizes your own account offers there.",
    ),
    region: Optional[str] = typer.Option(None, "--region", help="A region of your cloud for --type own-cloud, or for --options --cloud (its default when left out)."),
    options: bool = typer.Option(False, "--options", help="Show where this account can deploy a new instance and what each costs, then stop. With --cloud, the sizes your own account offers."),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Deploy the Kirak project to a live public endpoint."""
    if ctx.invoked_subcommand is not None:
        return

    from kirak.cli.deploy import hosting, progress

    if options:
        from kirak.cli.deploy.engine import load_options

        start = Path(directory) if directory else None
        output.run("deploy", as_json, lambda: asyncio.run(load_options(cloud, region, start)),
                   lambda data: placement.render_options(data, cloud), lambda: hosting.redactor(start))

    root = require_project_root(directory)
    interactive = _interactive(as_json, no_input)
    uploaded: dict = {}

    _progress = progress.StepList(live=interactive)

    def _on_upload(job_id: str) -> None:
        uploaded.update(job_id=job_id)
        _progress.uploaded()

    def _compute() -> output.Result:
        ok = False
        try:
            if placement.check(instance_type, size, cloud, region) is None:
                # Before the engine's imports, a large part of the wait for a first sign of life
                _progress(STEP_PROJECT, 0.0)
            from kirak.cli.deploy.engine import execute_deploy

            data, problems = asyncio.run(execute_deploy(
                root,
                instance=instance,
                discard_studio_changes=discard_studio_changes,
                allow_data_loss=allow_data_loss,
                progress_callback=_progress,
                on_status=_progress.status,
                prompter=_prompter(root, _progress) if interactive else None,
                instance_type=instance_type,
                size=size,
                cloud=cloud,
                region=region,
                choose=choose,
                wait=not no_wait,
                on_upload=_on_upload,
            ))
            # A waiting draft is an error result, but every step shown succeeded
            ok = not has_errors(problems) or (data or {}).get("status") == DRAFT_STATUS
            return data, problems
        finally:
            # Most early exits report no last step: end the list before the result or an error is printed
            _progress.close(ok)

    def _render(data: dict) -> str:
        if data.get("status") == DRAFT_STATUS:
            from kirak.cli.deploy.engine import render_draft

            return render_draft(data)
        if "instances" in data or "needs" in data:  # a stop: its problem says what to do
            return ""
        if data.get("status") == "running":  # --no-wait: the job runs in Studio
            details = [f"URL         {data['url']}"] if data.get("url") else []
            details += [f"Claim link  {data['claim_url']}"] if data.get("claim_url") else []
            return output.ok(f"Deploy started in Studio: job {data['job_id']}", *details)
        if "url" not in data:  # a failed deploy that carries the app's own lines
            from kirak.cli.commands.logs import render_app_output

            return render_app_output(data.get("logs") or [])
        from kirak.cli.deploy.client import DeployResult
        from kirak.cli.deploy.engine import render_deploy_result

        result = DeployResult(
            project_id=data.get("project_id", ""),
            version_id=data.get("version", ""),
            url=data.get("url", ""),
            claim_url=data.get("claim_url"),
            restricted=data.get("restricted"),
            python_files=data.get("python_files", 0),
            expires_at=data.get("expires_at"),
            env_vars_pushed=data.get("env_vars_pushed", []),
            env_vars_kept=data.get("env_vars_kept", []),
            env_vars_refused=data.get("env_vars_refused", []),
            accepted_data_loss=data.get("accepted_data_loss", []),
            reused=data.get("reused", False),
            unchanged=data.get("unchanged", False),
            first_deploy=data.get("first_deploy", False),
            gitignore_updated=data.get("gitignore_updated", False),
            instance_id=data.get("instance_id"),
            instance_name=data.get("instance_name"),
            deployment=data.get("deployment"),
        )
        claim_code = progress.terminal_claim_code(root, interactive) if result.claim_url else None
        return render_deploy_result(result, [], claim_code)

    try:
        output.run("deploy", as_json, _compute, _render, lambda: hosting.redactor(root),
                   problems_render=_render_problems)
    except KeyboardInterrupt:
        _interrupted(as_json, uploaded.get("job_id"), lambda: hosting.redactor(root))


@deploy_app.command("claim-code")
def claim_code_cmd(
    new: bool = typer.Option(False, "--new", help="Rotate the claim code (resets 5-try lockout). Updates Studio."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Show (or rotate) the 8-character claim code for an unclaimed preview deploy."""
    root = require_project_root(directory)

    def _render(data: dict) -> Any:
        if data["rotated"]:
            return output.ok(f"New claim code: {data['claim_code']}", "Studio has it; the old code no longer works.")
        return output.ok(f"Claim code: {data['claim_code']}")

    output.run("deploy claim-code", as_json, lambda: claim_code_facts(root, new), _render,
               lambda: developer_redactor(root))


def claim_code_facts(root: Path, rotate: bool = False) -> output.Result:
    """The claim code of this folder's unclaimed preview. With rotate, a new code that is saved
    locally only once Studio has accepted its hash, so the local code always matches Studio's."""
    deploy_state = load_deploy_state(root) or {}
    if not deploy_state.get("claim_code"):
        return None, [error(NO_UNCLAIMED_DEPLOY, "No unclaimed deploy found. "
                                                   "This project has already been claimed or has not been deployed yet.")]
    if not rotate:
        return {"claim_code": deploy_state["claim_code"], "rotated": False}, []

    claim_token = deploy_state.get("claim_token")
    if not claim_token:
        return None, [error(NO_CLAIM_TOKEN, "Cannot rotate: no claim token found. Project may already be claimed.")]
    project_id = project_id_of(root)
    if not project_id:
        return None, [error(NO_PROJECT, "No project id found in .kirak/. Run `kirak deploy` first.")]

    new_code = generate_claim_code()
    refusal = _patch_claim_code_hash(project_id, hash_claim_code(new_code), claim_token)
    if refusal is not None:
        return None, [refusal]
    deploy_state["claim_code"] = new_code
    save_deploy_state(root, deploy_state)
    return {"claim_code": new_code, "rotated": True}, []


def _patch_claim_code_hash(project_id: str, new_hash: str, claim_token: str) -> Optional[Problem]:
    """Send Studio the new claim code hash: None once it is accepted, else why not."""
    import httpx

    from kirak.cli.deploy.client import network_cause

    try:
        response = httpx.patch(
            f"{STUDIO_URL}/api/deploy/claim-code",
            json={"project_id": project_id, "claim_code_hash": new_hash},
            headers={"X-Kirak-Claim-Token": claim_token},
            timeout=30.0,
        )
    except httpx.TransportError as exc:
        return error(STUDIO_UNREACHABLE, f"Could not reach Studio: {network_cause(exc)}")
    if 200 <= response.status_code < 300:
        return None
    if response.status_code == PREVIEW_GONE:
        return error(PROJECT_NOT_FOUND, "The preview has expired or is gone. Run `kirak deploy` to make a new one.")
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    code = body.get("error") if isinstance(body.get("error"), str) else STUDIO_ERROR
    text = f"Studio refused the new claim code (HTTP {response.status_code})."
    message = body.get("message")
    return error(code, f"{text} {message}" if message else text)
