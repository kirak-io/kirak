# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
GET /docs: the running app's HTTP API as one Markdown document, written for AI agents.

Conventions are stated once. CRUD is one set of endpoints plus the list of models they work
on; each model then gets a compact block (fields, access, its own rate limits). GraphQL,
whose schema cannot be introspected, gets its own section. Modules and custom endpoints
follow. Everything comes from the ApiSurface and the catalog specs; syntax constants are
imported from the code that parses it, so the document cannot drift from the parser.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlencode

from kirak.catalog.assemble import find_operation, operation_providers
from kirak.catalog.specs import MODULES_BY_NAME, resources
from kirak.catalog.specs.core import CORE_ERROR_CODES
from kirak.catalog.types import ErrorCodeSpec, ResourceSpec
from kirak.core.access import AccessPolicyEngine
from kirak.core.operations.graphql import _AGG_FUNCS, _MUTATION_PREFIXES, _OPERATOR_MAP
from kirak.core.utils.query_builder import FILTER_OPERATORS
from kirak.docs.surface import READ_OPERATIONS, ApiSurface, Endpoint, FieldInfo, McpServerInfo, ModelInfo, rule_for_role
from kirak.docs.surface import manifest_value as _manifest_path

CONTENT_TYPE = "text/markdown"

# What each CRUD operation takes. Paths and methods come from the mounted routes.
# A read sent as POST: the same options, the filters under "where".
_CRUD_BODY_INPUT = 'body `{"where": {...}, <options>}`, for filters a query string cannot carry'
_CRUD_INPUT = {
    "fetch": "query string: filters, `limit`, `page` or `offset`, `order_by`, `order`, `select`",
    "search": "query string: `search`, then as fetch",
    "count": "query string: filters; `group_by=<field>`",
    "exists": "query string: filters",
    "create": 'body `{"data": {...}}`, or `{"data": [...]}` for a bulk insert',
    "update": 'body `{"where": {...}, "data": {...}}`, or `{"data": [{"id": ..., ...}]}` for a bulk update',
    "upsert": 'body `{"where": {...}, "data": {...}}`; `where` is the primary key, one unique field or one unique index',
    "delete": "query string: filters (`id__in=1,2,3` runs in chunks); soft delete",
    "destroy": "query string: filters (`id__in=1,2,3` runs in chunks); permanent",
    "restore": 'body `{"where": {...}}`, optional `"data": {...}`',
}

# What each CRUD operation returns in `data`, as kirak/core/operations/* builds it.
_CRUD_RETURNS = {
    "fetch": "array of records",
    "search": "array of records",
    "count": "`{count}`; with `group_by`, `{<value>: <count>, ...}`",
    "exists": "`{exists}`",
    "create": "`{id}`; bulk: `{inserted_count, inserted_ids, failed_count, failed_records, total_attempted}`",
    "update": "`{updated_count, id}`, `id` a list unless exactly one record changed; "
              "bulk: `{updated_count, updated_ids, failed_count, failed_records, total_attempted}`",
    "upsert": "`{id}`",
    "delete": "`{deleted_count}`, plus `total_attempted` with `id__in`",
    "destroy": "`{deleted_count}`, plus `total_attempted` with `id__in`",
    "restore": "`{restored_count}`",
}

_GRAPHQL_MUTATION_ARGS = {
    "create": "input",
    "update": "where, input",
    "upsert": "where, input",
    "delete": "ids or where",
    "destroy": "ids or where",
    "restore": "where, input",
}

# admin_router.py is core, not a module with a spec.
_ADMIN_SUMMARY = "Rate-limit inspection and reset. Every route needs an admin or system caller."
_CORE_SYSTEM_OWNERS = ("admin",)
_SAMPLE_VALUES = {
    "integer": 1, "float": 1.5, "decimal": 9.99, "boolean": True, "json": {}, "multiselect": [],
    "email": "user@example.com", "date": "2026-01-31", "datetime": "2026-01-31T12:00:00Z",
    "timestamp": "2026-01-31T12:00:00Z", "uuid": "00000000-0000-4000-8000-000000000000",
}

