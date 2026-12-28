# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import asyncio
import shlex
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from kirak import catalog
from kirak.catalog import specs
from kirak.catalog.env import ENV_MISSING
from kirak.cli.commands.validate import validate_facts
from kirak.cli.deploy import errors, instances, machine_preview, menus, needs, placement
from kirak.cli.deploy.client import (
    DATA_LOSS_BLOCKED, DEPLOY_AHEAD, JOB_NOT_FOUND, JOB_TIMEOUT, NOT_LOGGED_IN, POLL_FAILED, PROJECT_NOT_FOUND,
    STEP_EXTRACTING, STEP_PROJECT, STEP_SECRETS, STEP_STOPPED, STEP_STUDIO, STEP_UPLOAD, STUDIO_AHEAD, STUDIO_URL,
    WALLET_SHORT, DeployResult, PushedSecrets,
)
from kirak.cli.deploy.constants import CANCELLED, CANCELLED_MESSAGE, DRAFT_STATUS
from kirak.cli.deploy.env_push import KEPT, REFUSED, describe_refused
from kirak.cli.deploy.errors import DEPLOY
from kirak.cli.deploy.state import PROJECT_JSON_INVALID, instances_in_file, warn_if_tracked, write_project_json
from kirak.cli.deploy.version_check import (
    check_studio_version, studio_upload_limit,
)
from kirak.cli import output
from kirak.cli.migration_diff import UNSAFE_CHANGE, _check_facts
from kirak.core.problems import ERROR, Problem, has_errors, error as _error, warning as _warning

DEPLOY_JSON_TRACKED = "DEPLOY_JSON_TRACKED"
NEEDS_ATTENTION = "NEEDS_ATTENTION"
PROJECT_JSON_NOT_UPDATED = "PROJECT_JSON_NOT_UPDATED"
ENV_PUSH_FAILED = "ENV_PUSH_FAILED"
ENV_PUSH_FAILED_HINT = "The deploy went on without them. Run `kirak env push` to push them again."
DEPLOY_RUNNING = "DEPLOY_RUNNING"

DATA_KEPT = "Your live app and its data are unchanged."


def follow_command(job_id: str) -> str:
    """The command that watches a deploy job the CLI no longer waits for."""
    return f"kirak logs --deploy {job_id} --follow"


def _studio_error(code: str, message: str) -> Problem:
    """A refusal about Studio or its login, as its error block."""
    return errors.refusal(code, message)


def _refused(exc: Any, context: errors.Context) -> Problem:
    """Studio's refusal `exc` (K1Error or K1JobError) as its error block."""
    return errors.refusal(exc.code, str(exc), exc.extra, context)


def _rerun(instance: Optional[str]) -> str:
    return DEPLOY + (f" --instance {shlex.quote(instance)}" if instance else "")


async def run_preflight(root: Path, client: Any) -> List[Problem]:
    """The version check and the local checks, side by side: the network on the event loop, where Ctrl+C cancels it
    at once, the local checks in a thread."""
    asking = asyncio.create_task(_version_problems(client))
    try:
        local = await asyncio.to_thread(_local_problems, root)
        return await asking + local
    finally:
        # Also when the local checks raised: nothing may use the client once the deploy closes it
        asking.cancel()
        await asyncio.gather(asking, return_exceptions=True)


async def _version_problems(client: Any) -> List[Problem]:
    problems: List[Problem] = []
    # A newer Kirak on PyPI is the CLI's update notice (kirak.cli.update_notice), not a deploy problem
    studio_problem = await check_studio_version(STUDIO_URL, client)
    if studio_problem is not None:
        problems.append(studio_problem)
    return problems


def _local_problems(root: Path) -> List[Problem]:
    problems: List[Problem] = []
    # deploy.json holds the claim token: committed, anyone with the repo can deploy as the preview
    tracked = warn_if_tracked(root)
    if tracked is not None:
        problems.append(_warning(DEPLOY_JSON_TRACKED, tracked))
    extras = catalog.required_extras(root)
    # migrations: _unmigrated reports them below, as errors
    _data, validation_problems = validate_facts(code=True, directory=str(root), extras=extras, migrations=False)
    found = [p for p in validation_problems if not _set_by_deploy(p)]
    # One block counts what stops the deploy; the problems follow it, each as kirak validate reports it
    count = sum(1 for p in found if p.severity == ERROR)
    if count:
        problems.append(errors.validation_failed(count))
    problems.extend(found)
    if not count:  # models that do not validate cannot be compared
        problems.extend(_unmigrated(root))
    return problems


def _unmigrated(root: Path) -> List[Problem]:
    """The model changes no migration covers: the target applies only the files in migrations/."""
    data, problems = _check_facts(root)
    refused = data["refused"] if data else []
    return problems + [_error(UNSAFE_CHANGE, change, "migrations/models_snapshot.json") for change in refused]


# The deploy service generates the auth keys and the scheduler's tick token (its clock sends it) for the deployed
# app; the local .env has no part in it.
_DEPLOY_SET_ENV = {v.name for m in specs.MODULES if m.name == "auth" for v in m.env_vars} | {"KIRAK_SCHEDULER_TICK_TOKEN"}


def _set_by_deploy(problem: Problem) -> bool:
    return problem.code == ENV_MISSING and problem.path in _DEPLOY_SET_ENV


def has_blocking_errors(problems: List[Problem]) -> bool:
    return has_errors(problems)


def _job_problems(exc: Any, context: errors.Context, instance: Optional[str] = None) -> List[Problem]:
    """Studio's refusal as problems: each problem it found, each table or column it would drop,
    or its message with the reason, as its error block. A job the CLI stopped watching names the command that
    follows it."""
    decoded: List[Problem] = []
    server_problems = exc.extra.get("problems")
    for p in server_problems if isinstance(server_problems, list) else []:
        if isinstance(p, dict):
            fn = _error if p.get("severity") == ERROR else _warning
            decoded.append(fn(p.get("code", exc.code), p.get("message", ""), p.get("file", ""), p.get("path", "")))
        elif isinstance(p, str):
            decoded.append(_error(exc.code, p))
    drops = exc.extra.get("drops")
    for drop in drops if isinstance(drops, list) else []:
        decoded.append(_error(exc.code, f"{exc}: it would delete {drop} and its data. "
                                        "Deploy with --allow-data-loss to accept that"))
    if exc.code == NEEDS_ATTENTION:
        return [_needs_attention(exc, instance)] + decoded
    if exc.code == errors.VALIDATION_FAILED and decoded:
        # Studio sends at most 100 problems; `total` counts them all
        total = exc.extra.get("total")
        count = total if isinstance(total, int) else sum(1 for p in decoded if p.severity == ERROR)
        return [errors.validation_failed(count)] + decoded
    if decoded:
        return decoded
    reason = exc.extra.get("reason")
    message = f"{exc} ({reason})" if reason else str(exc)
    if exc.code in (POLL_FAILED, JOB_TIMEOUT):
        return [_error(exc.code, message, next=follow_command(context.job_id))]
    return [errors.refusal(exc.code, message, exc.extra, context)]


