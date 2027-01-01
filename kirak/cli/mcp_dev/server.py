# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Tools of the dev MCP server.

Each tool returns exactly what the matching command prints with --json (the facts
envelope: kirak_version, command, ok, data, problems), built by the same functions and
masked by the same redactor.

stdout carries the MCP protocol, so nothing may print to it: output.json_envelope() sends
library prints to stderr, and Kirak's loggers write to files and stderr only.

Tools run in a worker thread (the migration status check starts its own event loop) and,
except the ones that call Studio, one at a time: the db tools change into the project
directory, as `kirak db` does, and every other tool resolves "the current project" (and the
.env its output is masked with) from the working directory when no directory is given.
kirak_deploy, kirak_env_push, kirak_logs and kirak_login resolve their folder under the lock
and then run on that absolute path without it, so a call to Studio does not hold up the other
tools.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, Iterator, List, Optional, Sequence

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from kirak import catalog
from kirak.__version__ import __version__
from kirak.cli import output
from kirak.cli.commands.catalog import modules_facts, providers_facts
from kirak.cli.commands.db import _preview_facts, _status_facts
from kirak.cli.commands.env import env_facts
from kirak.cli.commands.fmt import _collect_targets
from kirak.cli.commands.gen import DEFAULT_LANGUAGE, types_facts
from kirak.cli.commands.info import info_facts
from kirak.cli.commands.login import DEFAULT_WAIT_SECONDS
from kirak.cli.commands.logs import DEFAULT_APP_LINES, MAX_APP_LINES, app_logs_facts, logs_facts
from kirak.cli.commands.upgrade import check_facts
from kirak.cli.commands.validate import validate_facts
from kirak.cli.deploy import hosting
from kirak.cli.mcp_dev import FEATURE_DEBUG, FEATURE_DEPLOY, FEATURE_FACTS, FEATURES, live
from kirak.cli.project import developer_redactor, require_project_root
from kirak.core.formatting import check_file, format_file
from kirak.core.problems import UsageError
from kirak.schemas import SCHEMA_NAMES, export_schema

SERVER_NAME = "kirak-dev"
BAD_ARGUMENT = "bad_argument"
CATALOG_LISTS = ("social_providers", "ai_model_providers")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
# Read only, and reaching beyond this machine (Studio, or the running app's server)
READ_ONLY_NETWORK = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                                    open_world_hint=True)

# The feature group of each tool, for `kirak dev mcp --features`. Every tool has one.
TOOL_FEATURES = {
    "kirak_project_info": FEATURE_FACTS,
    "kirak_catalog": FEATURE_FACTS,
    "kirak_schema": FEATURE_FACTS,
    "kirak_validate": FEATURE_FACTS,
    "kirak_env": FEATURE_FACTS,
    "kirak_migration_status": FEATURE_FACTS,
    "kirak_migration_preview": FEATURE_FACTS,
    "kirak_upgrade_check": FEATURE_FACTS,
    "kirak_fmt": FEATURE_FACTS,
    "kirak_sdk_types": FEATURE_FACTS,
    "kirak_recent_errors": FEATURE_DEBUG,
    "kirak_recent_requests": FEATURE_DEBUG,
    "kirak_request_trace": FEATURE_DEBUG,
    "kirak_recent_agent_runs": FEATURE_DEBUG,
    "kirak_api_docs": FEATURE_DEBUG,
    "kirak_deploy": FEATURE_DEPLOY,
    "kirak_deploy_options": FEATURE_DEPLOY,
    "kirak_claim_code": FEATURE_DEPLOY,
    "kirak_login": FEATURE_DEPLOY,
    "kirak_logout": FEATURE_DEPLOY,
    "kirak_env_push": FEATURE_DEPLOY,
    "kirak_logs": FEATURE_DEPLOY,
}

INSTRUCTIONS = (
    "Facts, checks, and deploy operations for the Kirak project in this workspace, from the "
    "Kirak version it has installed. Ask these tools instead of guessing module, provider, "
    "setting or schema names. After editing models, kirak.json or agent files, run "
    "kirak_validate and fix every error; check a draft by passing it in `drafts` before "
    "writing it. Every tool returns JSON: {kirak_version, command, ok, data, problems}; "
    "problems carry a stable `code`."
)

