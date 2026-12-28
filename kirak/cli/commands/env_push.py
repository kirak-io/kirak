# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List, Optional

import typer

from kirak.cli import output
from kirak.cli.deploy.env_push import KEPT, REFUSED, collect_push_variables, describe_refused
from kirak.cli.deploy import instances
from kirak.cli.deploy.state import instances_in_file
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.problems import CommandError, Problem


def env_push_facts(root: Path, env_file: Optional[Path] = None, dry_run: bool = False,
                   instance: Optional[str] = None) -> output.Result:
    """Push the declared provider secrets of .env (or env_file) to Studio (shared with MCP): to the instance
    `instance` names, or the project's only one, as .kirak/project.json lists them; with no instance listed, to the
    project's own secrets, which every instance gets."""
    variables, skipped = collect_push_variables(root, env_file)
    problems: List[Problem] = []

    if not variables:
        return {"pushed_variables": [], "skipped": skipped}, problems

    if dry_run:
        return {"pushed_variables": list(variables.keys()), "dry_run": True, "skipped": skipped}, problems

    # Imported here: the client loads httpx (and with it Rich), which `kirak env --json` must not.
    from kirak.cli.deploy import client, errors

    project_id, auth = client.project_auth(root)
    instance_id, problem = instances.pick(instances_in_file(root), instance)
    if problem is not None:
        raise CommandError(problem.code, problem.message)
    try:
        secrets = asyncio.run(client.push_env(project_id, variables, auth, instance_id))
    except client.K1Error as exc:
        if exc.code != errors.NOT_LOGGED_IN or not isinstance(auth, client.ClaimTokenAuth):
            raise
        # The preview's claim token, refused: the same words as `kirak deploy`
        return None, [errors.claim_token_refused(str(exc.extra.get("reason", "")))]
    return {"pushed_variables": secrets.saved, "kept": secrets.kept, "refused": secrets.refused,
            "skipped": skipped}, problems


def env_push_command(
    file: Optional[str] = typer.Option(None, "--file", help="Env file to read (default: .env in project root)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show which variables would be pushed without sending"),
    instance: Optional[str] = typer.Option(
        None, "--instance",
        help="Which of the project's instances gets the secrets, by name or id. Needed when it has more than one.",
    ),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Push declared provider secrets from .env to Studio's secure secret store."""
    root = require_project_root(directory)
    env_file = Path(file) if file else None

    def render(data: dict) -> str:
        pushed = data.get("pushed_variables", [])
        kept = data.get("kept", [])
        refused = data.get("refused", [])
        if not pushed and not kept and not refused:
            return "No provider secrets to push."
        if data.get("dry_run"):
            lines = ["Would push:"] + [f"  {name} = ***" for name in pushed]
            skipped = data.get("skipped", [])
            if skipped:
                lines.append(f"Skipped (not declared provider secrets): {', '.join(skipped)}")
            return "\n".join(lines)
        lines = [f"Pushed: {', '.join(pushed)}"] if pushed else []
        if kept:
            lines.append(f"{KEPT}: {', '.join(kept)}")
        if refused:
            lines.append(f"{REFUSED}: {describe_refused(refused)}.")
        return "\n".join(lines)

    output.run(
        "env push",
        as_json,
        lambda: env_push_facts(root, env_file, dry_run, instance),
        render,
        lambda: developer_redactor(root),
    )
