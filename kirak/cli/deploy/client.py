# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import asyncio
import socket
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Optional, Union

import httpx

from kirak.cli.auth.token_store import check_studio_url, get_token, session_expired_message
from kirak.cli.deploy.constants import (  # noqa: F401 -- also read from here
    BUNDLE_TOO_LARGE, CONFLICT, DATA_LOSS_BLOCKED, DEPLOY_AHEAD, DRAFT_STATUS, JOB_NOT_FOUND, JOB_TIMEOUT, NO_PROJECT,
    NOT_ALLOWED, NOT_LOGGED_IN, POLL_FAILED, PROJECT_NOT_FOUND, RATE_LIMITED, SESSION_EXPIRED, STEP_DONE, STEP_EXTRACTING,
    STEP_PROJECT, STEP_REUSED, STEP_SECRETS, STEP_STOPPED, STEP_STUDIO, STEP_UPLOAD, STUDIO_AHEAD, STUDIO_ERROR,
    STUDIO_UNREACHABLE, STUDIO_URL, STUDIO_WARNING, VALIDATE_WARNING, WALLET_SHORT,
)
from kirak.cli.deploy.state import load_deploy_state, project_id_of

from kirak.core.problems import CommandError, Problem, warning

_UPLOAD_TIMEOUT = 120.0
_REQUEST_TIMEOUT = 30.0
# A deploy's connection stays open between polls and while a question is open; httpx's default drops it after 5 s
_KEEPALIVE_SECONDS = 60.0
_MAX_RETRIES = 3
_RETRY_ON = {502, 503, 504}
_NOT_REACHED = "Studio cannot be reached"
_UNREACHABLE = f"{_NOT_REACHED}; nothing was deployed"
# Keys of Studio's error envelope; anything else in an error answer is data for the caller
_ENVELOPE_KEYS = frozenset({"statusCode", "status", "error", "code", "message", "data"})

NOT_LOGGED_IN_MESSAGE = "Not logged in. Run `kirak login` or set KIRAK_API_KEY."


@dataclass
class BearerAuth:
    token: str


@dataclass
class ClaimTokenAuth:
    claim_token: str


@dataclass
class DeployJobResponse:
    job_id: str
    version_id: str
    status_url: str
    project_id: str
    existing_job: bool = False
    claim_token: Optional[str] = None
    claim_url: Optional[str] = None
    restricted: Optional[str] = None
    python_files: int = 0
    # A logged-in first deploy: Studio's .kirak/project.json, with the draft instance the job deploys
    project_json: Optional[str] = None
    # A new preview: when Studio removes it unless claimed
    expires_at: Optional[str] = None


@dataclass
class DraftWaiting:
    """The upload is kept on a draft instance: no job runs until the user finishes it at `draft_url`."""
    project_id: str
    instance_id: str
    draft_url: str
    reason: str = ""  # purchase, choose_type or cloud_credentials
    instance_name: str = ""
    expires_at: Optional[str] = None
    project_json: Optional[str] = None


class K1Error(CommandError):
    """Studio refused, or could not be asked: a command that lets it through reports its code, exit 1."""

    def __init__(self, code: str, message: str = "", **extra: object) -> None:
        super().__init__(code, message)
        self.extra = extra


Auth = Union[BearerAuth, ClaimTokenAuth]


def _auth_headers(auth: Optional[Union[BearerAuth, ClaimTokenAuth]]) -> dict:
    if auth is None:
        return {}
    if isinstance(auth, BearerAuth):
        return {"Authorization": f"Bearer {auth.token}"}
    return {"X-Kirak-Claim-Token": auth.claim_token}


def open_client() -> httpx.AsyncClient:
    """The one client of a deploy's requests. A login is a header of each request to Studio, never one of the
    client's: the version check follows redirects, to any host, and sends none. OSError when SSL_CERT_FILE names a
    file that is not there or holds no certificates."""
    # httpx's own defaults, which Limits(keepalive_expiry=...) alone would drop
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=_KEEPALIVE_SECONDS)
    return httpx.AsyncClient(limits=limits)


def _deploy_url(studio_url: str) -> str:
    return f"{studio_url}/api/deploy"


def _printable(value: Any) -> str:
    """Studio's text without control characters, which could drive the terminal."""
    return "".join(char for char in value if char.isprintable()) if isinstance(value, str) else ""