Directory = Annotated[
    Optional[str],
    Field(description="Project directory, or any directory inside it. Default: the workspace the server started in."),
]
Extras = Annotated[
    Optional[List[str]],
    Field(description="Pip extras of the runtime the project will run on, e.g. [\"all-payments\", \"storage\"]. "
                      "Default: what this environment has installed."),
]

Limit = Annotated[int, Field(description="How many to return (at most 200)")]
Minutes = Annotated[float, Field(description="How far back to look, in minutes")]
Instance = Annotated[Optional[str], Field(description="Which of the project's instances, by name or id (.kirak/project.json lists them). Needed when it has more than one; a stop with INSTANCE_REQUIRED lists them in data.instances.")]

_lock = threading.Lock()


@contextmanager
def _in_project(directory: Optional[str]) -> Iterator[None]:
    """The db functions resolve kirak.json, .env and migrations/ from the working directory,
    as the `kirak db` commands do after changing into the project root."""
    root = require_project_root(directory)
    previous = os.getcwd()
    os.chdir(root)
    try:
        yield
    finally:
        os.chdir(previous)


async def _respond(
    command: str, compute: Callable[[], output.Result], directory: Optional[str], exclusive: bool = True,
    redactor: Callable[[Optional[Path]], Any] = developer_redactor,
) -> str:
    start = Path(directory) if directory else None

    def run() -> str:
        text, _code = output.json_envelope(command, compute, lambda: redactor(start))
        return text

    def run_exclusive() -> str:
        with _lock:
            return run()

    return await anyio.to_thread.run_sync(run_exclusive if exclusive else run)


async def _project_root(directory: Optional[str]) -> Path:
    """The project root, resolved while no db tool has changed the working directory."""
    def resolve() -> Path:
        with _lock:
            return require_project_root(directory)

    return await anyio.to_thread.run_sync(resolve)


async def _absolute(directory: Optional[str]) -> str:
    """`directory` (default: the working directory) as an absolute path, read while no db tool has changed the
    working directory: a tool that then runs without the lock still masks with that folder's .env."""
    def resolve() -> str:
        with _lock:
            return str(Path(directory or os.getcwd()).resolve())

    return await anyio.to_thread.run_sync(resolve)


def _db(facts: Callable[[], output.Result], directory: Optional[str]) -> Callable[[], output.Result]:
    def compute() -> output.Result:
        with _in_project(directory):
            return facts()
    return compute


def _schema(name: str) -> output.Result:
    if name not in SCHEMA_NAMES:
        raise UsageError(BAD_ARGUMENT, f"Unknown schema '{name}'. Choose one of: {', '.join(SCHEMA_NAMES)}")
    return export_schema(name, __version__), []


def _selected(name: str, annotations: ToolAnnotations, features: Sequence[str], read_only: bool) -> bool:
    if name not in TOOL_FEATURES:
        raise RuntimeError(f"Dev MCP tool {name} has no feature group in TOOL_FEATURES")
    if read_only and not annotations.read_only_hint:
        return False
    return TOOL_FEATURES[name] in features