# The session flow of the auth routes (kirak/auth/operations): (method, last path segment,
# what to send -> what comes back). A step is shown only when its route is mounted.
_SESSION_FLOW = (
    ("POST", "register", '`{"email", "password"}`, optionally `"first_name"`, `"last_name"` '
                         "-> `data.user`, `data.verification_email_sent`"),
    ("POST", "login", '`{"email", "password"}`, plus `"mfa_code"` after `MFA_REQUIRED` '
                      "-> `data.accessToken`, `data.refreshToken`, `data.expiresIn` (seconds), `data.user`"),
    ("GET", "me", "with the bearer token -> the signed-in user"),
    ("POST", "refresh-token", '`{"refreshToken"}` -> a new `accessToken` and `refreshToken`; store both, '
                              "as the old refresh token stops working"),
    ("POST", "logout", '`{"token": "<refreshToken>", "logout_type": "single" | "all" | "others"}` with the '
                       "bearer token; it deletes the session's refresh tokens, and an access token already issued "
                       "keeps working until it expires"),
)


# ---------------------------------------------------------------------------
# Small formatters
# ---------------------------------------------------------------------------

def _code_list(items: Iterable[Any]) -> str:
    return ", ".join(f"`{i}`" for i in items)


def _rule(rule: Dict[str, Any]) -> str:
    """`admin`, `user (own records: user_id = their user_id)` for an ownership rule, or the
    condition as written, e.g. `guest (published_at IS NOT NULL)`."""
    role = str(rule.get("role", "?"))
    tenant_roles = rule.get("tenant_roles")
    if tenant_roles:
        role = f"{role} [tenants where they are {' or '.join(tenant_roles)}]"
    condition = rule.get("condition")
    if not condition:
        return role
    owner = AccessPolicyEngine.SIMPLE_EQ_RE.match(condition)
    if owner:
        return f"{role} (own records: {owner.group(1)} = their {owner.group(2)})"
    return f"{role} ({condition})"


def _limit(limit: Dict[str, Any]) -> str:
    return f"{limit['max_requests']} per {limit['window_seconds']} s per {limit['per']}"


def _field_line(field: FieldInfo) -> str:
    flags: List[str] = []
    if field.primary_key:
        flags.append("primary key")
    if field.read_only:
        flags.append("read-only")
    if field.required:
        flags.append("required")
    if field.unique:
        flags.append("unique")
    if field.searchable:
        flags.append("searchable")
    if field.write_only:
        flags.append("write-only")
    if field.max_length:
        flags.append(f"max {field.max_length}")
    if field.enum:
        flags.append("one of: " + ", ".join(str(v) for v in field.enum))
    if field.has_default:
        flags.append(f"default {json.dumps(field.default)}")
    if field.precision is not None:
        flags.append(f"precision {field.precision}" + (f", scale {field.scale}" if field.scale is not None else ""))
    if field.relationship:
        flags.append(f"-> {field.relationship}")
    return f"- {field.name}: {field.type}" + (f" [{', '.join(flags)}]" if flags else "")


def _endpoint_line(endpoint: Endpoint) -> str:
    parts = []
    if endpoint.path_params:
        parts.append("path: " + ", ".join(endpoint.path_params))
    if endpoint.query_params:
        parts.append("query: " + ", ".join(endpoint.query_params))
    if endpoint.body == "form":  # a JSON body is the default the header states
        parts.append("form body")
    line = f"- `{endpoint.method} {endpoint.path}`"
    if endpoint.summary:
        line += f" -- {endpoint.summary}"
    if parts:
        line += f" ({'; '.join(parts)})"
    return line


def _details(endpoint: Endpoint) -> List[str]:
    """The rest of an endpoint's description after its summary (body fields, notes), indented
    under its line. Blank lines are dropped to keep the list compact."""
    text = endpoint.description.strip()
    flat = " ".join(text.split())
    if endpoint.summary and flat.startswith(endpoint.summary):
        # drop the summary sentence, however it was wrapped in the docstring
        consumed, words = 0, endpoint.summary.split()
        for i, word in enumerate(text.split()):
            if i == len(words):
                break
            consumed = text.index(word, consumed) + len(word)
        text = text[consumed:]
    return [f"  {line.rstrip()}" for line in text.splitlines() if line.strip()]