def _needs_attention(exc: Any, instance: Optional[str]) -> Problem:
    """The instance's settings have errors or miss keys: the keys it misses, where in Studio to fix them, and the
    deploy to run once they are fixed. The errors themselves are Studio's `problems`, decoded beside this one."""
    text = str(exc)
    missing = exc.extra.get("missing")
    if isinstance(missing, list) and missing:
        text += f". Keys not set: {', '.join(str(name) for name in missing)}"
    url = exc.extra.get("settings_url")
    hint = f"Fix them in the instance's settings in Kirak Studio: {url}" if url else ""
    return _error(NEEDS_ATTENTION, text, hint=hint, next=_rerun(instance))


def _own_server(root: Path, instance_type: Optional[str], instance_id: Optional[str]) -> bool:
    """Whether the deploy went to a dedicated server or the user's own cloud, where a failed hand-off can be the
    server's (stopped, a firewall), not Kirak's."""
    if instance_type:
        target: Optional[str] = placement.studio_target(instance_type)
    else:
        target = next((row["target"] for row in instances_in_file(root) if row["id"] == instance_id), None)
    return target in (placement.TYPE_DEDICATED, placement.TARGET_BYOC)


def _cancelled(hint: str = "") -> Problem:
    return _error(CANCELLED, CANCELLED_MESSAGE, hint=hint)


def _choose_instance(rows: List[dict], wanted: Optional[str], instance_type: Optional[str], choose: bool,
                     prompter: Optional[menus.Prompter]) -> "tuple[Optional[str], Optional[str], Optional[Problem]]":
    """(the instance a redeploy goes to, the name of a new instance to make, why neither). A new instance is
    `wanted` when the project has none of that name and --type says what it is, or the menu's "New instance"
    (the menu shows when the project has more than one instance, or with --choose). Raises menus.Cancelled."""
    if wanted:
        instance_id, problem = instances.pick(rows, wanted)
        if problem is None or problem.code != instances.INSTANCE_NOT_FOUND:
            return instance_id, None, problem
        if instance_type is None:
            return None, None, instances.not_found(rows, wanted, (
                f"To make it, deploy with `--instance {shlex.quote(wanted)} --type TYPE` "
                "(`kirak deploy --options` lists the types)."))
        return None, wanted, None
    if prompter is None and choose:
        return None, None, _error(instances.INSTANCE_REQUIRED, "--choose asks in a terminal only: name the instance "
                                                               f"with --instance NAME ({instances.describe(rows)})")
    if prompter is None or (len(rows) < 2 and not choose):
        instance_id, problem = instances.pick(rows, None)
        return instance_id, None, problem
    picked = prompter.choose_instance(rows)
    if picked != menus.NEW_INSTANCE:
        return picked, None, None
    return None, prompter.name_instance(), None


async def _make_draft(root: Path, project_id: str, auth: Any, choice: placement.Choice, name: str,
                      context: errors.Context, client: Any) -> "tuple[Optional[str], List[Problem]]":
    """A new instance of the project, as a draft: (its id, problems). Its project.json is written at
    once, so a rerun after an interrupted or refused deploy finds the draft by name instead of making another."""
    from kirak.cli.deploy.client import K1Error, create_draft

    instance_type, size, cloud, region = choice
    target = placement.studio_target(instance_type) if instance_type else None
    try:
        row = await create_draft(project_id, auth, target, name, size, cloud, region, _client=client)
    except K1Error as exc:
        return None, [_refused(exc, context)]
    stale = await _refresh_project_json(root, project_id, auth, client, f"Made the instance '{name}'")
    return str(row["id"]), [stale] if stale is not None else []


def _instance_needs(rows: List[dict]) -> dict:
    """INSTANCE_REQUIRED's data.needs: each instance, by its name, or by its id when another has the same name."""
    names = [row["name"] for row in rows]
    choices = [needs.choice(instances.describe([row]),
                            {"instance": row["name"] if row["name"] and names.count(row["name"]) == 1 else row["id"]})
               for row in rows]
    return needs.needs(instances.INSTANCE_REQUIRED, "Which instance should this deploy go to?", choices)


def _agreed_to_data_loss(prompter: menus.Prompter, drops: List[str]) -> bool:
    try:
        return prompter.confirm_data_loss(drops)
    except menus.Cancelled:
        return False


def _replace_studio_changes(prompter: Optional[menus.Prompter], pull: str, pr_url: Optional[str]) -> Optional[bool]:
    """F3 in a terminal: True to overwrite Studio's changes, False to get them first (also with no one to ask), None
    when the user cancelled."""
    if prompter is None:
        return False
    try:
        return prompter.replace_studio_changes(pull, pr_url)
    except menus.Cancelled:
        return None


def _data_loss_needs(drops: List[str]) -> dict:
    what = ", ".join(str(drop) for drop in drops) or "tables or columns"
    return needs.needs(DATA_LOSS_BLOCKED, f"This deploy permanently deletes {what} and the data in them. Deploy anyway?",
                       [needs.choice("Delete that data and deploy", {"allow_data_loss": True})])


def _studio_ahead_needs(commit_sha: str, pr_url: Optional[str]) -> dict:
    """Get Studio's changes (once its commit is in the repo, git pull), or overwrite them."""
    choices = []
    if commit_sha:
        first = f"Merge the Studio PR ({pr_url}), then get" if pr_url else "Get"
        choices.append(needs.choice(f"{first} Studio's changes with git pull, and deploy again", run_first="git pull"))
    choices.append(needs.choice("Overwrite Studio's changes with this code", {"discard_studio_changes": True}))
    return needs.needs(STUDIO_AHEAD, "Studio has changes this code does not include. Get them, or overwrite them?",
                       choices)


def _forget(root: Path, deploy_state: dict, keys: "tuple[str, ...]") -> None:
    """Drop dead claim state from deploy.json, so the next run starts fresh or asks for a login."""
    from kirak.cli.deploy.state import ensure_gitignored, save_deploy_state

    for key in keys:
        deploy_state.pop(key, None)
    ensure_gitignored(root)
    save_deploy_state(root, deploy_state)
    # Claimed or expired: it no longer holds the machine's one preview (machine_preview.py)
    machine_preview.forget(root)


def _running(job: Any, project_id: Optional[str], instance_id: Optional[str], secrets: Any,
             url: Optional[str] = None) -> output.Result:
    """--no-wait: the job Studio runs after the upload, and the command that reads its state. url: the address of
    the instance deployed, when Studio's list has one (a redeploy)."""
    data: dict = {"status": "running", "job_id": job.job_id, "project_id": project_id}
    optional = {"instance_id": instance_id, "url": url, "claim_url": job.claim_url, "expires_at": job.expires_at,
                "env_vars_pushed": secrets.saved,
                "env_vars_kept": secrets.kept, "env_vars_refused": secrets.refused}
    data.update({key: value for key, value in optional.items() if value})
    return data, [_warning(DEPLOY_RUNNING, "The deploy runs in Studio; the CLI did not wait for its result.",
                           next=f"kirak logs --deploy {job.job_id} --json")]