def build_server(features: Sequence[str] = FEATURES, read_only: bool = False) -> MCPServer:
    """The server with the tools of `features`; with `read_only`, only the tools that change nothing."""
    server = MCPServer(name=SERVER_NAME, version=__version__, instructions=INSTRUCTIONS)

    def tool(annotations: ToolAnnotations) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(function: Callable[..., Any]) -> Callable[..., Any]:
            if _selected(function.__name__, annotations, features, read_only):
                server.tool(annotations=annotations)(function)
            return function
        return register

    @tool(annotations=READ_ONLY)
    async def kirak_project_info(directory: Directory = None) -> str:
        """The project: Kirak version, manifest, enabled modules, models, agents, migrations and
        whether its exported schemas are current (as `kirak info --json`)."""
        return await _respond("info", lambda: info_facts(directory), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_catalog(
        module: Annotated[Optional[str], Field(description="A module for its details, e.g. payments")] = None,
        provider: Annotated[Optional[str], Field(description="A provider type of that module for its details, e.g. stripe")] = None,
        kind: Annotated[Optional[str], Field(description="Provider kind, e.g. email (notifications) or store (vector)")] = None,
        list_providers: Annotated[bool, Field(description="List the module's providers instead of its details")] = False,
        listing: Annotated[Optional[str], Field(
            description="Instead of modules: social_providers (social login backends) or ai_model_providers "
                        "(the provider:model prefixes agents use, their pip extra and API key variable)")] = None,
        extras: Extras = None,
        directory: Directory = None,
    ) -> str:
        """Kirak's modules and providers. No arguments: every module (as `kirak modules --json`).
        `module`: that module in full -- settings schema, operations with their typed params, hook
        events, provider kinds, API notes. `module` + `list_providers`: its providers. `module` + `provider`: one provider's
        settings, secrets and their environment variables, pip extra and a kirak.json example
        (as `kirak providers MODULE TYPE --json`). `listing`: the social login or AI model providers
        (those parts of `kirak catalog --json`)."""
        if listing is not None:
            return await _respond("catalog", lambda: _catalog_list(listing, extras), directory)
        if module is None:
            if provider is not None:
                return await _respond("providers", lambda: _needs_module(), directory)
            return await _respond("modules", lambda: modules_facts(None, directory, extras), directory)
        if provider is not None or list_providers or kind is not None:
            return await _respond(
                "providers", lambda: providers_facts(module, provider, kind, directory, extras), directory)
        return await _respond("modules", lambda: modules_facts(module, directory, extras), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_schema(
        name: Annotated[str, Field(description="models (a models.json), model (one file in models/), "
                                               "manifest (kirak.json) or agent (a file in agents/)")],
    ) -> str:
        """The JSON Schema of a Kirak config file, with a description, type and default for every
        key, from the installed Kirak version."""
        return await _respond("schema", lambda: _schema(name), None)

    @tool(annotations=READ_ONLY)
    async def kirak_validate(
        kind: Annotated[Optional[str], Field(description="Only check these kinds, comma-separated: "
                                                         "models, manifest, agents, mcp, integrations")] = None,
        drafts: Annotated[
            Optional[Dict[str, Any]],
            Field(description="Drafts to check instead of the project's files, by key: models (the whole "
                              "models config), model:<name>, manifest, manifest_local, agent:<name>, mcp:<name>. "
                              "Nothing is written."),
        ] = None,
        strict: Annotated[bool, Field(description="Treat models without an access block as errors")] = False,
        code: Annotated[bool, Field(description="Also check hooks, imports and custom routes in the project's "
                                                "Python files (read, never run)")] = False,
        extras: Extras = None,
        directory: Directory = None,
    ) -> str:
        """Check the project's models, kirak.json and agent files and report every problem at once,
        each with a stable code (as `kirak validate --json`). Run it after every edit; with code,
        after editing Python files too."""
        return await _respond(
            "validate", lambda: validate_facts(kind, drafts, strict, extras, None, directory, code), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_env(directory: Directory = None) -> str:
        """The environment variables the project needs given its kirak.json and agents, and whether
        each is set in the environment or .env -- names only, never values (as `kirak env --json`)."""
        return await _respond("env", lambda: env_facts(directory), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_migration_status(directory: Directory = None) -> str:
        """Migration files and whether each is applied, pending or modified (as
        `kirak db status --json`). Connects to the project's database."""
        return await _respond("db status", _db(_status_facts, directory), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_migration_preview(directory: Directory = None) -> str:
        """The MySQL and PostgreSQL SQL the next migration would contain, from the model files
        and the migration snapshot; nothing written, no database needed (as
        `kirak db makemigrations --dry-run --json`)."""
        return await _respond("db makemigrations", _db(_preview_facts, directory), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_upgrade_check(directory: Directory = None) -> str:
        """What moving the project to the installed Kirak changes: kirak.json kirak_version against
        the installed version, the upgrade steps and their file edits as diffs, the problems left
        after them, and Kirak tables not yet in migrations/; nothing written (as
        `kirak upgrade check --json`). `kirak upgrade --apply` in a terminal writes the edits."""
        return await _respond("upgrade check", lambda: check_facts(directory), directory)

    # ----- Live tools: what the project's app has been doing (monitoring store, kirak.log, /docs)

    @tool(annotations=READ_ONLY)
    async def kirak_recent_errors(limit: Limit = 10, minutes: Minutes = 60, directory: Directory = None) -> str:
        """The app's recent errors, newest first, with tracebacks and the request that failed. From
        the monitoring store; from kirak.log when monitoring is off (a warning says so)."""
        return await _respond("dev recent-errors",
                              lambda: live.recent_errors(require_project_root(directory), limit, minutes), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_recent_requests(
        limit: Limit = 20,
        minutes: Minutes = 60,
        status: Annotated[Optional[str], Field(description="\"5xx\", \"4xx\" or a code such as \"404\"")] = None,
        route: Annotated[Optional[str], Field(description="Part of the route or path, e.g. posts/create")] = None,
        slowest: Annotated[bool, Field(description="Slowest first instead of newest first")] = False,
        directory: Directory = None,
    ) -> str:
        """The app's recent requests: method, path, status, duration, user and request id (needs
        the monitoring module)."""
        return await _respond(
            "dev recent-requests",
            lambda: live.recent_requests(require_project_root(directory), limit, minutes, status, route, slowest),
            directory)

    @tool(annotations=READ_ONLY)
    async def kirak_request_trace(
        request_id: Annotated[str, Field(description="The request id, from an error, a request or the X-Request-ID header")],
        directory: Directory = None,
    ) -> str:
        """Everything about one request: the request, its steps (hooks, database, provider calls with
        timings), errors and logs. From kirak.log lines when monitoring is off."""
        return await _respond("dev request-trace",
                              lambda: live.request_trace(require_project_root(directory), request_id), directory)

    @tool(annotations=READ_ONLY)
    async def kirak_recent_agent_runs(
        limit: Limit = 10,
        minutes: Minutes = 60,
        agent: Annotated[Optional[str], Field(description="Only runs of this agent")] = None,
        directory: Directory = None,
    ) -> str:
        """Recent AI agent runs -- model, tokens, cost, status, error -- with their tool calls
        (needs the monitoring module)."""
        return await _respond("dev recent-agent-runs",
                              lambda: live.recent_agent_runs(require_project_root(directory), limit, minutes, agent),
                              directory)

    @tool(annotations=READ_ONLY_NETWORK)
    async def kirak_api_docs(
        url: Annotated[Optional[str], Field(description="The docs URL. Default: base_url + docs.path from kirak.json")] = None,
        allow_remote: Annotated[bool, Field(description="Allow a host other than localhost")] = False,
        directory: Directory = None,
    ) -> str:
        """The running app's GET /docs: its HTTP API in Markdown (models, CRUD, GraphQL, modules,
        custom routes). Needs the app running; localhost only unless allow_remote."""
        return await _respond("dev api-docs",
                              lambda: live.api_docs(require_project_root(directory), url, allow_remote), directory)

    # ----- Deploy tools

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True))
    async def kirak_deploy(
        discard_studio_changes: Annotated[bool, Field(description="Overwrite Studio UI edits when STUDIO_AHEAD conflict occurs")] = False,
        allow_data_loss: Annotated[bool, Field(
            description="Apply a migration that drops tables or columns (DATA_LOSS_BLOCKED lists them). Permanently "
                        "deletes the data in them: pass it only after the user agreed to lose that data.")] = False,
        instance: Instance = None,
        type: Annotated[Optional[str], Field(description="Where a new instance runs: edge, essential, elastic, dedicated (a dedicated server) or own-cloud (the user's own cloud). For a first deploy, or with an instance name the project does not have yet (which makes that instance). Pass it only when the user named it: without it Kirak Studio takes the one type the plan includes, or the upload waits there as a draft for the user to choose (DRAFT_WAITING).")] = None,
        size: Annotated[Optional[str], Field(description="The size of a dedicated server (type dedicated) or the instance type in the user's cloud (type own-cloud), from the options")] = None,
        cloud: Annotated[Optional[str], Field(description="The user's cloud for type own-cloud, one of the clouds the options list; the user adds its credentials in Kirak Studio")] = None,
        region: Annotated[Optional[str], Field(description="A region of the user's cloud for type own-cloud; the cloud's default when left out")] = None,
        wait: Annotated[bool, Field(description="Wait for the deploy's result (up to 15 minutes). false: return once the bundle is uploaded and the secrets pushed, with data.job_id; then call kirak_logs with that deploy_id until its state is validated, rejected or failed")] = True,
        directory: Directory = None,
    ) -> str:
        """Deploy the Kirak project to a live public endpoint (<slug>.kirak.dev).
        Validates config, builds bundle, uploads to Studio, and returns the live URL.
        If not logged in, creates a temporary unclaimed preview with a claim_url.
        A stop where the user must choose (INSTANCE_REQUIRED, DATA_LOSS_BLOCKED, STUDIO_AHEAD)
        returns data.needs: show its question and choices to the user, then call again with the chosen
        choice's params.
        DRAFT_WAITING: the code is uploaded to a draft instance and waits for the user in Kirak Studio. Give them
        data.draft_url and what data.reason says is missing (purchase, choose_type, cloud_credentials); Studio deploys it
        once they finish. Do not call again or choose a type yourself."""
        import asyncio as _asyncio
        import json as _json
        from kirak.cli.deploy.engine import execute_deploy

        root = await _project_root(directory)

        def compute() -> output.Result:
            return _asyncio.run(execute_deploy(
                root, instance=instance, discard_studio_changes=discard_studio_changes,
                allow_data_loss=allow_data_loss, instance_type=type, size=size, cloud=cloud, region=region, wait=wait,
            ))

        return await _respond("deploy", compute, str(root), exclusive=False, redactor=hosting.redactor)

    @tool(annotations=READ_ONLY_NETWORK)
    async def kirak_deploy_options(
        cloud: Annotated[Optional[str], Field(description="With it: the sizes the user's own account offers in that cloud, read with the credentials Kirak Studio holds")] = None,
        region: Annotated[Optional[str], Field(description="With cloud: the region whose sizes to read; the cloud's default when left out")] = None,
        directory: Directory = None,
    ) -> str:
        """Where the logged-in account can deploy a new instance and what each costs, as `kirak deploy
        --options` (each place with its type, availability and price). Deploys and buys nothing: show the
        prices to the user before a kirak_deploy with type; a place that must be bought is bought in Kirak
        Studio."""
        import asyncio as _asyncio
        from kirak.cli.deploy.engine import load_options

        start = await _absolute(directory)
        return await _respond("deploy", lambda: _asyncio.run(load_options(cloud, region, Path(start))), start,
                              exclusive=False, redactor=hosting.redactor)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
    async def kirak_claim_code(
        rotate: Annotated[bool, Field(description="Generate a fresh claim code and update Studio (resets 5-try lockout)")] = False,
        directory: Directory = None,
    ) -> str:
        """Retrieve the 8-character claim code (XXXX-XXXX) for the project's unclaimed preview.
        Set rotate=True to replace a leaked or locked code with a fresh one."""
        from kirak.cli.commands.deploy import claim_code_facts

        root = require_project_root(directory)
        return await _respond("deploy claim-code", lambda: claim_code_facts(root, rotate), directory)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
    async def kirak_login(
        api_key: Annotated[Optional[str], Field(description="Studio API key to authenticate immediately without browser flow")] = None,
        wait: Annotated[bool, Field(description="Finish the login an earlier call started: wait at most `timeout` "
                                                "seconds for the user's approval (as `kirak login --wait`)")] = False,
        timeout: Annotated[float, Field(description="With wait: how many seconds to wait", ge=1)] = DEFAULT_WAIT_SECONDS,
        directory: Directory = None,
    ) -> str:
        """Authenticate with Kirak Studio. With api_key: checks the key with Studio, then stores it.
        Otherwise starts a browser login (as `kirak login --no-wait`) and returns status pending with the
        verification_uri and user_code: show both to the user, then call again with wait=true until
        status is authenticated. wait=true returns pending again while the user has not approved
        (call it again); EXPIRED_TOKEN or ACCESS_DENIED mean starting over without wait."""
        from kirak.cli.auth.device_flow import STUDIO_URL
        from kirak.cli.commands.login import api_key_login_facts, login_start_facts, login_wait_facts

        start = await _absolute(directory)

        def compute() -> output.Result:
            if api_key:
                return api_key_login_facts(api_key, STUDIO_URL)
            if wait:
                return login_wait_facts(STUDIO_URL, timeout)
            return login_start_facts(STUDIO_URL)

        return await _respond("login", compute, start, exclusive=False)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True))
    async def kirak_logout(directory: Directory = None) -> str:
        """Revoke the stored Kirak Studio login and clear it from this machine."""
        from kirak.cli.commands.login import logout_facts

        return await _respond("logout", logout_facts, directory)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True))
    async def kirak_env_push(
        dry_run: Annotated[bool, Field(description="Only report which variables would be pushed; do not send")] = False,
        instance: Instance = None,
        directory: Directory = None,
    ) -> str:
        """Push declared provider secrets from .env to Studio's secure secret store."""
        from kirak.cli.commands.env_push import env_push_facts

        root = await _project_root(directory)
        return await _respond("env push", lambda: env_push_facts(root, None, dry_run, instance), str(root),
                              exclusive=False)

    @tool(annotations=READ_ONLY_NETWORK)
    async def kirak_logs(
        deploy_id: Annotated[Optional[str], Field(description="Deploy job ID (the job_id kirak_deploy returned; default: most recent)")] = None,
        app: Annotated[bool, Field(description="Return the running app's recent log lines instead (not on an Edge instance)")] = False,
        lines: Annotated[int, Field(description="With app: how many lines", ge=1, le=MAX_APP_LINES)] = DEFAULT_APP_LINES,
        instance: Instance = None,
        directory: Directory = None,
    ) -> str:
        """Fetch a deploy's result (validation problems, error, and a failed app's last log lines as
        `records`), or with app=true the running app's recent log lines, from Studio for diagnosis."""
        root = await _project_root(directory)
        if app:
            return await _respond("logs", lambda: app_logs_facts(root, lines, instance), str(root), exclusive=False)
        return await _respond("logs", lambda: logs_facts(root, deploy_id, instance), str(root), exclusive=False)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
    async def kirak_fmt(
        check: Annotated[bool, Field(description="Only check formatting; do not modify files")] = False,
        directory: Directory = None,
    ) -> str:
        """Format models.json, kirak.json and agents/*.json canonically to prevent Studio merge conflicts."""
        root = require_project_root(directory)

        def compute() -> output.Result:
            import json as _json
            targets = _collect_targets(root)
            changed = []
            unformatted = []
            for path in targets:
                try:
                    if check:
                        if not check_file(path):
                            unformatted.append(str(path.relative_to(root)))
                    else:
                        if format_file(path):
                            changed.append(str(path.relative_to(root)))
                except _json.JSONDecodeError as exc:
                    raise UsageError("invalid_json", f"{path.relative_to(root)}: {exc}")
            if check and unformatted:
                from kirak.core.problems import error as _e
                return {"unformatted": unformatted}, [_e("unformatted_files",
                                                          f"Unformatted: {', '.join(unformatted)}")]
            return {"changed": changed, "check": check}, []

        return await _respond("fmt", compute, directory)

    @tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False))
    async def kirak_sdk_types(
        check: Annotated[bool, Field(description="Only say whether the file matches the project; do not write it")] = False,
        directory: Directory = None,
    ) -> str:
        """Write the TypeScript types of the project's API to the file `sdk.types` in kirak.json names, for a
        frontend that uses the `kirak` npm package. Run it after changing models, kirak.json or routes;
        `kirak run` does it by itself. Without `sdk.types` the types are returned in data.content."""
        return await _respond("gen types", lambda: types_facts(DEFAULT_LANGUAGE, None, check, None, directory), directory)

    return server


def _catalog_list(name: str, extras: Optional[List[str]]) -> output.Result:
    if name not in CATALOG_LISTS:
        raise UsageError(BAD_ARGUMENT, f"Unknown list '{name}'. Choose one of: {', '.join(CATALOG_LISTS)}")
    return catalog.installed_catalog(extras)[name], []


def _needs_module() -> output.Result:
    raise UsageError(BAD_ARGUMENT, "`provider` needs `module`, e.g. module=payments, provider=stripe")