def _is_link(value: Any) -> bool:
    return (isinstance(value, str) and value.startswith(("https://", "http://")) and value.isprintable()
            and " " not in value)


def _parse_draft(data: dict) -> Optional[DraftWaiting]:
    """The draft answer, or None when it is not one: without its ids and its link there is nothing to finish."""
    ids = (data.get("project_id"), data.get("instance_id"))
    if data.get("status") != DRAFT_STATUS or not all(ids) or not _is_link(data.get("draft_url")):
        return None
    project_json = data.get("project_json")
    return DraftWaiting(
        project_id=str(ids[0]),
        instance_id=str(ids[1]),
        draft_url=data["draft_url"],
        reason=_printable(data.get("reason")),
        instance_name=_printable(data.get("instance_name")),
        expires_at=_printable(data.get("expires_at")) or None,
        project_json=project_json if isinstance(project_json, str) else None,
    )


def _parse_202(response_data: dict) -> Union[DeployJobResponse, DraftWaiting]:
    data = response_data.get("data", response_data)
    if not isinstance(data, dict) or not data.get("job_id"):
        draft = _parse_draft(data) if isinstance(data, dict) else None
        if draft is None:
            raise K1Error(STUDIO_ERROR, "Studio took the upload, but its answer names neither a deploy nor a draft.",
                          uploaded=True)
        return draft
    return DeployJobResponse(
        job_id=str(data["job_id"]),
        version_id="",
        status_url="",
        project_id=str(data.get("project_id", "")),
        existing_job=data.get("reused", False),
        claim_token=data.get("claim_token"),
        claim_url=data.get("claim_url"),
        restricted=data.get("restricted"),
        python_files=data.get("python_files", 0),
        project_json=data.get("project_json") if isinstance(data.get("project_json"), str) else None,
        expires_at=data.get("expires_at"),
    )


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    bundle_path: Path,
    project_id: Optional[str],
    claim_hash: Optional[str],
    allow_data_loss: bool,
    discard_studio_changes: bool,
    ancestor_proof: Optional[str],
    host: Optional[str] = None,
    size: Optional[str] = None,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
    instance_id: Optional[str] = None,
    accepts_draft: bool = False,
    built_on_bundle: Optional[str] = None,
) -> httpx.Response:
    last_exc: Optional[Exception] = None
    for attempt in range(_MAX_RETRIES):
        if attempt > 0:
            await asyncio.sleep(2 ** attempt)
        try:
            with open(bundle_path, "rb") as bundle_file:
                parts: list = [
                    ("bundle", ("bundle.tar.gz", bundle_file, "application/gzip")),
                ]
                if project_id:
                    parts.append(("project_id", (None, project_id.encode(), "text/plain")))
                if claim_hash:
                    parts.append(("claim_code_hash", (None, claim_hash.encode(), "text/plain")))
                if allow_data_loss:
                    parts.append(("allow_data_loss", (None, b"true", "text/plain")))
                if discard_studio_changes:
                    parts.append(("discard_studio_changes", (None, b"true", "text/plain")))
                if ancestor_proof:
                    parts.append(("ancestor_proof", (None, ancestor_proof.encode(), "text/plain")))
                if host:
                    parts.append(("target", (None, host.encode(), "text/plain")))
                if size:
                    parts.append(("size", (None, size.encode(), "text/plain")))
                if cloud:
                    parts.append(("cloud", (None, cloud.encode(), "text/plain")))
                if region:
                    parts.append(("region", (None, region.encode(), "text/plain")))
                if instance_id:
                    parts.append(("instance_id", (None, instance_id.encode(), "text/plain")))
                if accepts_draft:
                    parts.append(("accepts_draft", (None, b"true", "text/plain")))
                if built_on_bundle:
                    parts.append(("built_on_bundle", (None, built_on_bundle.encode(), "text/plain")))
                response = await client.post(
                    url,
                    files=parts,
                    headers=headers,
                    timeout=_UPLOAD_TIMEOUT,
                )
            if response.status_code not in _RETRY_ON or _is_studio_refusal(response):
                return response
            last_exc = K1Error(STUDIO_ERROR, f"Server returned {response.status_code}")
        except httpx.TransportError as exc:
            last_exc = exc
    cause = network_cause(last_exc) if isinstance(last_exc, httpx.TransportError) else last_exc
    raise K1Error(STUDIO_UNREACHABLE, f"{_UNREACHABLE} (upload failed {_MAX_RETRIES} times: {cause})")


