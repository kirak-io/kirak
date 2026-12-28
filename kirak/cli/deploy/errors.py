# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Deploy refusals as error blocks: the one place that gives each refusal of Studio or of the deploy its
short cause (the problem's message), what to do (`hint`) and, when one command is the way on, that
command (`next`). The text renderer prints them as one block (output.py); JSON gets hint and next as
additive keys. Codes are never changed here.

A code with no entry keeps Studio's message and code; after the upload its hint says whether a version
was saved. Studio adds codes faster than Core does.

Studio owns its page routes: a block links a Studio page only when Studio sent the link (`url`,
`studio_url`), never one built here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from kirak.cli.deploy.client import (
    BUNDLE_TOO_LARGE, JOB_NOT_FOUND, NOT_ALLOWED, NOT_LOGGED_IN, PROJECT_NOT_FOUND, RATE_LIMITED, SESSION_EXPIRED,
    STUDIO_ERROR, STUDIO_UNREACHABLE, WALLET_SHORT,
)
from kirak.cli.deploy.constants import DRAFT_WAITING
from kirak.cli.deploy.instances import INSTANCE_NOT_FOUND
from kirak.core.problems import Problem, error

# Studio's `source` of a DEPLOY_IN_PROGRESS caused by the redeploy a claim queued
CLAIM_SOURCE = "claim"
# Studio's codes that get a block of their own; the CLI never raises them
STUDIO_UNAVAILABLE = "STUDIO_UNAVAILABLE"
DEPLOY_IN_PROGRESS = "DEPLOY_IN_PROGRESS"
MOVE_IN_PROGRESS = "MOVE_IN_PROGRESS"
INSTANCE_LIMIT = "INSTANCE_LIMIT"
DATABASE_QUOTA_EXCEEDED = "DATABASE_QUOTA_EXCEEDED"
PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
BYOC_CLOUD_REFUSED = "BYOC_CLOUD_REFUSED"
SERVER_GONE = "SERVER_GONE"
SERVER_UNREACHABLE = "SERVER_UNREACHABLE"
DEPLOY_FAILED = "DEPLOY_FAILED"
INTAKE_FAILED = "INTAKE_FAILED"
VALIDATION_FAILED = "VALIDATION_FAILED"
CONFIG_NOT_ALLOWED = "CONFIG_NOT_ALLOWED"
UNSUPPORTED_KIRAK_VERSION = "UNSUPPORTED_KIRAK_VERSION"
# The CLI's: a logged-in deploy of a folder whose preview is not claimed yet
PREVIEW_NOT_CLAIMED = "PREVIEW_NOT_CLAIMED"
# Another folder's preview on this machine is still unclaimed (machine_preview.py)
PREVIEW_PENDING = "PREVIEW_PENDING"

CERTIFICATES_ENV = "SSL_CERT_FILE"
DEPLOY = "kirak deploy"
LOGIN_NO_WAIT = "kirak login --no-wait"
CLAIM_CODE = "kirak deploy claim-code"
VALIDATE = "kirak validate"

# DEPLOY_FAILED's details.reason values. Mirrors Studio's own list: caused by the
# project or the account, and only for these does Studio's message name the cause. Any other reason is Kirak's.
_DEVELOPER_CAUSES = (
    "UPLOAD_FAILED", "UPLOAD_INVALID", "SMOKE_FAILED", "START_FAILED", "KEYS_INVALID", "DEPENDENCIES_FAILED",
    "MIGRATION_REFUSED", "MIGRATION_FAILED", "MIGRATION_CONFLICT", "DATA_LOSS_NOT_CONFIRMED",
    "BYOC_CREDENTIALS_MISSING", BYOC_CLOUD_REFUSED, INSTANCE_LIMIT, WALLET_SHORT,
)
_STOPPED = "STOPPED"
_APP_CAUSES = ("START_FAILED", "SMOKE_FAILED")
_EDGE_REFUSED = "UPLOAD_INVALID"
_EDGE_UNSUPPORTED = "edge_unsupported"
_UPLOAD_REFUSED = "UPLOAD_FAILED"
_KEYS_INVALID = "KEYS_INVALID"
_MIGRATION = "MIGRATION_"
_MISSING_MODULE = "ModuleNotFoundError"

_NOT_AFFECTED = "Your live app is not affected."
_AGAIN = "then run `kirak deploy` again"

# (hint, next)
Block = Tuple[str, str]


@dataclass(frozen=True)
class Context:
    """What a block needs to know about the deploy that was refused."""
    rerun: str = DEPLOY        # the deploy to run again (with its --instance)
    preview: bool = False      # deployed without a login: a claim token, or nothing yet
    job_id: str = ""           # set once Studio has the job: after the upload
    own_server: bool = False   # a dedicated server, or an instance in the user's own cloud


def refusal(code: str, message: str, extra: Optional[Dict[str, Any]] = None,
            context: Context = Context()) -> Problem:
    """Studio's (or the deploy's) refusal `code` as an error block."""
    explain = _BLOCKS.get(code, _unknown)
    hint, next_command = explain(extra or {}, context)
    return error(code, message, hint=hint, next=next_command)


def _api_key_set() -> bool:
    from kirak.cli.auth.token_store import API_KEY_ENV

    return bool(os.environ.get(API_KEY_ENV))


def _link(extra: Dict[str, Any]) -> str:
    """Studio's page for the refusal, when it sent one."""
    url = extra.get("url") or extra.get("studio_url")
    return f" ({url})" if isinstance(url, str) and url else ""


def _unreachable(extra: Dict[str, Any], context: Context) -> Block:
    return f"{_NOT_AFFECTED} Check the connection, {_AGAIN}.", context.rerun


def _unavailable(extra: Dict[str, Any], context: Context) -> Block:
    if context.preview:
        # A self-hosted or test Studio that takes no deploy without a login
        return f"This Kirak Studio takes deploys only from an account: log in, {_AGAIN}.", LOGIN_NO_WAIT
    return f"Nothing was deployed. {_NOT_AFFECTED} Run `kirak deploy` again later.", context.rerun


def _no_code(extra: Dict[str, Any], context: Context) -> Block:
    if extra.get("uploaded"):
        return "Check the project in Kirak Studio before you deploy again.", ""
    return f"Nothing was deployed. {_NOT_AFFECTED} Run `kirak deploy` again later.", context.rerun


def _login(extra: Dict[str, Any], context: Context) -> Block:
    if _api_key_set():
        # A new login would not replace the key; the message says to set a valid one
        return "", ""
    hint = f"Log in, {_AGAIN}."
    if context.job_id:
        hint += f" The deploy may still finish: `kirak logs --deploy {context.job_id}`"
    return hint, LOGIN_NO_WAIT


def _rate_limited(extra: Dict[str, Any], context: Context) -> Block:
    if not context.preview:
        return "", ""
    # Only deploys without a login are limited; shared CI runners and office networks reach it
    return ("Previews made without a login are limited per network; a logged-in deploy has no such "
            "limit.", LOGIN_NO_WAIT)


def _in_progress(extra: Dict[str, Any], context: Context) -> Block:
    if extra.get("source") == CLAIM_SOURCE:
        # The redeploy a claim queued is no deploy kirak logs can show
        return "Deploy again in a minute or two, once the redeploy that follows the claim has finished.", ""
    job_id = extra.get("job_id")
    follow = f"kirak logs --deploy {job_id} --follow" if job_id else "kirak logs --follow"
    return f"To check its progress, run `{follow}`; deploy again once it has finished.", follow


def _moving(extra: Dict[str, Any], context: Context) -> Block:
    # Studio's message already says to deploy again after the move
    return f"A move can take some minutes; the instance's page in Kirak Studio{_link(extra)} shows it.", ""


def _wallet_short(extra: Dict[str, Any], context: Context) -> Block:
    return f"Top up the wallet in Kirak Studio{_link(extra)}, {_AGAIN}.", ""


def _instance_limit(extra: Dict[str, Any], context: Context) -> Block:
    return f"Upgrade the plan or free an instance in Kirak Studio{_link(extra)}, {_AGAIN}.", ""


def _instance_gone(extra: Dict[str, Any], context: Context) -> Block:
    return "Deploy to one of them: `kirak deploy --instance NAME`.", ""


def _database_full(extra: Dict[str, Any], context: Context) -> Block:
    return f"Free space in the database, or upgrade the plan in Kirak Studio{_link(extra)}.", ""


_MB = 1024 * 1024
_TOO_LARGE_HINT = "Move or delete large files, then deploy again. Only the files Kirak bundles count, compressed."


def megabytes(size: int) -> str:
    return f"{size / _MB:.1f} MB"


def _too_large(extra: Dict[str, Any], context: Context) -> Block:
    return _TOO_LARGE_HINT, ""


def too_large(code: str, message: str, largest: List[Tuple[str, int]]) -> Problem:
    """BUNDLE_TOO_LARGE (the CLI's check before the upload) or Studio's PAYLOAD_TOO_LARGE, naming the largest
    bundled files and folders (`largest`: (name, uncompressed size), largest first)."""
    listed = ", ".join(f"{name} {megabytes(size)}" for name, size in largest)
    hint = f"{_TOO_LARGE_HINT} Largest bundled: {listed}." if listed else _TOO_LARGE_HINT
    return error(code, message, hint=hint)


def _cloud_refused(extra: Dict[str, Any], context: Context) -> Block:
    return f"Check the cloud's credentials in Kirak Studio{_link(extra)}, {_AGAIN}.", ""


def _server(extra: Dict[str, Any], context: Context) -> Block:
    return f"Check the server on the instance's page in Kirak Studio{_link(extra)}, {_AGAIN}.", ""


def _not_allowed(extra: Dict[str, Any], context: Context) -> Block:
    return "Ask the project's owner for developer access, or log in with an account that has it.", ""


def _config_not_allowed(extra: Dict[str, Any], context: Context) -> Block:
    if extra.get("reason") == _EDGE_UNSUPPORTED:
        # Refused before a version was saved; the message names what Edge cannot run and the two ways on,
        # so the hint adds only where to upgrade
        return f"Upgrade the plan in Kirak Studio{_link(extra)}, {_AGAIN}.", ""
    storage = extra.get("instances")
    if not isinstance(storage, list) or not storage:
        return _unknown(extra, context)
    # A local storage instance on an instance with no disk of its own
    names = ", ".join(str(name) for name in storage)
    return (f"Storage instances: {names}. Use a cloud storage provider (R2, S3, ...) in kirak.json "
            "storage.providers.", "")


def _joined(*sentences: str) -> str:
    return " ".join(sentence for sentence in sentences if sentence)


def _saved(extra: Dict[str, Any]) -> str:
    version = extra.get("saved_version")
    return f"Version {version} is saved but is not live." if version is not None else ""


def _app_failed(extra: Dict[str, Any]) -> str:
    """The app did not start or failed its smoke test; its last lines say why."""
    logs = extra.get("logs")
    lines = [str(line.get("message", "")) for line in logs if isinstance(line, dict)] if isinstance(logs, list) else []
    if any(_MISSING_MODULE in line for line in lines):
        return f"The app cannot import a module: add it to the project's dependencies, {_AGAIN}."
    return f"Its output says why: fix that, {_AGAIN}."


def _developer_cause(reason: str) -> Block:
    """A cause in the project or the account that Studio's message names."""
    hint = f"Studio's message names the cause: fix it, {_AGAIN}."
    if reason.startswith(_MIGRATION):
        return hint, "kirak db status --deployed"
    if reason == _KEYS_INVALID:
        return hint, "kirak env"
    return hint, ""


def _deploy_failed(extra: Dict[str, Any], context: Context) -> Block:
    reason = extra.get("reason")
    saved = _saved(extra)
    if reason == _STOPPED:
        return _joined(saved, "The deploy was interrupted by Studio: run `kirak deploy` again."), context.rerun
    if reason == WALLET_SHORT:
        return (f"The plan or the wallet changed since the instance was bought. Top up the wallet in Kirak "
                f"Studio{_link(extra)}, {_AGAIN}.", "")
    if reason == INSTANCE_LIMIT:
        return _instance_limit(extra, context)
    if reason == _EDGE_REFUSED:
        return "Change what Studio names, or deploy to an instance type that can run it.", ""
    if reason == _UPLOAD_REFUSED:
        # Edge refuses a broken app and a broken Kirak runtime with the same code
        return (f"If Studio's message names something in your code or kirak.json, fix it, {_AGAIN}. If not, the "
                "problem may be Kirak's: deploy again later.", "")
    if reason == BYOC_CLOUD_REFUSED:
        return _cloud_refused(extra, context)
    if reason in _APP_CAUSES or extra.get("logs"):
        return _app_failed(extra), ""
    if reason in _DEVELOPER_CAUSES:
        return _developer_cause(str(reason))
    if context.own_server:
        return ("Kirak could not finish the deploy on your server: check it on the instance's page in Kirak "
                f"Studio (stopped, or a firewall), {_AGAIN}.", "")
    return _joined("This is a problem on Kirak's side, not in your project.", saved,
                   "Run `kirak deploy` again later."), context.rerun


def _intake_failed(extra: Dict[str, Any], context: Context) -> Block:
    if extra.get("reason") == _STOPPED:
        stopped = "The deploy was interrupted by Studio before a version was saved: run `kirak deploy` again."
        return stopped, context.rerun
    return "Studio could not process this deploy: run `kirak deploy` again.", context.rerun


def _validation_failed(extra: Dict[str, Any], context: Context) -> Block:
    """G1, when Studio sent no problem list: each problem it sends is reported as a problem of its own."""
    return f"Fix what `kirak validate` reports, {_AGAIN}.", VALIDATE


def _unsupported_version(extra: Dict[str, Any], context: Context) -> Block:
    return ("Install the Kirak version Studio deploys (`kirak deploy` names it before it uploads), e.g. "
            f"`pip install kirak==X`, {_AGAIN}.", "")


def _unknown(extra: Dict[str, Any], context: Context) -> Block:
    if not context.job_id:
        return "", ""
    return _saved(extra) or f"No version was saved. {_NOT_AFFECTED}", ""


_BLOCKS: Dict[str, Callable[[Dict[str, Any], Context], Block]] = {
    STUDIO_UNREACHABLE: _unreachable,
    STUDIO_UNAVAILABLE: _unavailable,
    STUDIO_ERROR: _no_code,
    NOT_LOGGED_IN: _login,
    SESSION_EXPIRED: _login,
    RATE_LIMITED: _rate_limited,
    DEPLOY_IN_PROGRESS: _in_progress,
    MOVE_IN_PROGRESS: _moving,
    WALLET_SHORT: _wallet_short,
    INSTANCE_LIMIT: _instance_limit,
    INSTANCE_NOT_FOUND: _instance_gone,
    DATABASE_QUOTA_EXCEEDED: _database_full,
    BUNDLE_TOO_LARGE: _too_large,
    PAYLOAD_TOO_LARGE: _too_large,
    BYOC_CLOUD_REFUSED: _cloud_refused,
    SERVER_GONE: _server,
    SERVER_UNREACHABLE: _server,
    NOT_ALLOWED: _not_allowed,
    CONFIG_NOT_ALLOWED: _config_not_allowed,
    DEPLOY_FAILED: _deploy_failed,
    INTAKE_FAILED: _intake_failed,
    VALIDATION_FAILED: _validation_failed,
    UNSUPPORTED_KIRAK_VERSION: _unsupported_version,
}


def certificates_unreadable(exc: OSError) -> Problem:
    """No request can be made: the file of SSL_CERT_FILE is not there or holds no certificates."""
    path = os.environ.get(CERTIFICATES_ENV)
    cause = f"{CERTIFICATES_ENV} names {path}, which is not a readable certificate file" if path else str(exc)
    return error(STUDIO_UNREACHABLE, f"Kirak Studio cannot be reached: {cause}.",
                 hint=f"Nothing was deployed. Set {CERTIFICATES_ENV} to a certificate file (PEM) or unset it, {_AGAIN}.",
                 next=DEPLOY)


_DRAFT_STEPS = {
    "purchase": "Buy the instance in Kirak Studio",
    "choose_type": "Choose where it runs in Kirak Studio",
    "cloud_credentials": "Add your cloud's credentials in Kirak Studio",
}


def draft_waiting(name: str, reason: str, url: str, expires: str) -> Problem:
    """The upload waits on a draft instance for what only the user can do in Studio. `expires`: when Studio deletes
    the draft, "" when it did not say. No `next`: no command goes on from here."""
    draft = f"the draft instance '{name}'" if name else "a draft instance"
    lines = [f"{_DRAFT_STEPS.get(reason, 'Finish it in Kirak Studio')}: {url}",
             "Studio deploys it when you finish and emails you once it is live."]
    if expires:
        lines.append(f"It is deleted {expires} unless finished.")
    return error(DRAFT_WAITING, f"Uploaded to {draft}: it waits for you in Kirak Studio.", hint="\n".join(lines))


def validation_failed(count: int) -> Problem:
    """The block that counts the configuration problems kirak validate found, before the deploy (preflight) or
    in Studio's job (`total`). The problems follow it, each a problem of its own."""
    noun = "problem" if count == 1 else "problems"
    return error(VALIDATION_FAILED, f"Your project has {count} {noun} to fix before it can be deployed.",
                 hint="To check again without deploying, run `kirak validate`.", next=VALIDATE)


def preview_expired(during_deploy: bool = False) -> Problem:
    """The preview's time ran out (Studio's PROJECT_NOT_FOUND, `reason` expired or unknown, or JOB_NOT_FOUND
    while polling). Its claim state is cleared, so the next deploy makes a new one."""
    code = JOB_NOT_FOUND if during_deploy else PROJECT_NOT_FOUND
    when = " during the deploy" if during_deploy else ""
    return error(code, f"Your preview expired{when}; local files are not affected.",
                 hint="Run `kirak deploy` to make a new one (`kirak login` first to keep it).", next=DEPLOY)


# Studio's reason for the claim token of a preview that has been claimed
CLAIMED = "claimed"


def claim_token_refused(reason: str = "") -> Problem:
    """The preview was claimed (Studio's reason `claimed`), or the token is not the project's (a copied
    folder): Studio does not say which preview that is, so neither does the text."""
    next_step = "" if _api_key_set() else LOGIN_NO_WAIT
    if reason == CLAIMED:
        hint = "" if _api_key_set() else f"Log in with the account that claimed it, {_AGAIN}."
        return error(NOT_LOGGED_IN, "This preview has been claimed into an account.", hint=hint, next=next_step)
    hint = "" if _api_key_set() else f"Log in with `kirak login`, {_AGAIN}."
    return error(NOT_LOGGED_IN, "The claim token is not valid for this project: it may be another project's (a copied "
                                "folder).", hint=hint, next=next_step)


def project_needs_login(project_id: str) -> Problem:
    """No login and no claim token, but the folder names a project (a committed project.json, or a preview whose
    claim token is gone): only an account can deploy it, and a new preview of it is not possible."""
    return error(NOT_LOGGED_IN, f"This folder deploys to project {project_id}, and this computer is not logged in.",
                 hint=f"Log in with an account that can deploy it (`kirak login`), {_AGAIN}.", next=LOGIN_NO_WAIT)


def preview_pending(claim_url: Optional[str], folder: Optional[str]) -> Problem:
    """One unclaimed preview per machine: a deploy without a login from another folder waits for its claim. Claiming
    it logs this machine in, and a logged-in deploy is not limited."""
    where = f" (from {folder})" if folder else ""
    link = f" at {claim_url}" if claim_url else ""
    return error(PREVIEW_PENDING, f"This computer already has an unclaimed preview{where}. Claim it first.",
                 hint=f"Claim it{link} with the code from `kirak deploy claim-code` in that folder, {_AGAIN}. "
                      "Claiming it logs this computer in.",
                 next=LOGIN_NO_WAIT)


def preview_not_claimed(claim_url: str) -> Problem:
    """Logged in, the folder still deploys its unclaimed preview, which the account does not own yet. The claim is
    made in the browser; it needs a free instance in the plan."""
    return error(PREVIEW_NOT_CLAIMED, "This folder's preview is not claimed into your account yet, so a logged-in "
                                      "deploy cannot update it.",
                 hint=f"Claim it at {claim_url} with the code from `kirak deploy claim-code`, {_AGAIN}. When your plan "
                      "has no room for it, the claim page offers an extra instance, an upgrade, or cancel.",
                 next=CLAIM_CODE)


def project_not_found(project_id: str, email: Optional[str] = None) -> Problem:
    """A logged-in deploy to a project that is gone or that the account cannot deploy: Studio answers both alike
    on purpose, so the text covers both. project.json is committed and shared, so it is never cleared here. `email`:
    the logged-in account, when Studio named it at login."""
    from kirak.cli.auth.token_store import API_KEY_ENV

    if _api_key_set():
        who = f"the account of {API_KEY_ENV}"
        account = (f"{API_KEY_ENV} is set, so its account is used: set the key of an account that can deploy it, or "
                   "unset it and log in with one (`kirak login`)")
    else:
        who = email or "this account"
        account = "Log in with an account that can deploy it (`kirak login`)"
    return error(PROJECT_NOT_FOUND,
                 f"This folder deploys to project {project_id}, which does not exist or {who} cannot deploy to.",
                 hint=f"{account}, ask the project's owner for developer access, or remove .kirak/project.json to "
                      "deploy it as a new project.",
                 next="" if _api_key_set() else LOGIN_NO_WAIT)
