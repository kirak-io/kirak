# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
The HTTP API of a running Kirak app, described once.

build_api_surface() reads the loaded models and the routes mount_routers() recorded, and
returns plain data: the public models (fields, access, rate limits, soft delete), the CRUD
and GraphQL endpoints, each module's endpoints and the developer's custom endpoints.
/docs and openapi.json render from it.

Guardrail: nothing is described unless a mounted, schema-visible route serves it. Models
marked internal: true are left out, as the CRUD routes answer 404 for them and GraphQL
rejects them from a root field.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

from fastapi.routing import APIRoute

from kirak.catalog.specs.core import CRUD_OPERATIONS
from kirak.core.access import AccessPolicyEngine
from kirak.core.model_schemas import FieldInfo, model_fields
from kirak.core.operations.graphql import _mutation_model, mutation_root_name
from kirak.core.operations.upsert import _key_columns
from kirak.core.route_operation import FILLED_KEY, OPERATION_KEY, PATH_FILLS_KEY
from kirak.core.utils.crud_rate_limit import effective_rate_limit

CRUD_OWNER = "crud"
DOCS_OWNER = "docs"          # GET /docs itself
GRAPHQL_OPERATION = "graphql"
# Mounted by Kirak but not described: the MCP server is being replaced by a new module.
UNDESCRIBED_OWNERS = ("mcp",)
MCP_MODULE = "mcp"
AGENT_DOC_KEY = "x-agent-doc"

# Operations that exist only for soft_delete: true models (they answer 403 otherwise).
SOFT_DELETE_OPERATIONS = ("delete", "restore")
# Operations that take a record in the request body.
WRITE_OPERATIONS = ("create", "update", "upsert")
READ_OPERATIONS = ("fetch", "search", "count", "exists")


@dataclass(frozen=True)
class OwnerField:
    """A field create and upsert fill from the caller (a "field = {variable}" create rule,
    AccessPolicyEngine.extract_create_fields); a different value sent for it is denied."""
    name: str
    variable: str
    roles: Tuple[str, ...]


@dataclass
class ModelInfo:
    name: str
    slug: str                                # URL segment for routes; defaults to name
    table: str
    soft_delete: bool
    fields: List[FieldInfo]
    operations: List[str]                    # CRUD operations this model offers
    access: Dict[str, List[Dict[str, Any]]]  # operation -> rules
    field_access: Dict[str, Dict[str, Any]]  # field -> {"read": [...], "write": [...]}
    rate_limits: Dict[str, Optional[Dict[str, Any]]]  # operation -> limit or None
    mutation_roots: Dict[str, str]           # operation -> GraphQL root, when it resolves here
    owner_fields: List[OwnerField] = field(default_factory=list)
    tenant_column: Optional[str] = None      # rows limited to the caller's tenants by this column
    creator_role: Optional[str] = None       # tenant table only: the role its creator gets
    upsert_keys: List[Tuple[str, ...]] = field(default_factory=list)  # each a whole key upsert's where can name

    @property
    def is_tenant_table(self) -> bool:
        return self.creator_role is not None

    @property
    def searchable(self) -> List[str]:
        return [f.name for f in self.fields if f.searchable]


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    summary: str = ""
    description: str = ""
    tags: Tuple[str, ...] = ()
    path_params: Tuple[str, ...] = ()
    query_params: Tuple[str, ...] = ()
    body: str = ""            # "json", "form" or "" (see _body_kind)
    owner: str = ""
    operation: str = ""       # "<module>.<operation>" the route runs (route_operation), or ""
    filled: Tuple[str, ...] = ()   # the operation's params the route fills itself
    path_fills: Tuple[Tuple[str, str], ...] = ()   # (path parameter, operation param it fills)

    @property
    def not_in_body(self) -> Tuple[str, ...]:
        """The operation's params this route does not take from its JSON body."""
        return self.path_params + self.query_params + self.filled + tuple(p for _, p in self.path_fills)

    def param_of(self, path_param: str) -> str:
        """The operation param a path parameter fills: its own name unless mapped."""
        return dict(self.path_fills).get(path_param, path_param)


@dataclass(frozen=True)
class McpServerInfo:
    """One MCP server of the mcp module: for MCP clients, not plain HTTP calls."""

    name: str
    path: str
    description: str
    access: str
    tools: Tuple[str, ...] = ()


