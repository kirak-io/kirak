# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak instance-type: show a paid app's instance type, or switch a paid extra between Essential and Elastic.

An included instance's type follows the plan, so only an extra instance switches. Studio charges the
days so far at the old price, reserves the new price for the rest of the month, and redeploys the app
with the new type's replicas in the background.
"""
from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional

import click
import typer

from kirak.cli import output
from kirak.cli.deploy import client
from kirak.cli.deploy import instances
from kirak.cli.deploy.state import instances_in_file
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.problems import CommandError, Problem

PAUSE, BILL = "pause", "bill"  # what happens past the allowance (Studio plan_limits)
RULES = {
    PAUSE: "the app is paused until the 1st",
    BILL: "extra usage is billed and the app keeps running",
}
INCLUDED_INSTANCE = "INCLUDED_INSTANCE"
SAME_TYPE = "SAME_TYPE"
UNKNOWN_TYPE = "UNKNOWN_TYPE"  # also Studio's answer to a type it does not know
# Studio's refusals, passed through as they come; the CLI never raises them
NOT_DEPLOYED = "NOT_DEPLOYED"
NOT_DEPLOYABLE = "NOT_DEPLOYABLE"
CONFIRMATION_NEEDED = "CONFIRMATION_NEEDED"
CANCELLED = "CANCELLED"
CANCELLED_MESSAGE = "Cancelled. Nothing was changed."


def _request(root, instance: Optional[str], method: str, body: Optional[Dict[str, Any]] = None) -> dict:
    """<Studio>/api/projects/<id>/deploy/instance-type as the logged-in user, for the instance `instance` names
    (or the project's only one, as .kirak/project.json lists them)."""
    project_id, auth = client.project_auth(root, allow_claim_token=False)
    instance_id, problem = instances.pick(instances_in_file(root), instance)
    if problem is not None:
        raise CommandError(problem.code, problem.message)
    params = {"instance_id": instance_id} if instance_id else None
    try:
        return client.studio_request(method, f"/api/projects/{project_id}/deploy/instance-type", auth, params=params,
                                     body=body)
    except client.K1Error as exc:
        if exc.code == client.WALLET_SHORT:
            raise client.K1Error(client.WALLET_SHORT, _wallet_short(exc)) from exc
        raise


def _wallet_short(refusal: client.K1Error) -> str:
    """The owner gets the shortfall and a top-up link; a developer is told to ask the owner."""
    answer = refusal.extra
    message = str(refusal) if str(refusal) != refusal.code else "The wallet does not cover the new type's reserve."
    if not answer.get("checkout_url"):
        return message
    return f"{message} ${answer.get('shortfall')} is missing. Top up here, then run this again: {answer['checkout_url']}"


def show_facts(root, instance: Optional[str] = None) -> output.Result:
    """The app's type, price and rule, and the types it can switch to."""
    problems: List[Problem] = []
    return _request(root, instance, "GET"), problems


def _option(current: dict, size: str) -> dict:
    """The switch_to entry for size, or a CommandError saying why there is none."""
    wanted = size.strip().lower()
    for option in current.get("switch_to") or []:
        if option["size"] == wanted:
            return option
    if not current.get("extra"):
        raise CommandError(INCLUDED_INSTANCE, "This is your plan's included instance: its type follows the plan. "
                                              "Upgrade the plan, or deploy an extra instance of the type you want.")
    if current.get("instance_type", "").lower() == wanted:
        raise CommandError(SAME_TYPE, f"This instance is {current['instance_type']} already.")
    names = ", ".join(option["size"] for option in current.get("switch_to") or []) or "none"
    raise CommandError(UNKNOWN_TYPE, f"{size!r} is not a type this instance can switch to (can switch to: {names}).")


def confirmation_text(option: dict) -> str:
    text = (f"Switch this instance to {option['name']} at ${option['price']}/month? The days so far are charged at the "
            f"old price and the rest of the month at the new one, then the app is redeployed in the background.")
    if option.get("past_allowance") == PAUSE:
        return text + (" Its extra usage so far is charged now. If it is past a limit this month, it is paused "
                       "within about 10 minutes.")
    return text + " The whole month counts against the allowance: usage past it from before the switch is billed too."


def switch_facts(root, instance: Optional[str], size: str, confirm: Callable[[str], bool]) -> output.Result:
    """Switch the app's extra instance to `size` after `confirm` agrees to the price."""
    option = _option(_request(root, instance, "GET"), size)
    if not confirm(confirmation_text(option)):
        raise CommandError(CANCELLED, CANCELLED_MESSAGE)
    problems: List[Problem] = []
    return _request(root, instance, "POST", {"size": option["size"]}), problems


def _interactive() -> bool:
    return sys.stdin.isatty()


def _confirm(yes: bool, as_json: bool) -> Callable[[str], bool]:
    """--yes agrees; JSON output and a non-terminal stdin never prompt, so a script without --yes is refused."""
    if yes:
        return lambda text: True

    def ask(text: str) -> bool:
        if as_json or not _interactive():
            raise CommandError(CONFIRMATION_NEEDED, "Switching changes the price: pass --yes to confirm.")
        try:
            return typer.confirm(text, default=False, err=True)
        except (typer.Abort, click.exceptions.Abort):
            # Ctrl+C at the question, before anything is sent; the facts runner would report Abort as a
            # failure. Typer has its own copy of click, whose Abort is not click's
            typer.echo(f"\n{CANCELLED_MESSAGE}", err=True)
            raise SystemExit(output.EXIT_INTERRUPTED)

    return ask


def _render_show(data: dict) -> str:
    """A key/value block, then the types this instance can switch to as a table."""
    if data.get("extra"):
        what = f"extra, ${data.get('monthly_price')}/month"
    else:
        what = "included in your plan; its type follows the plan"
    lines = _columns([
        ("Type:", f"{data.get('instance_type')} ({what})"),
        ("Replicas:", f"up to {data.get('max_replicas')}"),
        ("Past the allowance:", RULES.get(data.get("past_allowance"), str(data.get("past_allowance")))),
    ])
    options = data.get("switch_to") or []
    if not options:
        return "\n".join(lines)
    rows = [("Switch to", "Price", "Past the allowance", "Command")]
    rows.extend((option["name"], f"${option['price']}/month", RULES.get(option.get("past_allowance"), ""),
                 f"kirak instance-type {option['size']}") for option in options)
    return "\n".join([*lines, "", *_columns(rows)])


def _columns(rows: List[tuple]) -> List[str]:
    """Rows as columns two spaces apart; the last column is not padded."""
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]) - 1)]
    return ["  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[-1]]).rstrip() for row in rows]


def _render_switch(data: dict) -> Any:
    return output.ok(f"Switched to {data.get('instance_type')} at ${data.get('monthly_price')}/month.",
                     f"The app is redeploying with up to {data.get('max_replicas')} replicas: this takes a few minutes.")


def instance_type_command(
    size: Optional[str] = typer.Argument(None, help="The type to switch to: essential or elastic. Omit to show the current type."),
    instance: Optional[str] = typer.Option(
        None, "--instance",
        help="Which of the project's instances, by name or id. Needed when it has more than one.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Switch without asking (required with --json or without a terminal)."),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Show a paid app's instance type, or switch a paid extra instance between Essential and Elastic."""
    root = require_project_root(directory)
    if size is None:
        facts = lambda: show_facts(root, instance)  # noqa: E731
        render = _render_show
    else:
        confirm = _confirm(yes, as_json)
        facts = lambda: switch_facts(root, instance, size, confirm)  # noqa: E731
        render = _render_switch
    output.run(
        "instance-type",
        as_json,
        facts,
        lambda data: render(data) if isinstance(data, dict) else str(data),
        lambda: developer_redactor(root),
    )