def _body_fields(endpoint: Endpoint, spec: Any, provider_types: Set[str]) -> List[str]:
    """For a route that runs a catalog operation with a JSON body: its body fields with their
    types, required ones marked with *. Only what the app's configured providers
    (provider_types) use: no fields for an operation none of them supports, and a field only
    some provider types read when one of them does."""
    operation = find_operation(endpoint.operation) if endpoint.operation and endpoint.body == "json" else None
    if operation is None:
        return []
    supported = operation_providers(spec, operation) if spec is not None else None
    if supported is not None and not provider_types.intersection(supported):
        return []
    fields = []
    for param in operation.params:
        if param.name in endpoint.not_in_body:
            continue
        if param.providers and not provider_types.intersection(param.providers):
            continue
        note = param.type + (" or boolean" if param.or_boolean else "") + (f": {' | '.join(param.enum)}" if param.enum else "")
        fields.append(f"`{param.name}`{'*' if param.required else ''} ({note})")
    return [f"  Body: {', '.join(fields)}"] if fields else []


def _configured_types(manifest: Any, spec: Any) -> Set[str]:
    """Provider types of the module's configured instances in kirak.json."""
    types = set()
    for kind in spec.provider_kinds if spec is not None else ():
        instances = _manifest_path(_manifest_path(manifest, kind.manifest_path) or {}, "providers") or {}
        types.update(str(cfg.get("type")) for cfg in instances.values() if isinstance(cfg, dict))
    return types


def _is_system(owner: str) -> bool:
    """Routes for operators and tooling rather than app clients (ModuleSpec.system_api)."""
    spec = MODULES_BY_NAME.get(owner)
    return spec.system_api if spec is not None else owner in _CORE_SYSTEM_OWNERS


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _heading(title: str) -> str:
    """"Shop" -> "Shop API Reference"; a title already ending in "API" is not doubled."""
    return f"# {title} Reference" if title.rstrip().upper().endswith("API") else f"# {title} API Reference"


def _quick_reference(surface: ApiSurface, auth_mounted: bool) -> List[str]:
    """A map of the whole API, first, for an agent that reads only the top of the document."""
    lines = ["## Quick Reference", ""]
    if surface.role is not None:
        lines.append(f"- This view: role `{surface.role}` only, with the models, operations and fields "
                     "it can use. Drop `?role` for every role.")
    if surface.only_models:
        lines.append("- This view: the requested models only. Drop `?models` for all of them.")
    if surface.crud_prefix is not None:
        models = [m.name if m.slug == m.name else f"{m.slug} (model `{m.name}`)" for m in surface.models]
        lines.append(f"- Models: {', '.join(models) or 'none'}; "
                     f"CRUD at `{surface.crud_prefix}/{{model}}/<operation>`")
    if surface.graphql is not None:
        lines.append(f"- GraphQL: `POST {surface.graphql.path}`")
    if auth_mounted:
        lines.append("- Auth: `Authorization: Bearer <access token or API key>`; none means guest")
    app_modules = [name for name in surface.modules if not _is_system(name)]
    system_modules = [name for name in surface.modules if _is_system(name)]
    if app_modules:
        lines.append(f"- Modules: {', '.join(app_modules)}")
    if system_modules:
        lines.append(f"- System APIs (operators and tooling, not app clients): {', '.join(system_modules)}")
    if surface.mcp_servers:
        lines.append(f"- MCP servers (for MCP clients, not plain HTTP calls): "
                     f"{', '.join(f'`{s.path}`' for s in surface.mcp_servers)}")
    if surface.custom:
        lines.append(f"- Custom endpoints: {len(surface.custom)}")
    if surface.openapi_url:
        lines.append(f"- Exact request and response schemas: `GET {surface.openapi_url}`")
    lines += _resource_lines()
    if surface.crud_prefix is not None and surface.role is None and not surface.only_models:
        lines.append("- Narrower document: add `?role=<role>` (only what that role can do) or "
                     "`?models=a,b` (only those models) to this URL")
    return lines + [""]