def _instance_rows(listing: dict) -> List[dict]:
    """Studio's instance list as [{id, name, target, status, url}], ids as strings (opaque UUIDs)."""
    rows = listing.get("instances")
    if not isinstance(rows, list):
        return []
    return [{"id": str(row["id"]), "name": str(row.get("name") or ""), "target": str(row.get("target") or ""),
             "status": str(row.get("status") or ""), "url": row.get("url")}
            for row in rows if isinstance(row, dict) and row.get("id")]


def _only_instance(root: Path) -> Optional[str]:
    """A new project's instance: the draft its first deploy made, the only one in its project.json."""
    rows = instances_in_file(root)
    return rows[0]["id"] if len(rows) == 1 else None


def _project_json_fault(root: Path, text: Any, project_id: Optional[str]) -> Optional[str]:
    """Write Studio's project.json: None once written, else why not."""
    if not isinstance(text, str) or not project_id:
        return "Studio's answer has no .kirak/project.json"
    return write_project_json(root, text, project_id)


def _first_project_json(root: Path, job: Any, project_id: Optional[str]) -> Optional[Problem]:
    """Write the project.json a logged-in first deploy's 202 carries, before polling: an interrupted run then
    reruns to the same project and draft. None once written; else the error, as a rerun would make a second
    project."""
    reason = _project_json_fault(root, job.project_json, project_id)
    if reason is None:
        return None
    return _error(PROJECT_JSON_INVALID, f"{reason}. The deploy goes on in Studio (job {job.job_id}) and its result "
                                        "shows there, but this folder does not know its project: a deploy from "
                                        "here would make a second project.")


def _draft_project_json(root: Path, draft: Any, first_deploy: bool) -> List[Problem]:
    """Write the project.json a draft's answer carries, so a rerun goes to the same draft: [] once written."""
    reason = _project_json_fault(root, draft.project_json, draft.project_id)
    if reason is None:
        return []
    if first_deploy:
        return [_error(PROJECT_JSON_INVALID, f"{reason}. The upload waits in Studio, but this folder does not know its "
                                             "project: a deploy from here would make another project.")]
    return [_warning(PROJECT_JSON_NOT_UPDATED, f"Uploaded, but .kirak/project.json was not updated ({reason}); the "
                                               "next deploy updates it.")]


def _draft_result(draft: Any, secrets: Any, gitignore_updated: bool) -> "tuple[dict, Problem]":
    """The result of an upload that waits as a draft, with or without --no-wait."""
    data: dict = {"status": DRAFT_STATUS, "reason": draft.reason, "project_id": draft.project_id,
                  "instance_id": draft.instance_id, "instance_name": draft.instance_name,
                  "draft_url": draft.draft_url, "expires_at": draft.expires_at}
    optional = {"env_vars_pushed": secrets.saved, "env_vars_kept": secrets.kept, "env_vars_refused": secrets.refused,
                "gitignore_updated": gitignore_updated}
    data.update({key: value for key, value in optional.items() if value})
    expires = _expires_text(draft.expires_at) if draft.expires_at else ""
    return data, errors.draft_waiting(draft.instance_name, draft.reason, draft.draft_url, expires)


async def _refresh_project_json(root: Path, project_id: str, auth: Any, client: Any,
                                done: str = "Deployed") -> Optional[Problem]:
    """After a successful deploy, or a new instance: write Studio's project.json, which may list an instance made or
    renamed since the deploy began. None once written, else a warning: the old file is kept and the next deploy
    writes it."""
    from kirak.cli.deploy.client import K1Error, fetch_instances

    try:
        listing = await fetch_instances(project_id, auth, _client=client)
    except K1Error as exc:
        reason: Optional[str] = str(exc)
    else:
        reason = _project_json_fault(root, listing.get("project_json"), project_id)
    if reason is None:
        return None
    return _warning(PROJECT_JSON_NOT_UPDATED, f"{done}, but .kirak/project.json was not updated ({reason}); the "
                                              "next deploy updates it.")


def _instance_gone(exc: Any) -> Problem:
    """INSTANCE_NOT_FOUND at the upload: the instance was deleted after the CLI read Studio's list."""
    listed = [row for row in exc.extra.get("instances") or [] if isinstance(row, dict) and row.get("id")]
    rows = [{"id": str(row["id"]), "name": str(row.get("name") or "")} for row in listed]
    known = f" Its instances: {instances.describe(rows)}." if rows else ""
    return errors.refusal(instances.INSTANCE_NOT_FOUND, f"Nothing was deployed. {exc}.{known}")


# The upload refused before reserving anything, but Studio's text names a reserve and can read as if it was taken
NOTHING_RESERVED = "Nothing was reserved."


def _project_not_found(root: Path, project_id: str, deploy_state: dict) -> Problem:
    """A logged-in deploy to a project the account cannot deploy. When the folder still deploys its unclaimed preview
    (no project.json; deploy.json has its project id, claim link and code), the claim is what is missing. Checked
    on Studio's answer, not before it: once the preview is claimed in the browser, the same folder deploys."""
    from kirak.cli.deploy.state import PREVIEW_PROJECT_ID, load_project_state

    claim_url = deploy_state.get("claim_url")
    unclaimed = (load_project_state(root) is None and deploy_state.get(PREVIEW_PROJECT_ID) == project_id
                 and claim_url and deploy_state.get("claim_code"))
    if unclaimed:
        return errors.preview_not_claimed(str(claim_url))
    from kirak.cli.auth.token_store import get_stored_email

    return errors.project_not_found(project_id, get_stored_email(STUDIO_URL))


async def _push_secrets(root: Path, project_id: str, auth: Any, instance_id: Optional[str],
                        report: Callable[[str], None], client: Any) -> "tuple[Any, List[Problem]]":
    """Push the project's provider secrets to Studio, to the instance deployed when it is known: (Studio's
    PushedSecrets, problems). Best effort: a failure is a warning and the deploy goes on. `report` gets STEP_SECRETS
    when there are secrets to push."""
    from kirak.cli.deploy.client import K1Error, push_env
    from kirak.cli.deploy.env_push import collect_push_variables

    try:
        env_vars, _ = collect_push_variables(root)
        # Studio keeps its own of these for each instance, so the local ones would only be reported as kept
        env_vars = {name: value for name, value in env_vars.items() if name not in _DEPLOY_SET_ENV}
        if not env_vars:
            return PushedSecrets(), []
        report(STEP_SECRETS)
        return await push_env(project_id, env_vars, auth, instance_id, _client=client), []
    except Exception as exc:
        if isinstance(exc, K1Error) and exc.code == PROJECT_NOT_FOUND:
            # The upload that follows is refused the same way and says what to do
            return PushedSecrets(), []
        return PushedSecrets(), [_warning(ENV_PUSH_FAILED, f"Could not push the project's secrets to Studio ({exc}).",
                                          hint=ENV_PUSH_FAILED_HINT)]