@dataclass
class ApiSurface:
    title: str
    crud_prefix: Optional[str]                   # None when CRUD is not mounted
    crud_operations: List[Tuple[str, str, str]]  # (operation, method, path template)
    graphql: Optional[Endpoint]
    models: List[ModelInfo]
    modules: Dict[str, List[Endpoint]] = field(default_factory=dict)  # owner -> endpoints
    custom: List[Endpoint] = field(default_factory=list)
    default_rate_limit: Optional[Dict[str, Any]] = None   # kirak.json default, per IP
    openapi_url: Optional[str] = None             # None when openapi.json is not served
    role: Optional[str] = None                    # set by for_role()
    only_models: bool = False                     # set by for_models()
    mcp_servers: List[McpServerInfo] = field(default_factory=list)
    # kirak.json path of a provider set (ProviderKindSpec.manifest_path) -> its configured instance names
    instances: Dict[str, Tuple[str, ...]] = field(default_factory=dict)

    @property
    def model_names(self) -> List[str]:
        return [m.name for m in self.models]


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def _operations(config: Dict[str, Any], fields: List[FieldInfo]) -> List[str]:
    """The CRUD operations a caller can use on this model: delete and restore only with soft
    delete, search only with a searchable field (both answer an error otherwise)."""
    soft_delete = bool(config.get("soft_delete"))
    searchable = any(f.searchable for f in fields)
    operations = []
    for op in CRUD_OPERATIONS:
        if op in SOFT_DELETE_OPERATIONS and not soft_delete:
            continue
        if op == "search" and not searchable:
            continue
        operations.append(op)
    return operations


def _mutation_roots(name: str, slug: str, operations: List[str], models: Dict[str, Any], slug_map: Dict[str, str]) -> Dict[str, str]:
    """GraphQL mutation roots for the model's write operations, only where the root actually
    resolves to this model (two names can share a root, e.g. blog_post and blogPost)."""
    roots = {}
    for op in operations:
        if op in READ_OPERATIONS:
            continue
        root = mutation_root_name(op, slug)
        if _mutation_model(root[len(op):], models, slug_map) == name:
            roots[op] = root
    return roots


def _owner_fields(create_rules: List[Dict[str, Any]]) -> List[OwnerField]:
    """Fields create fills from the caller, with the roles whose rule fills them."""
    roles: Dict[Tuple[str, str], List[str]] = {}
    for rule in create_rules:
        match = AccessPolicyEngine.SIMPLE_EQ_RE.match(rule.get("condition") or "")
        if match:
            roles.setdefault((match.group(1), match.group(2)), []).append(str(rule.get("role")))
    return [OwnerField(f, v, tuple(r)) for (f, v), r in roles.items()]


def _model(name: str, config: Dict[str, Any], models: Dict[str, Any], manifest_rl: Any) -> ModelInfo:
    soft_delete = bool(config.get("soft_delete"))
    fields = model_fields(config)
    operations = _operations(config, fields)
    access = config.get("access") or {}
    rule_ops = {op: list(rules) for op, rules in access.items() if op != "fields" and isinstance(rules, list)}
    slug = str(config.get("slug") or name)
    slug_map = {c.get("slug"): n for n, c in models.items() if isinstance(c, dict) and c.get("slug")}
    return ModelInfo(
        name=name,
        slug=slug,
        table=str(config.get("table") or name),
        soft_delete=soft_delete,
        fields=fields,
        operations=operations,
        access=rule_ops,
        field_access=dict(access.get("fields") or {}),
        rate_limits={op: effective_rate_limit(manifest_rl, config.get("rate_limit"), op) for op in operations},
        mutation_roots=_mutation_roots(name, slug, operations, models, slug_map),
        owner_fields=_owner_fields(rule_ops.get("create", [])),
        tenant_column=AccessPolicyEngine._tenant_column(config),
        creator_role=_creator_role(config),
        upsert_keys=[tuple(sorted(key)) for key in _key_columns(config)],
    )


def _creator_role(config: Dict[str, Any]) -> Optional[str]:
    tenant = config.get("tenant")
    return tenant.get("creator_role") if isinstance(tenant, dict) else None


def public_models(models: Dict[str, Any]) -> List[str]:
    """Model names a caller can reach over HTTP: every model not marked internal: true."""
    return sorted(n for n, c in models.items() if isinstance(c, dict) and not c.get("internal"))


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _first_sentence(text: Optional[str]) -> str:
    """The first sentence of a docstring's first paragraph (a first line can stop mid-sentence)."""
    if not text or not text.strip():
        return ""
    paragraph = " ".join(inspect.cleandoc(text).split("\n\n")[0].split())
    end = paragraph.find(". ")
    return paragraph if end < 0 else paragraph[: end + 1]


def _body_kind(dependant: Any) -> str:
    """"json", "form" (multipart or urlencoded: Form / File parameters) or "" without a body."""
    from fastapi import params as fastapi_params

    if not dependant.body_params:
        return ""
    forms = any(isinstance(p.field_info, fastapi_params.Form) for p in dependant.body_params)
    return "form" if forms else "json"