def _resource_lines() -> List[str]:
    """Links to the published SDKs and coding-agent integrations (kirak/catalog/specs/resources.py)."""
    def links(specs: Iterable[ResourceSpec]) -> str:
        return ", ".join(f"{s.name} <{s.url}>" for s in specs if s.url)

    lines = []
    sdks = links(resources.SDKS)
    if sdks:
        lines.append(f"- Official SDKs; use the one for your platform instead of writing HTTP calls: {sdks}")
    integrations = links(resources.AGENT_INTEGRATIONS)
    if integrations:
        lines.append(f"- Kirak integrations for coding agents: {integrations}")
    return lines


def _not_supported(surface: ApiSurface, auth_mounted: bool) -> List[str]:
    """What agents most often assume exists. Each is stated again where it applies."""
    items = []
    if surface.crud_prefix is not None:
        items += [
            "REST does not expand relationships; use a GraphQL join or a second fetch.",
            "No get-by-id route: fetch with `id=<id>`.",
            "No whole-table update or delete: a filter or `ids` is required.",
        ]
    if surface.graphql is not None:
        items.append("GraphQL: no introspection (this document is the schema) and no subscriptions.")
    if auth_mounted:
        items.append("An invalid or expired credential is rejected (401); it never falls back to guest.")
    if not items:
        return []
    return ["## Not Supported", ""] + [f"- {item}" for item in items] + [""]


def _session_flow(endpoints: List[Endpoint]) -> List[str]:
    """The sign-in steps whose routes are mounted, with their real paths."""
    paths = {}
    for e in endpoints:
        if "{" not in e.path:  # /auth/{provider}/login is social sign-in, not /auth/login
            paths.setdefault((e.method, e.path.rsplit("/", 1)[-1]), e.path)
    steps = [(paths[(m, s)], m, text) for m, s, text in _SESSION_FLOW if (m, s) in paths]
    if not steps:
        return []
    lines = ["", "Session flow:"]
    lines += [f"{i}. `{method} {path}` {text}" for i, (path, method, text) in enumerate(steps, 1)]
    return lines


def _header(surface: ApiSurface, auth_mounted: bool) -> List[str]:
    lines = [
        _heading(surface.title),
        "",
        "The HTTP API of this running app, for AI agents and developers. Paths are relative "
        "to this server's base URL; request and response bodies are JSON.",
        "",
    ]
    lines += _quick_reference(surface, auth_mounted)
    lines += _not_supported(surface, auth_mounted)
    lines += [
        "## Authentication",
        "",
    ]
    if auth_mounted:
        lines += [f"- {note}" for note in MODULES_BY_NAME["auth"].api_notes]
    lines += [
        "- Access rules below name the roles allowed. `guest` means no credential; `*` means any "
        "role, guest included. An operation a model does not list for your role is denied (403).",
        "- A rule with a condition gives that role only the records matching it. "
        "`user (own records: user_id = their user_id)` means the records whose `user_id` is the "
        "caller's; in any other condition, `{name}` is the caller's own value of `name`.",
    ]
    if auth_mounted:
        lines += _session_flow(surface.modules["auth"])
    lines += [
        "",
        "## Responses",
        "",
        "Every response uses one envelope:",
        "",
        "```",
        '{"statusCode": 200, "status": "success", "message": "...", "data": ...}',
        '{"statusCode": 404, "status": "error", "error": "NOT_FOUND", "message": "...", "data": null}',
        "```",
        "",
        "Branch on `error` (a stable code), not on `message`.",
        "",
    ]
    return lines + _error_codes(surface)


def _error_code_line(spec: ErrorCodeSpec) -> str:
    status = f" ({spec.status})" if spec.status is not None else ""
    return f"- `{spec.code}`{status}: {spec.meaning}"


def _error_codes(surface: ApiSurface) -> List[str]:
    """The core codes, then those of each app module that lists its own."""
    lines = ["Error codes:"] + [_error_code_line(e) for e in CORE_ERROR_CODES]
    for name in surface.modules:
        spec = MODULES_BY_NAME.get(name)
        if spec is None or spec.system_api or not spec.error_codes:
            continue
        lines += ["", f"From {name}:"] + [_error_code_line(e) for e in spec.error_codes]
    lines += ["", "Other modules may answer codes of their own; `statusCode` gives their class.", ""]
    return lines


