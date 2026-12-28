# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

import typer

from kirak.cli import output
from kirak.cli.deploy import client, instances
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.problems import ERROR, WARNING, CommandError, Problem, UsageError
from kirak.core.redact import Redactor

# A deploy job's states once it stopped (Studio deploy_intake/results.py).
VALIDATED = "validated"
FINISHED_STATES = frozenset({VALIDATED, "rejected", "failed"})
FOLLOW_INTERVAL_SECONDS = 2
FOLLOW_TIMEOUT_SECONDS = 30 * 60
DEFAULT_APP_LINES = 100
MAX_APP_LINES = 500  # Studio's cap for /app-logs
BAD_DEPLOY_ID = "BAD_DEPLOY_ID"
FOLLOW_TIMEOUT = "FOLLOW_TIMEOUT"
DIM = "dim"  # the app's own lines and an error's code line
# What Studio's job endpoint answers for a job; it reads the scheduler too (a retry, INTAKE_FAILED)
_JOB_FIELDS = ("state", "step", "version", "url", "problems", "warnings", "accepted_data_loss", "error", "retrying")


def _studio_get(root, path: str, params: Optional[Dict[str, Any]]) -> dict:
    """GET <Studio>/api/deploy/projects/<id>/<path> as the logged-in user or the claim token."""
    project_id, auth = client.project_auth(root)
    return client.studio_request("GET", f"/api/deploy/projects/{project_id}/{path}", auth, params=params)


def _job_state(root, job_id: str) -> dict:
    """Deploy job `job_id` as the deploy polls it. The logs endpoint reads only the job's result file, where a
    job the scheduler is retrying or gave up on stays queued."""
    _project_id, auth = client.project_auth(root)
    job = client.studio_request("GET", f"/api/deploy/jobs/{job_id}", auth)
    return {key: job[key] for key in _JOB_FIELDS if key in job}


def _check_deploy_id(deploy_id: Optional[str]) -> Optional[str]:
    """Studio's job ids are opaque (UUIDv7 today): only a blank one is refused here."""
    if deploy_id is None:
        return None
    text = deploy_id.strip()
    if not text:
        raise UsageError(BAD_DEPLOY_ID, "Deploy ID is empty: give the job_id `kirak deploy` printed.")
    return text


def _record(timestamp: Any, stage: str, level: Any, message: str) -> dict:
    return {"timestamp": timestamp or "", "stage": stage, "level": str(level or "info").lower(), "message": message}


def deploy_records(data: dict) -> List[dict]:
    """The deploy result as one list of {timestamp, stage, level, message}, oldest stage first: the
    validation problems, the warnings, the error, and the failed app's own lines."""
    when = data.get("finished_at") or data.get("created_at")
    records = []
    for problem in data.get("problems") or []:
        records.append(_record(when, "validate", problem.get("severity", "error"),
                               f"[{problem.get('code', '')}] {problem.get('message', '')}".rstrip()))
    for warning in data.get("warnings") or []:
        records.append(_record(when, "deploy", "warning",
                               f"[{warning.get('code', '')}] {warning.get('message', '')}".rstrip()))
    error = data.get("error")
    if not error:
        return records
    message = error.get("code", "") + (f": {error['message']}" if error.get("message") else "")
    records.append(_record(when, data.get("step") or "deploy", "error", message))
    for line in (error.get("details") or {}).get("logs") or []:
        records.append(_record(line.get("timestamp"), "runtime", line.get("level"), line.get("message", "")))
    return records