def _endpoint(route: APIRoute, owner: str) -> Endpoint:
    extra = route.openapi_extra or {}
    agent_doc = extra.get(AGENT_DOC_KEY)
    # x-agent-doc replaces the route's description in /docs, summary included
    description = agent_doc or (inspect.cleandoc(route.description) if route.description else "")
    dependant = route.dependant
    return Endpoint(
        method=",".join(sorted(m for m in route.methods if m != "HEAD")),
        path=route.path,
        summary=route.summary or _first_sentence(description),
        description=description,
        tags=tuple(str(t) for t in (route.tags or ())),
        path_params=tuple(p.name for p in dependant.path_params),
        query_params=tuple(p.name for p in dependant.query_params),
        body=_body_kind(dependant),
        owner=owner,
        operation=str(extra.get(OPERATION_KEY) or ""),
        filled=tuple(extra.get(FILLED_KEY) or ()),
        path_fills=tuple((extra.get(PATH_FILLS_KEY) or {}).items()),
    )


def _routes(app: Any) -> List[Any]:
    """Schema-visible HTTP routes, in registration order.

    Starlette 1.3+ wraps include_router(...) in _IncludedRouter objects instead of
    flattening routes into app.routes directly. Expand them here so every caller
    gets a uniform list of objects that have .path, .methods, .include_in_schema,
    .dependant, .tags, .summary, .description, .openapi_extra, and .original_route
    (on _EffectiveRouteContext; absent on APIRoute -- use getattr with fallback).
    """
    result = []
    for r in app.routes:
        if isinstance(r, APIRoute) and r.include_in_schema:
            result.append(r)
        elif hasattr(r, 'effective_candidates'):
            for ctx in r.effective_candidates():
                # FastAPI's wrapper of a WebSocket route has no dependant, path or methods: not an HTTP endpoint.
                if getattr(ctx, 'include_in_schema', False) and getattr(ctx, 'dependant', None) is not None:
                    result.append(ctx)
    return result


def _route_key(route: Any) -> int:
    """Stable per-route identity: the original APIRoute object's id when the route
    came through an _IncludedRouter wrapper, otherwise the route object's own id."""
    orig = getattr(route, 'original_route', None)
    return id(orig) if orig is not None else id(route)


def _crud_operations(app: Any, owners: Dict[int, str], prefix: str) -> Tuple[List[Tuple[str, str, str]], Optional[Endpoint]]:
    """(operation, method, path template) of the mounted CRUD routes, and the GraphQL endpoint.
    Methods come from the routes, never from a constant."""
    by_op: Dict[str, List[Tuple[str, str]]] = {}
    graphql = None
    for route in _routes(app):
        if owners.get(_route_key(route)) != CRUD_OWNER:
            continue
        op = route.path.rsplit("/", 1)[-1]
        if op == GRAPHQL_OPERATION:
            graphql = _endpoint(route, CRUD_OWNER)
        elif op in CRUD_OPERATIONS:
            method = next(m for m in route.methods if m != "HEAD")
            by_op.setdefault(op, []).append((method, route.path.replace("{model_name}", "{model}")))
    # A read has a GET route and a POST one; GET is listed first.
    listed = [(op, *route) for op in CRUD_OPERATIONS
              for route in sorted(by_op.get(op, []), key=lambda r: r[0] != "GET")]
    return listed, graphql


def _mcp_servers(kirak: Any) -> List[McpServerInfo]:
    """The servers the mcp module serves, when it is enabled: their file's tools and the
    Python tools registered on them."""
    enabled = getattr(kirak, "enabled_modules", None)
    if enabled is None:
        enabled = getattr(getattr(kirak, "manifest", None), "modules", None) or []
    if MCP_MODULE not in enabled:
        return []
    try:
        module = getattr(kirak, MCP_MODULE)
    except (AttributeError, ImportError):
        return []
    servers = []
    for name, definition in getattr(module, "servers", {}).items():
        functions = getattr(module, "function_tools", {}).get(name, {})
        servers.append(McpServerInfo(
            name=name,
            path=f"{module.mount_path}/{name}/",
            description=definition.description,
            access=definition.access,
            tools=tuple(t.name for t in definition.tools) + tuple(functions),
        ))
    return servers


def manifest_value(manifest: Any, path: str) -> Any:
    """manifest.notifications.email and the like; dataclass attributes or dict keys."""
    node = manifest
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else getattr(node, part, None)
        if node is None:
            return None
    return node