def _crud(surface: ApiSurface) -> List[str]:
    lines = [
        "## CRUD Operations",
        "",
        "One set of endpoints for every model; `{model}` is one of the models in the Quick Reference.",
        "",
        "| Operation | Method | Path | Input | Returns (`data`) |",
        "|---|---|---|---|---|",
    ]
    for op, method, path in surface.crud_operations:
        given = _CRUD_BODY_INPUT if op in READ_OPERATIONS and method == "POST" else _CRUD_INPUT.get(op, "")
        lines.append(f"| {op} | {method} | `{path}` | {given} | {_CRUD_RETURNS.get(op, '')} |")
    lines += [
        "",
        "- Filters: `field=value` or `field__op=value`, AND-combined; ops: "
        + _code_list(op.lstrip("_") for op in FILTER_OPERATORS) + ".",
        "- One record: fetch with `id=<id>`; there is no get-by-id route.",
        "- Pagination: `limit` (default 10), and `page` (1-based) or `offset`. `pagination` is "
        "next to `data`, not inside it. A fetch without `page` or `offset` returns one page with "
        "`pagination` `{\"limit\": 10, \"has_more\": true}`: when `has_more` is true, more rows "
        "matched, so pass `limit` or page. With `page` or `offset` it adds the totals:",
        "",
        "```",
        '{"statusCode": 200, "status": "success", "message": "...", "data": [{"id": 1, ...}], '
        '"pagination": {"limit": 10, "page": 1, "offset": 0, "total": 42, "total_pages": 5, '
        '"has_more": true}}',
        "```",
        "",
        "- Sorting: `order_by=<field>&order=ASC|DESC`. `select_fields=a,b` limits the fields returned.",
        "- A filter (`where` or `query`, or `ids`) is required for update, delete, destroy and "
        "restore; there is no whole-table write.",
        "- Every model also has `id`, `created_at` and `updated_at`, and `deleted_at` with soft "
        "delete. delete and restore exist only on soft-delete models; search only on models "
        "with a searchable field.",
        "- Fields marked `read-only` are set by Kirak; every other field is writable, unless a "
        "field rule says otherwise, and may be null unless marked `required`. On create and "
        "update, values sent for read-only fields, or for fields your role cannot write, are "
        "ignored.",
        "- A record holds its own fields only: REST does not expand relationships (`-> <model>`). "
        "Fetch the related model by its key, or use a GraphQL join.",
    ]
    if surface.default_rate_limit:
        lines.append(
            "- Rate limits: responses carry `X-RateLimit-Limit`, `X-RateLimit-Remaining` and "
            f"`X-RateLimit-Reset`; 429 when exceeded. Default: {_limit(surface.default_rate_limit)}."
        )
    lines += _rest_examples(surface)
    lines.append("")
    return lines


def _access_lines(model: ModelInfo) -> List[str]:
    if not model.access:
        return ["Access: no rules; every request is denied."]
    grouped: Dict[str, List[str]] = {}
    for op in model.operations:
        rules = model.access.get(op)
        if rules:
            grouped.setdefault(", ".join(_rule(r) for r in rules), []).append(op)
    lines = ["Access:"] + _tenant_lines(model)
    lines += [f"- {', '.join(ops)}: {rules}" for rules, ops in grouped.items()]
    for name, perms in model.field_access.items():
        read = ", ".join(perms.get("read", [])) or "nobody"
        write = ", ".join(perms.get("write", [])) or "nobody"
        lines.append(f"- field {name}: read {read}; write {write}")
    for owner in model.owner_fields:
        lines.append(
            f"- create and upsert set `{owner.name}` to the caller's `{owner.variable}` "
            f"({', '.join(owner.roles)}): leave it out; a different value is denied (403)."
        )
    return lines