def _error_chain(exc: BaseException) -> List[BaseException]:
    """exc and what it was raised from: httpx's error comes from httpcore's, from the socket's OSError."""
    chain: List[BaseException] = []
    current: Optional[BaseException] = exc
    while current is not None and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def is_certificate_error(exc: BaseException) -> bool:
    """Whether a request failed because the server's certificate could not be verified."""
    return any(isinstance(error, ssl.SSLCertVerificationError) for error in _error_chain(exc))


def network_cause(exc: BaseException) -> str:
    """Why a request reached no server, in plain words. Read from the exception types, never the OS's own text:
    "[WinError 10061] ..." means nothing to most users and is in the OS's language. OSError picks its subclass
    from errno (winerror on Windows), so the checks hold on every OS."""
    chain = _error_chain(exc)
    for error in chain:
        if isinstance(error, ssl.SSLCertVerificationError):
            detail = getattr(error, "verify_message", None)
            if detail:
                return f"its certificate could not be verified ({detail})"
            return "its certificate could not be verified"
        if isinstance(error, ssl.SSLError):
            return "a TLS error"
        if isinstance(error, socket.gaierror):
            return "the host name could not be resolved (DNS)"
        if isinstance(error, ConnectionRefusedError):
            return "the connection was refused"
        if isinstance(error, ConnectionResetError):
            return "the connection was reset"
        if isinstance(error, (TimeoutError, httpx.TimeoutException)):
            return "the connection timed out"
    return f"a network error ({type(exc).__name__})"


def _is_studio_refusal(response: httpx.Response) -> bool:
    """A 502-504 that carries Studio's own error code (e.g. STUDIO_UNAVAILABLE) is a refusal that
    a retry cannot change; a proxy's 502-504 carries none and is retried."""
    try:
        data = response.json()
    except ValueError:
        return False
    return isinstance(data, dict) and isinstance(data.get("error"), str)