def _instances(manifest: Any) -> Dict[str, Tuple[str, ...]]:
    """Each provider set's configured instance names, by its kirak.json path."""
    from kirak.catalog.specs import MODULES_BY_NAME

    found: Dict[str, Tuple[str, ...]] = {}
    for spec in MODULES_BY_NAME.values():
        for kind in spec.provider_kinds:
            providers = manifest_value(manifest_value(manifest, kind.manifest_path), "providers")
            if isinstance(providers, dict) and providers:
                found[kind.manifest_path] = tuple(providers)
    return found


def build_api_surface(kirak: Any, app: Any, title: Optional[str] = None) -> ApiSurface:
    """Describe the running app's HTTP API. Call after mount_routers()."""
    owners: Dict[int, str] = getattr(kirak, "_route_owners", {}) or {}
    crud_prefix = getattr(kirak, "_crud_prefix", None)
    models = getattr(kirak, "models", {}) or {}
    manifest_rl = getattr(getattr(kirak, "manifest", None), "rate_limit", None)

    crud_operations: List[Tuple[str, str, str]] = []
    graphql = None
    described_models: List[ModelInfo] = []
    if crud_prefix is not None:
        crud_operations, graphql = _crud_operations(app, owners, crud_prefix)
        described_models = [_model(n, models[n], models, manifest_rl) for n in public_models(models)]

    modules: Dict[str, List[Endpoint]] = {}
    custom: List[Endpoint] = []
    reserved = {getattr(app, "openapi_url", None), getattr(app, "docs_url", None), getattr(app, "redoc_url", None)}
    for route in _routes(app):
        owner = owners.get(_route_key(route))
        if owner in (CRUD_OWNER, DOCS_OWNER) or owner in UNDESCRIBED_OWNERS:
            continue
        if owner is None:
            if route.path in reserved:
                continue
            custom.append(_endpoint(route, "custom"))
        else:
            modules.setdefault(owner, []).append(_endpoint(route, owner))

    return ApiSurface(
        title=title or getattr(app, "title", "") or "API",
        crud_prefix=crud_prefix,
        crud_operations=crud_operations,
        graphql=graphql,
        models=described_models,
        modules=modules,
        custom=custom,
        default_rate_limit=effective_rate_limit(manifest_rl, None, "fetch"),
        openapi_url=getattr(app, "openapi_url", None),
        mcp_servers=_mcp_servers(kirak),
        instances=_instances(getattr(kirak, "manifest", None)),
    )


# ---------------------------------------------------------------------------
# Narrower views: GET /docs?role=...&models=...
# ---------------------------------------------------------------------------

def rule_for_role(rules: List[Dict[str, Any]], role: str) -> Optional[Dict[str, Any]]:
    """The rule a role gets: its own, else the * wildcard (AccessPolicyEngine's order)."""
    wildcard = None
    for rule in rules:
        if rule.get("role") == role:
            return rule
        if rule.get("role") == "*":
            wildcard = rule
    return wildcard


def _field_visible(model: ModelInfo, name: str, role: str) -> bool:
    """False when access.fields lets the role neither read nor write the field."""
    perms = model.field_access.get(name)
    if perms is None or role == "system":  # system bypasses field-level rules
        return True
    return any(perms.get(p) is None or role in perms[p] for p in ("read", "write"))


def _model_for_role(model: ModelInfo, role: str) -> Optional[ModelInfo]:
    access = {}
    for op in model.operations:
        rule = rule_for_role(model.access.get(op, []), role)
        if rule is not None:
            access[op] = [rule]
    if not access:
        return None
    return replace(
        model,
        operations=[op for op in model.operations if op in access],
        access=access,
        fields=[f for f in model.fields if _field_visible(model, f.name, role)],
        field_access={n: p for n, p in model.field_access.items() if _field_visible(model, n, role)},
        rate_limits={op: lim for op, lim in model.rate_limits.items() if op in access},
        mutation_roots={op: root for op, root in model.mutation_roots.items() if op in access},
        owner_fields=[o for o in model.owner_fields if role in o.roles],
    )


def for_role(surface: ApiSurface, role: str) -> ApiSurface:
    """Only the models, operations, rules and fields the role can use. Module and custom
    routes are kept whole: their access is not declared anywhere /docs can read."""
    models = [m for m in (_model_for_role(model, role) for model in surface.models) if m is not None]
    return replace(surface, models=models, role=role)


def for_models(surface: ApiSurface, names: List[str]) -> ApiSurface:
    """Only the named models. Raises ValueError naming any that are not available."""
    unknown = [n for n in names if n not in surface.model_names]
    if unknown:
        raise ValueError(f"Unknown models: {', '.join(unknown)}")
    return replace(surface, models=[m for m in surface.models if m.name in names], only_models=True)