def _tenant_lines(model: ModelInfo) -> List[str]:
    """How a tenant model limits and fills rows (tenant scoping): above its rules, since every
    rule but system's is limited."""
    if model.tenant_column is None:
        return []
    if model.is_tenant_table:
        return [
            "- tenants: every rule but system's reaches only the caller's tenants (`id` among their "
            "memberships).",
            f"- create makes the caller a member of the new tenant with role `{model.creator_role}`.",
        ]
    column = model.tenant_column
    return [
        f"- tenants: every rule but system's reaches only rows of the caller's tenants (`{column}` "
        f"among their memberships); [...] after a role names the tenants where they have that role.",
        f"- create and upsert: `{column}` may be left out: it is taken from a related row, else the "
        f"caller's default tenant. A tenant they are not a member of is denied (403).",
        f"- `{column}` cannot change after create (400).",
    ]


def _model(model: ModelInfo, surface: ApiSurface) -> List[str]:
    soft_delete = f"soft delete: {'yes' if model.soft_delete else 'no'}"
    lines = [f"### {model.name}", ""]
    if model.slug != model.name:
        graphql = f", GraphQL `{model.slug}`" if surface.graphql is not None else ""
        lines += [f"URL name: `{model.slug}` (REST `{surface.crud_prefix}/{model.slug}/<operation>`{graphql})", ""]
    lines += [soft_delete, "", "Fields:"]
    lines += [_field_line(f) for f in model.fields]
    lines += [""] + _access_lines(model)
    own_limits = {op: lim for op, lim in model.rate_limits.items() if lim and lim["from_model"]}
    if own_limits:
        lines.append("Rate limits: " + "; ".join(f"{op} {_limit(lim)}" for op, lim in own_limits.items()))
    missing = [op for op in _GRAPHQL_MUTATION_ARGS if op in model.operations and op not in model.mutation_roots]
    if missing:
        lines.append("GraphQL: no " + ", ".join(missing) + " mutation (its root name is taken by another model).")
    lines.append("")
    return lines


def _sample_value(field: FieldInfo) -> Any:
    return field.enum[0] if field.enum else _SAMPLE_VALUES.get(field.type, "text")


def _create_values(model: ModelInfo, role: Optional[str]) -> Dict[str, Any]:
    """A valid record for `role` to create: the required fields it sends (not read-only, not
    filled from the caller), or the first such field when none is required. No role: every
    owner field is left out."""
    owners = {o.name for o in model.owner_fields if role is None or role in o.roles}
    if model.tenant_column is not None and role != "system":
        owners.add(model.tenant_column)

    def sendable(f: FieldInfo) -> bool:
        write = (model.field_access.get(f.name) or {}).get("write")
        writable = write is None or role is None or role in write
        return not f.read_only and f.name not in owners and writable

    candidates = [f for f in model.fields if sendable(f)]
    chosen = [f for f in candidates if f.required] or candidates[:1]
    return {f.name: _sample_value(f) for f in chosen}


def _sample_input(model: ModelInfo) -> str:
    values = _create_values(model, None)
    return "{" + ", ".join(f"{name}: {json.dumps(value)}" for name, value in values.items()) + "}"


def rest_examples(surface: ApiSurface) -> Optional[Tuple[str, str, Dict[str, Tuple[str, str, Any]]]]:
    """(model, role, operation -> (method, path, JSON body or query string)) on the first
    model a caller can create in, as the ?role view's role or the first one allowed to create. Tests check the values against the model and the query parser."""
    model = next((m for m in surface.models if m.access.get("create")), None)
    if model is None:
        return None
    role = surface.role or str(model.access["create"][0].get("role"))
    values = _create_values(model, role)
    if not values:
        return None
    routes: Dict[str, Tuple[str, str]] = {}
    for op, method, path in surface.crud_operations:
        routes.setdefault(op, (method, path.replace("{model}", model.slug)))
    id_field = next((f for f in model.fields if f.name == "id"), None)
    record_id = _sample_value(id_field) if id_field is not None else 1
    first = next(iter(values))

    def can(op: str) -> bool:
        return op in model.operations and rule_for_role(model.access.get(op, []), role) is not None

    examples: Dict[str, Tuple[str, str, Any]] = {"create": (*routes["create"], {"data": values})}
    if can("fetch"):
        filters = {first: values[first]} if not isinstance(values[first], (dict, list)) else {}
        query = urlencode({**filters, "order_by": "created_at", "order": "DESC", "limit": 10, "page": 1})
        examples["fetch"] = (*routes["fetch"], query)
    if can("update"):
        examples["update"] = (*routes["update"], {"where": {"id": record_id}, "data": {first: values[first]}})
    remove = next((op for op in ("delete", "destroy") if can(op)), None)
    if remove:
        examples[remove] = (*routes[remove], urlencode({"id": record_id}))
    return model.name, role, examples