def _json_object(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _raise_for_k1_error(response: httpx.Response, auth: object = None) -> None:
    data = _json_object(response)
    code = data.get("error", data.get("code"))
    if not isinstance(code, str):
        code = None
    message = str(data.get("message") or "")
    extra = data.get("data")
    if not isinstance(extra, dict):
        # An answer outside the envelope (Studio's 402 of a repriced instance) carries its data at the top
        extra = {key: value for key, value in data.items() if key not in _ENVELOPE_KEYS}

    if response.status_code == 401 and isinstance(auth, BearerAuth):
        raise K1Error(SESSION_EXPIRED, session_expired_message())
    if response.status_code == 401:
        raise K1Error(code or NOT_LOGGED_IN, message, **extra)
    if response.status_code == 402:
        raise K1Error(code or WALLET_SHORT, message, **extra)
    if response.status_code == 403:
        raise K1Error(code or NOT_ALLOWED, message, **extra)
    if response.status_code == 409:
        raise K1Error(code or CONFLICT, message, **extra)
    if response.status_code == 413:
        raise K1Error(code or BUNDLE_TOO_LARGE, message, **extra)
    if response.status_code == 429:
        # Studio also sends the wait in its error data; the header wins
        extra["retry_after"] = int(response.headers.get("Retry-After", "60"))
        minutes = max(1, -(-extra["retry_after"] // 60))
        raise K1Error(code or RATE_LIMITED, f"{message or 'Too many requests'}. Try again in {minutes} min.", **extra)
    if response.status_code >= 400:
        raise K1Error(code or STUDIO_ERROR, message or f"Studio answered HTTP {response.status_code}.", **extra)


def project_auth(root: Path, allow_claim_token: bool = True) -> "tuple[str, Auth]":
    """The project id this folder deploys to, and how to ask Studio about it: the login, or the preview's claim
    token. K1Error NO_PROJECT or NOT_LOGGED_IN when there is none."""
    project_id = project_id_of(root)
    if not project_id:
        raise K1Error(NO_PROJECT, "This folder has not deployed yet. Run `kirak deploy` first.")
    token = get_token(STUDIO_URL)
    if token:
        return project_id, BearerAuth(token)
    claim_token = (load_deploy_state(root) or {}).get("claim_token")
    if allow_claim_token and claim_token:
        return project_id, ClaimTokenAuth(claim_token)
    raise K1Error(NOT_LOGGED_IN, NOT_LOGGED_IN_MESSAGE)


def studio_request(method: str, path: str, auth: Optional[Auth], params: Optional[dict] = None,
                   body: Optional[dict] = None, studio_url: str = STUDIO_URL) -> dict:
    """One call to Studio's API (`path` from /api on), for the commands that make a single request: the answer's
    data. K1Error with Studio's code when it refuses (SESSION_EXPIRED for a refused login), STUDIO_UNREACHABLE
    when it cannot be reached."""
    check_studio_url(studio_url)
    try:
        with httpx.Client(timeout=_REQUEST_TIMEOUT) as client:
            response = client.request(method, f"{studio_url}{path}", headers=_auth_headers(auth),
                                      params=params, json=body)
    except httpx.TransportError as exc:
        raise K1Error(STUDIO_UNREACHABLE, f"{_NOT_REACHED} ({network_cause(exc)})") from exc
    if response.status_code >= 400:
        _raise_for_k1_error(response, auth)
    answer = _json_object(response)
    data = answer.get("data", answer)
    return data if isinstance(data, dict) else {}


async def upload_deploy(
    project_id: Optional[str],
    bundle_path: Path,
    claim_hash: Optional[str],
    auth: Optional[Union[BearerAuth, ClaimTokenAuth]],
    allow_data_loss: bool = False,
    discard_studio_changes: bool = False,
    ancestor_proof: Optional[str] = None,
    host: Optional[str] = None,
    size: Optional[str] = None,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
    instance_id: Optional[str] = None,
    accepts_draft: bool = False,
    built_on_bundle: Optional[str] = None,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> Union[DeployJobResponse, DraftWaiting]:
    """Upload the bundle: the job that deploys it or, only with `accepts_draft`, the draft that holds it.
    `built_on_bundle`: the hash of this folder's last upload, when that waited as a draft."""
    check_studio_url(studio_url)
    url = _deploy_url(studio_url)
    headers = _auth_headers(auth)
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        response = await _post_with_retry(
            client, url, headers, bundle_path, project_id, claim_hash,
            allow_data_loss, discard_studio_changes, ancestor_proof, host, size,
            cloud, region, instance_id, accepts_draft, built_on_bundle,
        )
        if response.status_code != 202:
            _raise_for_k1_error(response, auth)
        return _parse_202(_json_object(response))
    finally:
        if own_client:
            await client.aclose()


async def fetch_options(
    auth: BearerAuth,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
    project_id: Optional[str] = None,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """Where this account can deploy a new project and what each costs (Studio's GET /api/deploy/options). With `cloud`,
    its sizes are the ones the user's own account offers in `region`, read with the credentials Studio holds
    (`project_id`'s when given), and `sizes_region` names the region; without it they are the usual ones."""
    check_studio_url(studio_url)
    asked = {"cloud": cloud, "region": region, "project_id": project_id}
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        try:
            response = await client.get(
                f"{_deploy_url(studio_url)}/options", headers=_auth_headers(auth), timeout=_REQUEST_TIMEOUT,
                params={key: value for key, value in asked.items() if value},
            )
        except httpx.TransportError as exc:
            # Not "nothing was deployed": `kirak deploy --options` only lists, and a deploy stops before its upload
            raise K1Error(STUDIO_UNREACHABLE, f"{_NOT_REACHED} ({network_cause(exc)})") from exc
        if response.status_code != 200:
            _raise_for_k1_error(response, auth)
        return response.json().get("data", {})
    finally:
        if own_client:
            await client.aclose()


async def fetch_instances(
    project_id: str,
    auth: BearerAuth,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """The project's instances, drafts included, and the text of its .kirak/project.json (Studio's GET
    /api/deploy/projects/{id}/instances): {project_id, instances: [{id, name, target, status, url}], new_instance,
    project_json}. PROJECT_NOT_FOUND when the account cannot deploy the project."""
    check_studio_url(studio_url)
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        try:
            response = await client.get(
                f"{_deploy_url(studio_url)}/projects/{project_id}/instances", headers=_auth_headers(auth),
                timeout=_REQUEST_TIMEOUT,
            )
        except httpx.TransportError as exc:
            raise K1Error(STUDIO_UNREACHABLE, f"{_UNREACHABLE} ({network_cause(exc)})") from exc
        if response.status_code != 200:
            _raise_for_k1_error(response, auth)
        data = _json_object(response).get("data")
        return data if isinstance(data, dict) else {}
    finally:
        if own_client:
            await client.aclose()


async def fetch_job(
    job_id: str,
    auth: Auth,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """A deploy job's status (Studio's GET /api/deploy/jobs/{id}): {state, step, version, ...}. K1Error with Studio's
    code (JOB_NOT_FOUND for a job that is gone), STUDIO_UNREACHABLE when it cannot be reached."""
    check_studio_url(studio_url)
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        try:
            response = await client.get(f"{_deploy_url(studio_url)}/jobs/{job_id}", headers=_auth_headers(auth),
                                        timeout=_REQUEST_TIMEOUT)
        except httpx.TransportError as exc:
            raise K1Error(STUDIO_UNREACHABLE, f"{_UNREACHABLE} ({network_cause(exc)})") from exc
        if response.status_code != 200:
            _raise_for_k1_error(response, auth)
        answer = _json_object(response)
        data = answer.get("data", answer)
        return data if isinstance(data, dict) else {}
    finally:
        if own_client:
            await client.aclose()


async def create_draft(
    project_id: str,
    auth: BearerAuth,
    target: Optional[str],
    name: str,
    size: Optional[str] = None,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """A new instance of the project, as a draft (Studio's POST /api/deploy/projects/{id}/instances): its row,
    {id, name, target, status, ...}. Nothing is bought here, and without a `target` the user may choose it in Studio:
    the draft's first deploy then waits there (DraftWaiting)."""
    check_studio_url(studio_url)
    body = {"target": target, "name": name, "size": size, "cloud": cloud, "region": region, "accepts_draft": True}
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        try:
            response = await client.post(
                f"{_deploy_url(studio_url)}/projects/{project_id}/instances", headers=_auth_headers(auth),
                json={key: value for key, value in body.items() if value}, timeout=_REQUEST_TIMEOUT,
            )
        except httpx.TransportError as exc:
            raise K1Error(STUDIO_UNREACHABLE, f"{_UNREACHABLE} ({network_cause(exc)})") from exc
        if response.status_code != 201:
            _raise_for_k1_error(response, auth)
        data = _json_object(response).get("data")
        instance = data.get("instance") if isinstance(data, dict) else None
        if not isinstance(instance, dict) or not instance.get("id"):
            raise K1Error(STUDIO_ERROR, "Studio's answer to the new instance has no instance id; nothing was deployed")
        return instance
    finally:
        if own_client:
            await client.aclose()


async def push_env(
    project_id: str,
    variables: dict,
    auth: Auth,
    instance_id: Optional[str] = None,
    studio_url: str = STUDIO_URL,
    _client: Optional[httpx.AsyncClient] = None,
) -> "PushedSecrets":
    """POST provider secrets to Studio's secret store: the instance's own when `instance_id` is given, else the
    project's. Studio keeps a name it already has as it is, and refuses an empty or too large value."""
    check_studio_url(studio_url)
    own_client = _client is None
    client = _client or httpx.AsyncClient()
    try:
        try:
            response = await client.post(
                f"{_deploy_url(studio_url)}/env",
                json={"project_id": project_id, "variables": variables,
                      **({"instance_id": instance_id} if instance_id else {})},
                headers=_auth_headers(auth),
                timeout=_REQUEST_TIMEOUT,
            )
        except httpx.TransportError as exc:
            raise K1Error(STUDIO_UNREACHABLE, f"{_NOT_REACHED} ({network_cause(exc)})") from exc
        if response.status_code != 200:
            _raise_for_k1_error(response, auth)
        data = response.json()["data"]
        return PushedSecrets(saved=data["saved"], kept=data.get("kept", []), refused=data.get("refused", []))
    finally:
        if own_client:
            await client.aclose()


@dataclass
class PushedSecrets:
    """Studio's answer to a secrets push: every name pushed is in one list."""
    saved: List[str] = field(default_factory=list)
    kept: List[str] = field(default_factory=list)
    # {name, reason: empty | too_large, limit_bytes}
    refused: List[dict] = field(default_factory=list)


@dataclass
class DeployResult:
    project_id: str
    version_id: str
    url: str
    claim_url: Optional[str] = None
    restricted: Optional[str] = None
    python_files: int = 0
    expires_at: Optional[str] = None
    env_vars_pushed: List[str] = field(default_factory=list)
    env_vars_kept: List[str] = field(default_factory=list)
    env_vars_refused: List[dict] = field(default_factory=list)
    accepted_data_loss: List[str] = field(default_factory=list)
    # What Studio found that did not stop the deploy: its own warnings and kirak validate's
    warnings: List[Problem] = field(default_factory=list)
    # Studio attached the upload to a job it already had for the same files
    reused: bool = False
    # That job had already finished: nothing changed since the last deploy
    unchanged: bool = False
    first_deploy: bool = False
    # This run added .kirak/deploy.json to .gitignore
    gitignore_updated: bool = False
    instance_id: Optional[str] = None
    instance_name: Optional[str] = None
    # The instance Studio deployed to: {id, name, target, size, url}
    deployment: Optional[dict] = None


class K1JobError(Exception):
    def __init__(self, code: str, message: str = "", **extra: object) -> None:
        super().__init__(message or code)
        self.code = code
        self.extra = extra


_STEP_PROGRESS = {
    STEP_EXTRACTING: 0.1,
    "checking": 0.2,
    "validating": 0.35,
    "migration": 0.5,
    "keys": 0.6,
    "saving": 0.7,
    "deploying": 0.8,
}

# A first deploy to a paid target builds an image and starts a new service: minutes, not seconds.
_JOB_TIMEOUT = 900.0
_POLL_MIN = 2.0
_POLL_MAX = 5.0
_POLL_TIMEOUT = 10.0
# Polls in a row that may not reach Studio before polling gives up; the job runs on regardless
_POLL_FAILURES_MAX = 10


def _parse_deploy_result(data: dict) -> DeployResult:
    return DeployResult(
        project_id=str(data.get("project_id", "")),
        version_id=str(data.get("version", "")),
        url=data.get("url", ""),
        claim_url=data.get("claim_url"),
        restricted=data.get("restricted"),
        expires_at=data.get("expires_at"),
        env_vars_pushed=data.get("env_vars_pushed", []),
        deployment=data.get("deployment") if isinstance(data.get("deployment"), dict) else None,
        accepted_data_loss=data.get("accepted_data_loss") or [],
        warnings=_job_warnings(data),
    )


def _job_warnings(data: dict) -> List[Problem]:
    """Studio's warnings, with the names in their details after the message, then validate's."""
    found: List[Problem] = []
    for item in data.get("warnings") or []:
        if not isinstance(item, dict):
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        names = [str(n) for value in details.values() if isinstance(value, list) for n in value]
        message = str(item.get("message", ""))
        found.append(warning(str(item.get("code", STUDIO_WARNING)), f"{message}: {', '.join(names)}" if names else message))
    for item in data.get("problems") or []:
        if isinstance(item, dict):
            found.append(warning(str(item.get("code", VALIDATE_WARNING)), str(item.get("message", "")),
                                 str(item.get("file", "")), str(item.get("path", ""))))
    return found


def _raise_for_poll_refusal(response: httpx.Response, auth: object) -> None:
    """Stop polling on a non-200 that carries Studio's code (a revoked login, an unknown job); one without it
    (a proxy's 502) is a lost poll, not an answer."""
    if not _is_studio_refusal(response):
        return
    try:
        _raise_for_k1_error(response, auth)
    except K1Error as exc:
        message = str(exc)
        # A preview's job endpoint answers JOB_NOT_FOUND once the preview is gone
        if exc.code == JOB_NOT_FOUND and isinstance(auth, ClaimTokenAuth):
            message = ("The preview expired during the deploy; local files are not affected. "
                       "Run `kirak deploy` to make a new one.")
        # Not **extra: Studio's data may hold its own "message"/"code" keys
        error = K1JobError(exc.code, message)
        error.extra = exc.extra
        raise error from exc


def _connection_lost(job_id: str, cause: object) -> K1JobError:
    return K1JobError(
        POLL_FAILED,
        f"The connection to Studio was lost after the upload ({cause}). The deploy may still be running: "
        f"run `kirak logs --deploy {job_id} --follow` to see it.",
    )


async def track_progress(
    job: DeployJobResponse,
    studio_url: str = STUDIO_URL,
    auth: Optional[Union[BearerAuth, ClaimTokenAuth]] = None,
    _client: Optional[httpx.AsyncClient] = None,
    _sleep: Optional[Any] = None,
    progress_callback: Optional[Callable[[str, float], None]] = None,
    on_version: Optional[Callable[[str], None]] = None,
    on_status: Optional[Callable[[dict], None]] = None,
) -> DeployResult:
    """Poll Studio for job completion, invoking progress_callback with (step, fraction), on_status with each
    status answer (its step times and sub-step), and on_version once with the version the job saved, as soon
    as Studio reports it. A step is Studio's job
    step, STEP_REUSED, STEP_DONE, or STEP_STOPPED when it raises. A reused job that has already finished
    reports no step and returns `unchanged`."""
    if _sleep is None:
        _sleep = asyncio.sleep

    status_url = job.status_url or f"{studio_url}/api/deploy/jobs/{job.job_id}"
    headers = _auth_headers(auth) if auth else {}
    own_client = _client is None
    client = _client or httpx.AsyncClient()

    elapsed = 0.0
    # A reused job may have its answer already; Studio starts a new one about 2 s after it is queued
    interval = 0.0 if job.existing_job else _POLL_MIN
    reported: Optional[str] = None
    to_show = list(_STEP_PROGRESS)
    failures = 0
    first_answer = True

    try:
        while elapsed < _JOB_TIMEOUT:
            await _sleep(interval)
            elapsed += interval
            interval = min(max(interval * 1.5, _POLL_MIN), _POLL_MAX)

            try:
                response = await client.get(
                    status_url, headers=headers, timeout=_POLL_TIMEOUT
                )
            except httpx.TransportError as exc:
                failures += 1
                if failures >= _POLL_FAILURES_MAX:
                    raise _connection_lost(job.job_id, network_cause(exc)) from exc
                continue

            if response.status_code != 200:
                _raise_for_poll_refusal(response, auth)
                failures += 1
                if failures >= _POLL_FAILURES_MAX:
                    raise _connection_lost(job.job_id, f"HTTP {response.status_code}")
                continue
            failures = 0

            try:
                data = response.json()
            except Exception:
                continue

            payload = data.get("data", data)
            state = payload.get("state", "")
            step = payload.get("step", "")
            unchanged = job.existing_job and first_answer and state == "validated"
            if progress_callback and job.existing_job and first_answer and not unchanged:
                progress_callback(STEP_REUSED, 0.0)
            first_answer = False

            # Each step once, with the ones that began and ended between two polls
            while progress_callback and step in to_show and not unchanged:
                name = to_show.pop(0)
                progress_callback(name, _STEP_PROGRESS[name])
            if on_status and not unchanged:
                on_status(payload)

            if on_version and payload.get("version") is not None and str(payload["version"]) != reported:
                reported = str(payload["version"])
                on_version(reported)

            if state == "validated":
                if progress_callback and not unchanged:
                    progress_callback(STEP_DONE, 1.0)
                result = _parse_deploy_result(payload)
                result.unchanged = unchanged
                return result

            if state in ("rejected", "failed"):
                err = payload.get("error") or {}
                if not isinstance(err, dict):
                    err = {}
                code = err.get("code", state.upper())
                message = err.get("message", f"Deploy {state}")
                extra = err.get("details") or {}
                if not isinstance(extra, dict):
                    extra = {}
                if payload.get("version") is not None:
                    extra = {**extra, "saved_version": str(payload["version"])}
                # Not **extra: details may hold their own "message"/"code" keys
                error = K1JobError(code, message)
                error.extra = extra
                raise error

        raise K1JobError(
            JOB_TIMEOUT,
            f"Deploy did not finish within {int(_JOB_TIMEOUT)}s; Studio may still be deploying it: "
            f"run `kirak logs --deploy {job.job_id} --follow` to see it.",
        )
    except BaseException:
        # Also Ctrl+C: a live step list must end before an error, a question or the exit is printed
        if progress_callback:
            progress_callback(STEP_STOPPED, 1.0)
        raise
    finally:
        if own_client:
            await client.aclose()