# The result block: a label in the gutter, then rows of "Key  value" under it
_KEY_WIDTH = 15
CLAIM_CODE_COMMAND = "kirak deploy claim-code"
# Studio's warning, passed through as it comes (not a code Core reports itself)
MISSING_KEYS = "MISSING_KEYS"
MISSING_KEYS_HINT = ("Your app is live, but the parts that use these keys will fail. "
                     "Add them in Studio or run `kirak env push`.")
# Studio's warnings on a live deploy (deploy_intake/job.py, env_import.py, handoff.py), passed through as they come
UNCOMMITTED_CHANGES = "UNCOMMITTED_CHANGES"
ENV_FILE_IGNORED = "ENV_FILE_IGNORED"
ENV_FILE_UNREADABLE = "ENV_FILE_UNREADABLE"
SCHEDULER_SEED_FAILED = "SCHEDULER_SEED_FAILED"
DATA_BROWSER_NOT_CONNECTED = "DATA_BROWSER_NOT_CONNECTED"
MIGRATIONS_OUT_OF_ORDER = "MIGRATIONS_OUT_OF_ORDER"
# The consequence, which Studio's text does not name
UNCOMMITTED_MESSAGE = ("Deployed from uncommitted code: commit and push it, or teammates' next deploy stops with "
                       "DEPLOY_AHEAD and git pull cannot fix it")


def _custom_python_note(count: int) -> List[output.Row]:
    files = f"{count} file" if count == 1 else f"{count} files"
    return [(output.WARN_LABEL, f"Custom Python is off in the preview; claim it to turn it on ({files}).", ""),
            ("", "Until then, custom endpoints answer 403 INSTANCE_NOT_CLAIMED, and hooks, tools and tasks don't run.",
             "")]


def _expires_text(expires_at: str, now: Optional[datetime] = None) -> str:
    """Studio's UTC expiry as this machine's local time and the time left; as sent when it is not a time."""
    try:
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return expires_at
    minutes = int((expires - (now or datetime.now(timezone.utc))).total_seconds() // 60)
    if minutes <= 0:
        left = "expired"
    elif minutes < 60:
        left = f"in {minutes} min"
    else:
        left = f"in {minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")
    return f"{expires.astimezone():%Y-%m-%d %H:%M} ({left})"


def _row(key: str, value: str) -> output.Row:
    return ("", f"{key:<{_KEY_WIDTH}}{value}", "")


def _claim_rows(result: DeployResult, claim_code: Optional[str]) -> List[output.Row]:
    """A preview's lifetime (only when Studio sends it), claim link and claim code (only given in a
    terminal; elsewhere the command that shows it)."""
    rows = []
    if result.expires_at:
        rows.append(_row("Expires", _expires_text(result.expires_at)))
    if result.claim_url:
        rows.append(_row("Claim link", result.claim_url))
        rows.append(_row("Claim code", claim_code or CLAIM_CODE_COMMAND))
    return rows


def _unchanged_rows(result: DeployResult, claim_code: Optional[str]) -> List[output.Row]:
    """Studio answered with the finished job of the same files: nothing was deployed."""
    rows = [(output.OK_LABEL, f"Already live: version {result.version_id}. Nothing changed since the last deploy.", ""),
            _row("URL", result.url), *_claim_rows(result, claim_code)]
    if result.env_vars_pushed:
        rows.append((output.HINT_LABEL, f"Secrets saved: {', '.join(result.env_vars_pushed)}. They take effect at "
                                        "the next deploy that changes the app.", ""))
    rows.extend(_refused_rows(result))
    return rows


def _refused_rows(result: DeployResult) -> List[output.Row]:
    """Secrets Studio refused. No retry advice: kirak env push applies the same rule."""
    if not result.env_vars_refused:
        return []
    return [(output.WARN_LABEL, f"{REFUSED}: {describe_refused(result.env_vars_refused)}.", "")]


def _next_rows(result: DeployResult) -> List[output.Row]:
    """What to do after the deploy: a note when the files were already deploying, a preview's claim, a first
    deploy's files, and the .gitignore line only when this run edited it."""
    rows: List[output.Row] = []
    if result.reused:
        rows.append(("", "These files were already deploying; this is that deploy's result.", ""))
    if result.claim_url:
        rows.append(("", "Claim it to keep it: open the claim link, log in and enter the claim code. Claiming it also "
                         "logs this computer in.", ""))
    if result.first_deploy and not result.claim_url:
        rows.append(("", "Commit .kirak/project.json so teammates and CI deploy to this app.", ""))
    if result.gitignore_updated:
        rows.append(("", ".gitignore lists .kirak/deploy.json, this machine's deploy state: keep it out of git.", ""))
    return [(output.HINT_LABEL, text, "") for _, text, _ in rows]


def _logs_rows(result: DeployResult) -> List[output.Row]:
    """How to read the running app's logs: a paid instance's only (Edge answers APP_LOGS_UNSUPPORTED). The target
    is the one Studio says it deployed to."""
    target = (result.deployment or {}).get("target")
    if not target or target == placement.TYPE_EDGE:
        return []
    command = "kirak logs --app"
    if result.instance_name:
        command += f" --instance {result.instance_name}"
    return [_row("View logs", command)]


def render_deploy_result(result: DeployResult, problems: List[Problem], claim_code: Optional[str] = None) -> Any:
    """The result block of a deploy that went live, as Gutter rows; Studio's warnings follow it as problems."""
    if result.unchanged:
        return output.Gutter(_unchanged_rows(result, claim_code))
    rows: List[output.Row] = [(output.OK_LABEL, "Your app is live.", ""), _row("URL", result.url)]
    if result.instance_id:
        rows.append(_row("Instance", result.instance_name or result.instance_id))
    target = (result.deployment or {}).get("target")
    if target and not result.claim_url:
        # Without --type, Studio took it. A preview has no choice of type
        rows.append(_row("Type", placement.NAMES.get(placement.type_of(target), target.title())))
    if result.version_id:
        rows.append(_row("Version", result.version_id))
    rows.extend(_claim_rows(result, claim_code))
    if result.env_vars_pushed:
        rows.append(_row("Secrets saved", ", ".join(result.env_vars_pushed)))
    if result.accepted_data_loss:
        rows.append(_row("Data deleted", ", ".join(result.accepted_data_loss)))
    rows.extend(_logs_rows(result))
    if result.env_vars_kept:
        # A name Studio already has is normal on every redeploy, not a warning
        rows.append(("", f"{KEPT}: {', '.join(result.env_vars_kept)}", "dim"))
    rows.extend(_refused_rows(result))
    rows.extend(_next_rows(result))
    if result.restricted:
        rows.extend(_custom_python_note(result.python_files))
    return output.Gutter(rows)


def render_draft(data: dict) -> Any:
    """The secrets a waiting draft holds, on stdout; the draft itself is the DRAFT_WAITING problem."""
    result = DeployResult(project_id="", version_id="", url="", env_vars_refused=data.get("env_vars_refused", []),
                          gitignore_updated=data.get("gitignore_updated", False))
    rows: List[output.Row] = []
    if data.get("env_vars_pushed"):
        rows.append(_row("Secrets saved", ", ".join(data["env_vars_pushed"])))
    if data.get("env_vars_kept"):
        rows.append(("", f"{KEPT}: {', '.join(data['env_vars_kept'])}", "dim"))
    rows.extend(_refused_rows(result) + _next_rows(result))
    return output.Gutter(rows) if rows else ""