def _rest_examples(surface: ApiSurface) -> List[str]:
    found = rest_examples(surface)
    if found is None:
        return []
    model, role, examples = found
    lines = ["", f"Examples, on `{model}` as role `{role}`:", "", "```"]
    for method, path, payload in examples.values():
        lines.append(f"{method} {path}?{payload}" if isinstance(payload, str)
                     else f"{method} {path} {json.dumps(payload)}")
    return lines + ["```"]


def graphql_examples(surface: ApiSurface) -> Optional[Dict[str, str]]:
    """The example query and multi-root mutation /docs shows, built from this app's models.
    Tests run them through the GraphQL translator."""
    model = next((m for m in surface.models if m.fields), None)
    if model is None:
        return None
    readable = [f.name for f in model.fields if not f.write_only][:3]
    examples = {"query": f"{{ {model.slug}(limit: 5) {{ {' '.join(readable)} }} }}"}
    create = model.mutation_roots.get("create")
    if create:
        sample = _sample_input(model)
        examples["mutation"] = (
            f"mutation {{ first: {create}(input: {sample}) {{ id }} "
            f"second: {create}(input: {sample}) {{ id }} }}"
        )
    return examples


def _graphql(surface: ApiSurface) -> List[str]:
    path = surface.graphql.path
    ops = " ".join(_OPERATOR_MAP)
    lines = [
        "## GraphQL",
        "",
        f"`POST {path}` with body `{{\"query\": \"...\", \"variables\": {{...}}}}`. `data` is keyed by "
        "root field (or alias). Access rules apply as for REST. Introspection is disabled: this "
        "section is the schema.",
        "",
        "Queries, for every available model:",
        "- `<model>(<filters>, limit, offset, orderBy, search) { <fields> }`",
        "- `<model>_aggregate(<filters>, groupBy) { count "
        + " ".join(f"{fn} {{ <{'numeric ' if fn in ('sum', 'avg') else ''}fields> }}" for fn in sorted(_AGG_FUNCS))
        + " }` (min / max also take date, text and uuid fields)",
        f"- Filters: `field: value`, or `field: {{op: value}}` with op one of: {ops}.",
        "- Joins: give a relationship field (marked `-> <model>` in Models) a sub-selection. It "
        "keeps its foreign-key name, with no separate `user` field: `user_id { id email }`.",
        "",
        "Mutations: `{op}{Model}`, where op is one of "
        + ", ".join(_MUTATION_PREFIXES)
        + " and Model is the model name with each `_`-separated part capitalized "
        "(`order_items` -> `createOrderItems`). Arguments: "
        + "; ".join(f"{op}: {args}" for op, args in _GRAPHQL_MUTATION_ARGS.items()) + ".",
        "- Several mutation roots in one request run in one transaction: all succeed or none.",
    ]
    examples = graphql_examples(surface)
    if examples:
        lines += ["", "Examples:", "", "```graphql", examples["query"]]
        if "mutation" in examples:
            lines.append(examples["mutation"])
        lines.append("```")
    lines.append("")
    return lines