def logs_facts(root, deploy_id: Optional[str] = None, instance: Optional[str] = None) -> output.Result:
    """One deploy's result from Studio, the newest without deploy_id (of the instance `instance` names, or the
    project's only one) (shared with MCP). A job that has not finished is read from the job endpoint too, so
    polling this answers with its current state."""
    job_id = _check_deploy_id(deploy_id)
    # A job id names its own instance; without one, the newest deploy of the instance asked for
    params = {"job_id": job_id} if job_id is not None else instances.instance_params(root, instance)
    try:
        data = _studio_get(root, "logs", params or None)
    except client.K1Error as exc:
        if exc.code == client.JOB_NOT_FOUND and job_id is None:
            exc.hint = "A draft is not deployed until you finish it in Kirak Studio."
        raise
    if job_id is not None and data.get("state") not in FINISHED_STATES:
        data.update(_job_state(root, job_id))
    data["records"] = deploy_records(data)
    problems: List[Problem] = []
    return data, problems


def follow_facts(root, deploy_id: Optional[str], on_change: Callable[[dict], None],
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, instance: Optional[str] = None) -> output.Result:
    """logs_facts again every FOLLOW_INTERVAL_SECONDS until the deploy stops; on_change gets each
    new (state, step)."""
    deadline = clock() + FOLLOW_TIMEOUT_SECONDS
    seen = None
    while True:
        data, problems = logs_facts(root, deploy_id, instance)
        now = (data.get("state"), data.get("step"))
        if now != seen:
            seen = now
            on_change(data)
        if data.get("state") in FINISHED_STATES:
            return data, problems
        if clock() >= deadline:
            raise CommandError(FOLLOW_TIMEOUT, f"The deploy has not finished after {FOLLOW_TIMEOUT_SECONDS // 60} "
                                               "minutes. Run `kirak logs` again later.")
        sleep(FOLLOW_INTERVAL_SECONDS)


def app_logs_facts(root, lines: int = DEFAULT_APP_LINES, instance: Optional[str] = None) -> output.Result:
    """The running app's last log lines (not on Edge), oldest first: of the instance `instance` names, or the
    project's only one."""
    data = _studio_get(root, "app-logs", {"lines": lines, **instances.instance_params(root, instance)})
    data["records"] = [_record(line.get("timestamp"), "runtime", line.get("level"), line.get("message", ""))
                       for line in data.get("lines") or []]
    problems: List[Problem] = []
    return data, problems


def _render_logs(data: dict) -> Any:
    """The deploy's result as a key/value block, its problems and warnings as labelled lines, the error as an
    error block and the failed app's own lines dimmed."""
    from rich.console import Group
    from rich.text import Text

    parts: List[Any] = [Text(_result_block(data))]
    problems = _problems(data)
    if problems:
        parts.extend([Text(""), output.problems_view(problems)])
    error = data.get("error")
    if error:
        parts.extend([Text(""), output.Gutter(_error_rows(error))])
        app_lines = (error.get("details") or {}).get("logs") or []
        if app_lines:
            parts.extend([Text(""), Text(render_app_output(app_lines), style=DIM)])
    return Group(*parts)


# Where Studio says the deploy came from: a Studio deploy is newer than any CLI one when it is shown
_SOURCES = {"cli": "kirak deploy", "studio": "Studio (Deploy button)"}


def _result_block(data: dict) -> str:
    lines = [f"State:    {data.get('state') or 'unknown'}"]
    source = data.get("source")
    if source:
        lines.append(f"From:     {_SOURCES.get(source, source)}")
    step = data.get("step") or ""
    if step and step not in ("done", "queued"):
        lines.append(f"Step:     {step}")
    if data.get("version") is not None:
        lines.append(f"Version:  {data['version']}")
    if data.get("url"):
        lines.append(f"URL:      {data['url']}")
    if data.get("created_at"):
        lines.append(f"Started:  {data['created_at']}")
    if data.get("finished_at"):
        lines.append(f"Finished: {data['finished_at']}")
    return "\n".join(lines)


def _problems(data: dict) -> List[Problem]:
    """Studio's validation problems and deploy warnings, to print as the other commands print theirs."""
    found = []
    for problem in data.get("problems") or []:
        severity = WARNING if problem.get("severity") == WARNING else ERROR
        found.append(Problem(severity, problem.get("code", ""), problem.get("message", ""),
                             problem.get("file", ""), problem.get("path", "")))
    for warning in data.get("warnings") or []:
        found.append(Problem(WARNING, warning.get("code", ""), warning.get("message") or warning.get("code", "")))
    return found