def build_deploy_envelope(result: DeployResult, problems: List[Problem]) -> dict:
    data: dict = {
        "project_id": result.project_id,
        "version": result.version_id,
        "url": result.url,
    }
    if result.claim_url:
        data["claim_url"] = result.claim_url
    if result.restricted:
        data["restricted"] = result.restricted
        data["python_files"] = result.python_files
    if result.expires_at:
        data["expires_at"] = result.expires_at
    if result.env_vars_pushed:
        data["env_vars_pushed"] = result.env_vars_pushed
    if result.env_vars_kept:
        data["env_vars_kept"] = result.env_vars_kept
    if result.env_vars_refused:
        data["env_vars_refused"] = result.env_vars_refused
    if result.accepted_data_loss:
        data["accepted_data_loss"] = result.accepted_data_loss
    optional = {"reused": result.reused, "unchanged": result.unchanged, "first_deploy": result.first_deploy,
                "instance_name": result.instance_name, "gitignore_updated": result.gitignore_updated,
                "deployment": result.deployment}
    data.update({key: value for key, value in optional.items() if value})
    return data


BYOC_SIZES_FIXED = "BYOC_SIZES_FIXED"
PLACEMENT_IGNORED = "PLACEMENT_IGNORED"


async def load_options(cloud: Optional[str] = None, region: Optional[str] = None,
                       start: Optional[Path] = None) -> output.Result:
    """Where the logged-in account can deploy a new project and what each costs (kirak deploy --options). With
    `cloud`, that cloud's sizes are the ones the user's own account offers in `region`, which Studio reads with the
    credentials it holds (or the usual ones, with a warning, when it cannot)."""
    from kirak.cli.auth.token_store import get_token
    from kirak.cli.deploy.client import BearerAuth, K1Error, fetch_options
    from kirak.cli.deploy.state import project_id_of
    from kirak.cli.project import find_project_root

    if region and not cloud:
        return None, [_error(placement.BAD_HOST, "--region needs --cloud")]
    token = get_token(STUDIO_URL)
    if not token:
        return None, [_error(NOT_LOGGED_IN, "Not logged in.", hint="Log in to see where you can deploy.",
                             next=errors.LOGIN_NO_WAIT)]
    root = find_project_root(start) if cloud else None
    try:
        options = await fetch_options(BearerAuth(token), cloud, region, project_id_of(root) if root else None)
    except K1Error as exc:
        return None, [_error(exc.code, str(exc))]
    asked = next((entry for entry in placement.clouds(options) if entry["cloud"] == cloud), None)
    if asked is None or asked.get("sizes_region"):  # Studio names the region of the sizes it read
        return placement.shown(options), []
    return placement.shown(options), [_warning(BYOC_SIZES_FIXED, (
        f"The sizes your {cloud} account offers could not be read with credentials saved in Kirak Studio, so the "
        "usual ones are shown"))]


_RUNNING_STATES = ("queued", "validating")


async def _settle_pending_job(root: Path, deploy_state: dict, auth: Any, parent_version: Optional[str],
                              client: Any) -> Optional[str]:
    """This deploy's parent when an earlier one from this folder was not seen through (state.PENDING_JOB): the version
    its job saved. The job is forgotten once that is known, when it ended without one, or when it is gone; it is kept
    while it runs without a version, or when Studio could not be asked."""
    from kirak.cli.deploy.client import K1Error, fetch_job
    from kirak.cli.deploy.state import PARENT_VERSION, PENDING_JOB, save_deploy_state

    try:
        job = await fetch_job(deploy_state[PENDING_JOB], auth, _client=client)
    except K1Error as exc:
        if exc.code not in (JOB_NOT_FOUND, PROJECT_NOT_FOUND):
            return parent_version  # the upload reports what is wrong with Studio or the login
        job = {}
    version = job.get("version")
    if version is None and job.get("state") in _RUNNING_STATES:
        return parent_version
    del deploy_state[PENDING_JOB]
    if version is not None:
        parent_version = deploy_state[PARENT_VERSION] = str(version)
    save_deploy_state(root, deploy_state)
    return parent_version


async def execute_deploy(
    root: Path,
    instance: Optional[str] = None,
    discard_studio_changes: bool = False,
    allow_data_loss: bool = False,
    progress_callback: Optional[Callable[[str, float], None]] = None,
    prompter: Optional[menus.Prompter] = None,
    instance_type: Optional[str] = None,
    size: Optional[str] = None,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
    choose: bool = False,
    wait: bool = True,
    on_upload: Optional[Callable[[str], None]] = None,
    on_status: Optional[Callable[[dict], None]] = None,
) -> output.Result:
    """Core deploy logic shared by CLI and MCP: preflight, bundle, upload, track, write state.

    A redeploy goes to the instance `instance` names (its id or name), or the project's only one. With several and
    none named (or with `choose`), `prompter` asks which, or for a new one; without a prompter it deploys nothing and
    returns them (INSTANCE_REQUIRED). `instance` naming an instance the project does not have, with `instance_type`,
    makes that instance as a draft and deploys to it.

    A new instance (a logged-in first deploy, or one made as above) runs where `instance_type` (and `size`, for a
    dedicated server; `cloud`, `region` and `size`, for an instance in the user's own cloud, whose credentials
    Studio holds) says. Without a type Studio takes the one the plan includes. Nothing is asked or bought
    here: when the user must choose, buy or upgrade first, the upload waits as a draft.

    A stop where the user must choose returns `data.needs` (needs.py); with a prompter, a DATA_LOSS_BLOCKED or
    STUDIO_AHEAD refusal is asked about instead. A question the user cancels is CANCELLED. Without `wait`, the deploy
    returns once the job is uploaded and the secrets pushed. An upload Studio keeps on a draft instance, for the user to
    finish there, ends as DRAFT_WAITING with its link, with or without `wait`. `on_upload(job_id)` is called once Studio
    has the job: from then on it runs whether or not this call goes on.

    `progress_callback(step, fraction)` gets the CLI's own steps (STEP_PROJECT, STEP_STUDIO before each request to
    Studio ahead of the upload, STEP_SECRETS, STEP_UPLOAD), then track_progress's. STEP_STOPPED comes before a question
    about a refusal.

    All its requests to Studio go through one client, except machine_preview's, which are synchronous.
    """
    from kirak.cli.deploy.client import open_client

    bad_type = placement.check(instance_type, size, cloud, region)
    if bad_type is not None:
        return None, [bad_type]
    try:
        client = open_client()
    except OSError as exc:
        return None, [errors.certificates_unreadable(exc)]
    async with client:
        return await _deploy(
            client, root, instance, discard_studio_changes, allow_data_loss, progress_callback, prompter,
            instance_type, size, cloud, region, choose, wait, on_upload, on_status)