def _module(name: str, endpoints: List[Endpoint], kirak: Any) -> List[str]:
    spec = MODULES_BY_NAME.get(name)
    lines = [f"### {name}", ""]
    if spec is not None:
        lines += [spec.summary, ""]
        if name != "auth":  # its notes are under Authentication
            lines += [f"- {note}" for note in spec.api_notes]
        section = _manifest_path(getattr(kirak, "manifest", None), spec.manifest_section or name)
        for setting in spec.api_settings:
            value = _manifest_path(section, setting) if section is not None else None
            if value is not None:
                lines.append(f"- `{setting}`: {value}")
        for kind in spec.provider_kinds:
            provider_set = _manifest_path(getattr(kirak, "manifest", None), kind.manifest_path) or {}
            instances = _manifest_path(provider_set, "providers") or {}
            if instances:
                default = _manifest_path(provider_set, "default_provider")
                label = f"{kind.name} providers" if kind.name else "Providers"
                listed = ", ".join(
                    f"{n} ({cfg.get('type', '?')}{', default' if n == default else ''})"
                    for n, cfg in instances.items() if isinstance(cfg, dict)
                )
                lines.append(f"- {label}: {listed}")
    elif name == "admin":
        lines.append(_ADMIN_SUMMARY)
    if lines[-1] != "":
        lines.append("")
    provider_types = _configured_types(getattr(kirak, "manifest", None), spec)
    groups: Dict[str, List[Endpoint]] = {}
    for e in endpoints:
        groups.setdefault(e.tags[0] if e.tags else "", []).append(e)
    if len(groups) == 1:
        groups = {"Endpoints": endpoints}
    for tag, group in groups.items():
        # "auth: session" -> "Session"; the module's name is already the heading
        label = tag.split(": ", 1)[1] if tag.startswith(f"{name}: ") else (tag or "Other")
        lines.append(f"{label[:1].upper()}{label[1:]}:")
        for e in group:
            lines += [_endpoint_line(e)] + _details(e) + _body_fields(e, spec, provider_types)
        lines.append("")
    return lines


def _custom(endpoints: List[Endpoint]) -> List[str]:
    lines = ["## Custom Endpoints", ""]
    by_tag: Dict[str, List[Endpoint]] = {}
    for e in endpoints:
        by_tag.setdefault(e.tags[0] if e.tags else "Untagged", []).append(e)
    for tag, group in by_tag.items():
        lines += [f"### {tag}", ""]
        for e in group:
            lines += [_endpoint_line(e)] + _details(e)
        lines.append("")
    return lines


def render_markdown(surface: ApiSurface, kirak: Any = None) -> str:
    lines = _header(surface, auth_mounted="auth" in surface.modules)
    if surface.crud_prefix is not None:
        lines += _crud(surface)
        if surface.models:
            lines += ["## Models", ""]
            for model in surface.models:
                lines += _model(model, surface)
        if surface.graphql is not None:
            lines += _graphql(surface)
    app_modules = {n: e for n, e in surface.modules.items() if not _is_system(n)}
    system_modules = {n: e for n, e in surface.modules.items() if _is_system(n)}
    if app_modules or surface.mcp_servers:
        lines += ["## Modules", ""]
        if app_modules:
            lines += ["`Body:` lists a route's JSON body fields; `*` marks a required one.", ""]
        for name, endpoints in app_modules.items():
            lines += _module(name, endpoints, kirak)
        if surface.mcp_servers:
            lines += _mcp(surface.mcp_servers)
    if surface.custom:
        lines += _custom(surface.custom)
    if system_modules:
        lines += _system_apis(system_modules, surface.openapi_url)
    return "\n".join(lines).rstrip() + "\n"


def _mcp(servers: List[McpServerInfo]) -> List[str]:
    """The MCP servers: an agent that can speak MCP connects to one instead of calling REST."""
    spec = MODULES_BY_NAME.get("mcp")
    lines = ["### mcp", ""]
    if spec is not None:
        lines += [spec.summary, ""] + [f"- {note}" for note in spec.api_notes] + [""]
    lines.append("Servers:")
    for server in servers:
        tools = ", ".join(f"`{t}`" for t in server.tools) or "none"
        lines.append(f"- `{server.path}` -- {server.description} (access: {server.access}; tools: {tools})")
    return lines + [""]


def _system_apis(modules: Dict[str, List[Endpoint]], openapi_url: Optional[str]) -> List[str]:
    """Named only: an app client has no use for their routes, and listing them in a document
    any agent reads would advertise operator endpoints."""
    lines = [
        "## System APIs",
        "",
        "For operators and Kirak tooling, not part of the app's API: do not call them from an "
        "app. They need an admin or system caller, or an operator key.",
        "",
    ]
    for name in modules:
        spec = MODULES_BY_NAME.get(name)
        lines.append(f"- {name}: {spec.summary if spec is not None else _ADMIN_SUMMARY}")
    if openapi_url:
        lines += ["", f"Their routes are in `{openapi_url}`."]
    return lines + [""]