def _error_rows(error: dict) -> List[output.Row]:
    code = error.get("code", "")
    rows = [(output.ERROR_LABEL, error.get("message") or code, "")]
    reason = (error.get("details") or {}).get("reason", "")
    if reason:
        rows.append(("", f"Reason: {reason}", ""))
    if code:
        rows.append(("", f"Code: {code}", DIM))
    return rows


def _app_line(line: dict) -> str:
    return f"{line.get('timestamp', '')} {line.get('level', '')} {line.get('message', '')}".strip()


def render_app_output(app_lines: List[dict]) -> str:
    """A failed app's last lines, as `kirak logs` and `kirak deploy` print them."""
    return "\n".join([f"App output (last {len(app_lines)} lines):"] + [f"  {_app_line(line)}" for line in app_lines])


def _render_app_logs(data: dict) -> str:
    found = data.get("lines") or []
    if not found:
        return "No app log lines in the last day."
    return "\n".join(_app_line(line) for line in found)


# A job state in words, when its step has no row of the deploy's step list
_STATE_TEXT = {"queued": "Waiting to start", "validating": "Deploying", VALIDATED: "Deployed", "rejected": "Refused",
               "failed": "Failed"}


def _progress_text(state: str, step: str) -> str:
    """The deploy's own words for Studio's state and step (deploy/progress.py)."""
    from kirak.cli.deploy import progress

    if state in FINISHED_STATES:
        return _STATE_TEXT[state]
    if step in progress.SUB_STEPS:
        return f"{progress.ROWS['deploying']} ({progress.SUB_STEPS[step]})"
    return progress.ROWS.get(step) or _STATE_TEXT.get(state, state)


def _progress(data: dict, redactor: Redactor) -> None:
    state = data.get("state") or "unknown"
    text = _progress_text(state, data.get("step") or "")
    if state == VALIDATED:
        line = output.ok(text)
    elif state in FINISHED_STATES:
        line = output.error(text)
    else:
        line = output.hint(text)
    output.echo(line, redactor, err=True)


def logs_command(
    deploy_id: Optional[str] = typer.Option(None, "--deploy", help="Deploy job ID (the job_id `kirak deploy` printed). Default: the newest."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Wait for the deploy to finish, printing each step."),
    app: bool = typer.Option(False, "--app", help="Show the running app's recent log lines (not on an Edge instance)."),
    lines: int = typer.Option(DEFAULT_APP_LINES, "--lines", "-n", min=1, max=MAX_APP_LINES, help="With --app: how many lines."),
    instance: Optional[str] = typer.Option(
        None, "--instance",
        help="Which of the project's instances, by name or id. Needed when it has more than one.",
    ),
    as_json: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
    directory: Optional[str] = typer.Option(None, "--dir", help=output.DIR_OPTION_HELP),
) -> None:
    """Show a deployment's result, or the running app's logs with --app."""
    root = require_project_root(directory)

    if app:
        if deploy_id is not None or follow:
            raise typer.BadParameter("--app cannot be combined with --deploy or --follow.")
        facts = lambda: app_logs_facts(root, lines, instance)  # noqa: E731
        render = _render_app_logs
    elif follow:
        redactor = None if as_json else developer_redactor(root)
        on_change = (lambda data: None) if as_json else (lambda data: _progress(data, redactor))
        facts = lambda: follow_facts(root, deploy_id, on_change, instance=instance)  # noqa: E731
        render = _render_logs
    else:
        facts = lambda: logs_facts(root, deploy_id, instance)  # noqa: E731
        render = _render_logs

    output.run(
        "logs",
        as_json,
        facts,
        lambda data: render(data) if isinstance(data, dict) else str(data),
        lambda: developer_redactor(root),
    )