async def _deploy(
    client: Any,
    root: Path,
    instance: Optional[str],
    discard_studio_changes: bool,
    allow_data_loss: bool,
    progress_callback: Optional[Callable[[str, float], None]],
    prompter: Optional[menus.Prompter],
    instance_type: Optional[str],
    size: Optional[str],
    cloud: Optional[str],
    region: Optional[str],
    choose: bool,
    wait: bool,
    on_upload: Optional[Callable[[str], None]],
    on_status: Optional[Callable[[dict], None]],
) -> output.Result:
    """execute_deploy with its client open."""
    from kirak.cli.auth.token_store import get_token
    from kirak.cli.deploy.bundler import build_bundle, discard_bundle
    from kirak.cli.deploy.claim import generate_claim_code, hash_claim_code
    from kirak.cli.deploy.client import (
        BearerAuth,
        ClaimTokenAuth,
        DraftWaiting,
        K1Error,
        K1JobError,
        STUDIO_URL,
        fetch_instances,
        track_progress,
        upload_deploy,
    )
    from kirak.cli.deploy.conflict import deploy_ahead_message, pull_command, resolve_deploy_ahead, resolve_studio_ahead
    from kirak.cli.deploy.git import get_git_metadata
    from kirak.cli.deploy.state import (
        CLAIM_KEYS, DRAFT_BUNDLE, PARENT_VERSION, PENDING_JOB, PREVIEW_PROJECT_ID,
        ensure_gitignored, load_deploy_state, project_id_of, save_deploy_state,
    )

    all_problems: List[Problem] = []

    def report(step: str) -> None:
        if progress_callback is not None:
            progress_callback(step, 0.0)

    # Step 1: Preflight (version check + validation)
    report(STEP_PROJECT)
    preflight = await run_preflight(root, client)
    all_problems.extend(preflight)
    if has_blocking_errors(preflight):
        return None, all_problems

    # Step 2: Load state
    # project.json (committed, Studio's text): the project and its instances
    # deploy.json (gitignored): parent_version, and an unclaimed preview's project id and claim state
    deploy_state = load_deploy_state(root) or {}
    project_id: Optional[str] = project_id_of(root)
    parent_version: Optional[str] = deploy_state.get(PARENT_VERSION) or None

    # Step 3: Determine auth + claim code
    # A claim of this machine's preview may have approved its login since the last run
    token = get_token(STUDIO_URL) or machine_preview.finish_claim_login(
        STUDIO_URL, on_request=lambda: report(STEP_STUDIO))
    claim_hash: Optional[str] = None
    claim_code: Optional[str] = None

    if token:
        auth: Any = BearerAuth(token)
    else:
        claim_token = deploy_state.get("claim_token")
        if claim_token:
            # Use the claim token as auth: the server validates it and decides whether
            # the project is still unclaimed and within its TTL.
            auth = ClaimTokenAuth(claim_token)
        elif project_id is not None:
            return None, all_problems + [errors.project_needs_login(project_id)]
        else:
            other = machine_preview.pending(STUDIO_URL, root, on_request=lambda: report(STEP_STUDIO))
            if other is not None:
                return None, all_problems + [errors.preview_pending(other.get("claim_url"), other.get("folder"))]
            claim_code = deploy_state.get("claim_code") or generate_claim_code()
            claim_hash = hash_claim_code(claim_code)
            auth = None
    context = errors.Context(rerun=_rerun(instance), preview=not isinstance(auth, BearerAuth))
    if deploy_state.get(PENDING_JOB) and auth is not None:
        report(STEP_STUDIO)
        parent_version = await _settle_pending_job(root, deploy_state, auth, parent_version, client)

    # Step 3a: The instance a redeploy goes to, from Studio's list (a preview has one, and no list for its token), or
    # the name of a new one
    instance_id: Optional[str] = None
    instance_url: Optional[str] = None
    new_name: Optional[str] = None
    if instance and not isinstance(auth, BearerAuth):
        return None, all_problems + [_studio_error(NOT_LOGGED_IN, "Log in with `kirak login` to choose an instance.")]
    if instance and project_id is None:
        return None, all_problems + [_error(instances.INSTANCE_NOT_FOUND, (
            f"This folder has not deployed yet, so it has no instance '{instance}'. Deploy without --instance: "
            "the first deploy makes the project's first instance."))]
    if project_id is not None and isinstance(auth, BearerAuth):
        report(STEP_STUDIO)
        try:
            listing = await fetch_instances(project_id, auth, _client=client)
        except K1Error as exc:
            if exc.code == PROJECT_NOT_FOUND:
                return None, all_problems + [_project_not_found(root, project_id, deploy_state)]
            return None, all_problems + [_refused(exc, context)]
        rows = _instance_rows(listing)
        try:
            instance_id, new_name, problem = _choose_instance(rows, instance, instance_type, choose, prompter)
        except menus.Cancelled:
            return None, all_problems + [_cancelled()]
        if problem is not None:
            data: dict = {"instances": rows}
            if problem.code == instances.INSTANCE_REQUIRED:
                data["needs"] = _instance_needs(rows)
            return data, all_problems + [problem]
        instance_url = next((row["url"] for row in rows if row["id"] == instance_id and row["url"]), None)

    # Step 3b: Where a new instance runs, as the flags say; without them Studio decides, or keeps the upload as a
    # draft for the user to choose. A deploy to an instance the project has is not sent the flags, so a redeploy can
    # never make another one
    if instance_type is not None and project_id is not None and new_name is None:
        all_problems.append(_warning(PLACEMENT_IGNORED, (
            "This deploy goes to an instance the project has; --type, --size, --cloud and --region apply only to a "
            "new instance, so they were ignored.")))
        instance_type = size = cloud = region = None
    if instance_type is not None and not isinstance(auth, BearerAuth):
        return None, all_problems + [_studio_error(NOT_LOGGED_IN, "Log in with `kirak login` to choose where to deploy.")]
    if new_name is not None:
        report(STEP_STUDIO)
        instance_id, draft_problems = await _make_draft(root, project_id, auth, (instance_type, size, cloud, region),
                                                        new_name, context, client)
        all_problems.extend(draft_problems)
        if instance_id is None:
            return None, all_problems
        where: dict = {}
    elif instance_type:
        where = {"host": placement.studio_target(instance_type), "size": size, "cloud": cloud, "region": region}
    else:
        where = {}
    if instance_id:
        where["instance_id"] = instance_id
    if isinstance(auth, BearerAuth):
        where["accepts_draft"] = True
        if deploy_state.get(DRAFT_BUNDLE):
            where["built_on_bundle"] = deploy_state[DRAFT_BUNDLE]

    # Step 4: Git metadata
    git_meta = get_git_metadata(root)

    # Step 4b: Push env (best-effort). A redeploy pushes before the upload: the job starts at once, and its keys
    # step reads the secret names Studio has. A first deploy has no project until the upload, so it pushes after it.
    # Its warning waits for the upload: "the deploy went on" is not true of a refused one, whose error says enough.
    secrets = PushedSecrets()
    early_push_problems: List[Problem] = []
    pushed_before_upload = bool(project_id) and auth is not None
    if pushed_before_upload:
        secrets, early_push_problems = await _push_secrets(root, project_id, auth, instance_id, report, client)

    # Step 5: Build bundle. .gitignore is bundled, so its edit comes first: else the next run's bundle differs.
    report(STEP_UPLOAD)
    gitignore_updated = ensure_gitignored(root)
    bundle_path, manifest, bundle_problems = build_bundle(
        root, project_id=project_id, parent_version=parent_version, git_meta=git_meta,
        max_upload_bytes=studio_upload_limit(),
    )
    all_problems.extend(bundle_problems)
    if has_blocking_errors(bundle_problems):
        discard_bundle(bundle_path)
        return None, all_problems

    # Step 6: Upload (with conflict retry); the bundle is removed once its upload is done
    try:
        job = await upload_deploy(
            project_id, bundle_path, claim_hash, auth,
            allow_data_loss=allow_data_loss,
            discard_studio_changes=discard_studio_changes,
            **where,
            _client=client,
        )
    except K1Error as exc:
        # On an owned project, another developer's deploy is a conflict this copy may have merged already
        deploy_ahead = exc.code == DEPLOY_AHEAD and not isinstance(auth, ClaimTokenAuth)
        branch = (git_meta or {}).get("branch")
        if exc.code == STUDIO_AHEAD or deploy_ahead:
            commit_sha = exc.extra.get("commit_sha", "")
            conflict = (resolve_deploy_ahead(root, commit_sha, branch) if deploy_ahead
                        else resolve_studio_ahead(root, commit_sha, exc.extra.get("pr_url")))
            if conflict.can_retry:
                try:
                    job = await upload_deploy(
                        project_id, bundle_path, claim_hash, auth,
                        allow_data_loss=allow_data_loss,
                        discard_studio_changes=discard_studio_changes,
                        **where,
                        _client=client,
                        ancestor_proof=conflict.ancestor_proof,
                    )
                except K1Error as exc2:
                    return None, all_problems + [_refused(exc2, context)]
            elif deploy_ahead:
                pull = pull_command(branch) if commit_sha else ""
                return None, all_problems + [_error(exc.code, conflict.message, next=pull)]
            else:
                pr_url = exc.extra.get("pr_url")
                report(STEP_STOPPED)  # Studio refused this upload: its row must not end `ok` at the question
                overwrite = _replace_studio_changes(prompter, pull_command(branch), pr_url)
                if overwrite is None:
                    return None, all_problems + [_cancelled()]
                if not overwrite:
                    return ({"needs": _studio_ahead_needs(commit_sha, pr_url)},
                            all_problems + [_error(exc.code, conflict.message)])
                report(STEP_UPLOAD)
                try:
                    job = await upload_deploy(
                        project_id, bundle_path, claim_hash, auth,
                        allow_data_loss=allow_data_loss,
                        discard_studio_changes=True,
                        **where,
                        _client=client,
                    )
                except K1Error as exc2:
                    return None, all_problems + [_refused(exc2, context)]
        elif exc.code == DEPLOY_AHEAD:
            # A previous deploy of this unclaimed project advanced the version counter
            # (e.g. saved the bundle but failed at the Workers handoff). Rebuild with
            # the server's current version and retry once -- no user intervention needed.
            current_version = exc.extra.get("current_version")
            if current_version is not None:
                discard_bundle(bundle_path)
                bundle_path, manifest, retry_problems = build_bundle(
                    root, project_id=project_id, parent_version=str(current_version), git_meta=git_meta,
                    max_upload_bytes=studio_upload_limit(),
                )
                if has_blocking_errors(retry_problems):
                    return None, all_problems + retry_problems
                try:
                    job = await upload_deploy(
                        project_id, bundle_path, claim_hash, auth,
                        allow_data_loss=allow_data_loss,
                        discard_studio_changes=discard_studio_changes,
                        **where,
                        _client=client,
                    )
                except K1Error as exc2:
                    return None, all_problems + [_refused(exc2, context)]
            else:
                return None, all_problems + [_error(DEPLOY_AHEAD, deploy_ahead_message(branch),
                                                    next=pull_command(branch))]
        elif exc.code == PROJECT_NOT_FOUND and isinstance(auth, ClaimTokenAuth):
            # Unclaimed project has expired (TTL passed) or was already cleaned up.
            # Clear all claim state so the next run starts fresh with a new project.
            _forget(root, deploy_state, (*CLAIM_KEYS, PARENT_VERSION, PENDING_JOB, PREVIEW_PROJECT_ID))
            return None, all_problems + [errors.preview_expired()]
        elif exc.code == NOT_LOGGED_IN and isinstance(auth, ClaimTokenAuth):
            # The token and its claim code are dead: clear them so the next run prompts for a login
            _forget(root, deploy_state, CLAIM_KEYS)
            return None, all_problems + [errors.claim_token_refused(exc.extra.get("reason", ""))]
        elif exc.code == PROJECT_NOT_FOUND and isinstance(auth, BearerAuth) and project_id:
            return None, all_problems + [_project_not_found(root, project_id, deploy_state)]
        elif exc.code == WALLET_SHORT:
            return None, all_problems + [errors.refusal(WALLET_SHORT, f"{exc} {NOTHING_RESERVED}", exc.extra, context)]
        elif exc.code == instances.INSTANCE_NOT_FOUND:
            return None, all_problems + [_instance_gone(exc)]
        elif exc.code in (errors.PAYLOAD_TOO_LARGE, errors.BUNDLE_TOO_LARGE):
            # The limit was not known here; name what to move, as the check before the upload does
            from kirak.cli.deploy.bundler import largest_parts

            largest = largest_parts(root, (manifest.get("files") or {}).keys())
            return None, all_problems + [errors.too_large(exc.code, str(exc), largest)]
        else:
            return None, all_problems + [_refused(exc, context)]
    finally:
        discard_bundle(bundle_path)
    all_problems.extend(early_push_problems)
    if isinstance(job, DraftWaiting):
        # Before the push, which can be interrupted: a rerun then finds the draft. No job runs, so none is kept
        all_problems.extend(_draft_project_json(root, job, first_deploy=project_id is None))
        deploy_state[DRAFT_BUNDLE] = manifest["bundle_hash"]
        save_deploy_state(root, deploy_state)
        if not pushed_before_upload:
            secrets, push_problems = await _push_secrets(root, job.project_id, auth, job.instance_id, report, client)
            all_problems.extend(push_problems)
        data, waiting = _draft_result(job, secrets, gitignore_updated)
        return data, all_problems + [waiting]
    if on_upload is not None:
        on_upload(job.job_id)

    # Update from 202 response
    first_deploy = project_id is None
    if job.project_id and not project_id:
        project_id = job.project_id
    if job.claim_token:
        deploy_state["claim_token"] = job.claim_token
        if auth is None:
            auth = ClaimTokenAuth(job.claim_token)
    if claim_code:
        deploy_state["claim_code"] = claim_code
    if first_deploy and claim_hash and job.claim_url and project_id:
        # The machine's one preview, and the login its claim approves
        job.claim_url = machine_preview.with_login(job.claim_url, machine_preview.start_claim_login(STUDIO_URL))
        machine_preview.remember(STUDIO_URL, project_id, root, job.claim_url, job.expires_at, job.claim_token)
    if job.claim_url:
        deploy_state["claim_url"] = job.claim_url

    # Saved before the job ends: a rerun after an interrupted or refused first deploy goes to the same project
    # (and, logged in, the same draft) instead of making another one
    if first_deploy and isinstance(auth, BearerAuth):
        unknown = _first_project_json(root, job, project_id)
        if unknown is not None:
            return None, all_problems + [unknown]
        instance_id = _only_instance(root)
    elif first_deploy and project_id:
        deploy_state[PREVIEW_PROJECT_ID] = project_id
    # Until the job reports its version: a deploy not seen through (--no-wait, Ctrl+C) leaves it for the next one
    deploy_state[PENDING_JOB] = job.job_id
    save_deploy_state(root, deploy_state)

    # Step 7: Push env of a first deploy, now that the upload made its project (see step 4b)
    if not pushed_before_upload and project_id and auth is not None:
        secrets, push_problems = await _push_secrets(root, project_id, auth, instance_id, report, client)
        all_problems.extend(push_problems)
        # Studio's job runs since the upload: the wait for its first poll is not the push's time
        report(STEP_EXTRACTING)
    if not wait:
        data, running = _running(job, project_id, instance_id, secrets, instance_url)
        return data, all_problems + running

    # Step 8: Track progress
    def _record_saved_version(version: str) -> None:
        # Kept at once: a deploy stopped now (Ctrl+C) must not leave the next bundle on the old parent
        deploy_state[PARENT_VERSION] = version
        deploy_state.pop(PENDING_JOB, None)
        save_deploy_state(root, deploy_state)

    try:
        result = await track_progress(job, auth=auth, progress_callback=progress_callback,
                                      on_version=_record_saved_version, on_status=on_status, _client=client)
    except K1JobError as exc:
        context = replace(context, job_id=job.job_id, own_server=_own_server(root, instance_type, instance_id))
        saved_version = exc.extra.get("saved_version")
        if saved_version is not None:
            deploy_state[PARENT_VERSION] = saved_version
            deploy_state.pop(PENDING_JOB, None)
            save_deploy_state(root, deploy_state)
        if isinstance(auth, ClaimTokenAuth) and exc.code == JOB_NOT_FOUND:
            # The preview expired during the deploy, as the upload's PROJECT_NOT_FOUND: start fresh next time
            _forget(root, deploy_state, (*CLAIM_KEYS, PARENT_VERSION, PENDING_JOB, PREVIEW_PROJECT_ID))
            return None, all_problems + [errors.preview_expired(during_deploy=True)]
        if isinstance(auth, ClaimTokenAuth) and exc.code == NOT_LOGGED_IN:
            _forget(root, deploy_state, CLAIM_KEYS)
            return None, all_problems + [errors.claim_token_refused(exc.extra.get("reason", ""))]
        drops = exc.extra.get("drops") or []
        if exc.code == DATA_LOSS_BLOCKED and not allow_data_loss:
            if prompter is None:
                return {"needs": _data_loss_needs(drops)}, all_problems + _job_problems(exc, context, instance)
            if not _agreed_to_data_loss(prompter, drops):
                return None, all_problems + [_cancelled(DATA_KEPT)]
            # Studio refused before saving a version, so the retry sends the same parent
            # with allow_data_loss set: Studio runs it as a new job, not the refused one. A redeploy names the
            # instance it went to, so the retry is not asked again which one.
            data, problems = await _deploy(
                client, root, instance=instance if first_deploy else (instance_id or instance),
                discard_studio_changes=discard_studio_changes,
                allow_data_loss=True, progress_callback=progress_callback, prompter=prompter,
                instance_type=instance_type if first_deploy else None, size=size if first_deploy else None,
                cloud=cloud if first_deploy else None, region=region if first_deploy else None,
                choose=False, wait=wait, on_upload=on_upload, on_status=on_status,
            )
            if first_deploy:
                # The upload made the project, so the retry runs as its redeploy: the same deploy, not a moved one
                problems = [p for p in problems if p.code != PLACEMENT_IGNORED]
            return data, problems
        # A paid app that did not start or failed its smoke test: its own last lines say why.
        logs = exc.extra.get("logs")
        return (({"logs": logs} if isinstance(logs, list) and logs else None),
                all_problems + _job_problems(exc, context, instance))

    # Studio checked the keys saved there and in the .env: its MISSING_KEYS replaces the local check, which reads
    # only this computer's
    all_problems = [p for p in all_problems if p.code != ENV_MISSING]
    # Keys the live app misses, then code no commit holds, come right under the result
    missing = [replace(p, hint=MISSING_KEYS_HINT)
               for p in result.warnings if p.code == MISSING_KEYS]
    uncommitted = [replace(p, message=UNCOMMITTED_MESSAGE) for p in result.warnings if p.code == UNCOMMITTED_CHANGES]
    all_problems[:0] = missing + uncommitted
    all_problems.extend(p for p in result.warnings if p.code not in (MISSING_KEYS, UNCOMMITTED_CHANGES))
    if job.claim_url and not result.claim_url:
        result.claim_url = job.claim_url
    if isinstance(auth, ClaimTokenAuth) and not result.claim_url:
        # A preview's redeploy shows its claim link too; Studio sends it only for a new preview
        result.claim_url = deploy_state.get("claim_url")
    if job.restricted and not result.restricted:
        result.restricted = job.restricted
        result.python_files = job.python_files

    result.env_vars_pushed = secrets.saved
    result.env_vars_kept = secrets.kept
    result.env_vars_refused = secrets.refused

    # Step 9: Persist state
    gitignore_updated = ensure_gitignored(root) or gitignore_updated

    # project.json: committed, Studio's text, read again now: a deploy may have made or renamed an instance
    if isinstance(auth, BearerAuth) and project_id:
        stale = await _refresh_project_json(root, project_id, auth, client)
        if stale is not None:
            all_problems.append(stale)

    # deploy.json: gitignored, this machine's state. A logged-in deploy succeeds only on a project the account owns:
    # a preview's claim state is dead, and its project id is in project.json now
    new_deploy_state: dict = {PARENT_VERSION: result.version_id}
    keep = () if isinstance(auth, BearerAuth) else (*CLAIM_KEYS, PREVIEW_PROJECT_ID)
    for key in keep:
        if deploy_state.get(key):
            new_deploy_state[key] = deploy_state[key]
    save_deploy_state(root, new_deploy_state)

    result.reused = job.existing_job
    result.first_deploy = first_deploy
    result.gitignore_updated = gitignore_updated
    # Where it went: project.json's name, else the instance Studio says it deployed to
    deployment = result.deployment or {}
    result.instance_id = instance_id or deployment.get("id")
    names = [row["name"] for row in instances_in_file(root) if row["id"] == result.instance_id and row["name"]]
    result.instance_name = names[0] if names else deployment.get("name")
    data = build_deploy_envelope(result, all_problems)
    if result.instance_id:
        data["instance_id"] = result.instance_id
    return data, all_problems
