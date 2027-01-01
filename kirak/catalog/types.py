# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Declarations the catalog is assembled from.

Plain frozen dataclasses, standard library only: a spec must be importable when the
module or provider it describes is not installed, so `kirak modules` and
`kirak providers` can list it with an install hint.

Internal to Kirak: not part of the public API (docs/reference/api-stability.md),
so it may change in any release.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

# Types of a provider setting, as in JSON Schema.
STRING = "string"
INTEGER = "integer"
NUMBER = "number"
BOOLEAN = "boolean"
ARRAY = "array"
OBJECT = "object"

# What a module operation does, as the strongest effect of any provider: a caller (or an
# MCP client) may repeat or run a READ freely, not a WRITE or DESTRUCTIVE one.
READ = "read"
WRITE = "write"
DESTRUCTIVE = "destructive"
EFFECTS = (READ, WRITE, DESTRUCTIVE)

# What a secret's value looks like, so a generated development value is one Core accepts at startup.
HEX = "hex"            # 64 hex characters (32 bytes): long enough for the JWT secrets
FERNET = "fernet"      # a Fernet key (32 bytes, urlsafe base64)
KEYRING = "keyring"    # 32 bytes of standard base64, one entry of KIRAK_AUTH_ENCRYPTION_KEYS


@dataclass(frozen=True)
class SettingSpec:
    """A non-secret setting of a provider instance, written in kirak.json."""

    name: str
    type: str
    description: str
    default: Any = None
    required: bool = False


@dataclass(frozen=True)
class SecretSpec:
    """A secret of a provider instance, read from <ENV_PREFIX>_<INSTANCE>_<NAME>."""

    name: str
    description: str
    required: bool = True
    # From an integration profile's secrets section: the service's own name for it, and where to get it.
    label: Optional[str] = None
    where: Optional[str] = None


@dataclass(frozen=True)
class ProviderSpec:
    """A built-in provider type."""

    type: str
    summary: str
    class_path: str                        # "package.module:ClassName"
    website: Optional[str] = None          # the vendor's site, e.g. for a logo; None without a vendor
    pip_extra: Optional[str] = None        # None: no extra install needed
    install_check: Optional[str] = None    # importable name that proves the SDK is installed
    settings: Tuple[SettingSpec, ...] = ()
    secrets: Tuple[SecretSpec, ...] = ()
    capabilities: Tuple[str, ...] = ()     # names of the capability mixins the class implements
    verifies: str = ""                     # what the class's live credential check calls, e.g. "GET /v1/balance"
    # "package.module:function", (project root, instance config) -> the secrets that instance
    # reads, when they depend on its config; None = always `secrets`.
    instance_secrets: Optional[str] = None
    # Why it cannot run on Cloudflare Workers (the free tier), or "" when it can. Workers allow
    # only fetch() for outbound traffic; a provider that opens its own sockets, or whose package
    # has no Pyodide build, cannot work there. Studio's free-tier validation refuses these.
    workers: str = ""

    @property
    def secret_fields(self) -> Tuple[str, ...]:
        """The class's SECRET_FIELDS: ProviderSet reads each from the environment."""
        return tuple(secret.name for secret in self.secrets)


@dataclass(frozen=True)
class ProviderKindSpec:
    """One provider set of a module: a registry, its kirak.json location and env prefix.

    Most modules have one; notifications has one per channel, vector one per category.
    """

    name: str                    # "" for a module's only kind, else "email", "store", ...
    registry_kind: str           # ProviderRegistry.kind, e.g. "payments", "notifications_email"
    manifest_path: str           # where the set lives in kirak.json, e.g. "notifications.email"
    env_prefix: str              # e.g. "KIRAK_NOTIFICATION_EMAIL"
    providers: Tuple[ProviderSpec, ...] = ()
    # False where every call names its instance (integrations): kirak.json then has no
    # default_provider for the set.
    has_default: bool = True

    @property
    def entry_point_group(self) -> str:
        return f"kirak.{self.registry_kind}_providers"


@dataclass(frozen=True)
class EnvVarSpec:
    """An environment variable Kirak itself reads (provider secrets are derived from
    ProviderSpec.secrets instead)."""

    name: str
    purpose: str
    required: bool = False
    secret: bool = True
    default: Optional[str] = None
    # (kirak.json dotted path, value): also required when that setting has that value, e.g.
    # ("scheduler.mode", "tick"). A setting left out has its default, which never matches.
    required_when: Optional[Tuple[str, Any]] = None
    format: str = HEX      # HEX, FERNET or KEYRING


@dataclass(frozen=True)
class HookEventSpec:
    """A hook event a module fires besides before_/after_ its operations."""

    name: str
    fires: str       # when it runs
    receives: str    # what the handler gets


@dataclass(frozen=True)
class ErrorCodeSpec:
    """A stable `error` value of the error envelope that API callers can branch on."""

    code: str
    status: Optional[int]   # None when the status varies
    meaning: str


@dataclass(frozen=True)
class ParamSpec:
    """One key of a module operation's params dict."""

    name: str
    type: str                        # JSON Schema type: STRING, INTEGER, NUMBER, BOOLEAN, ARRAY, OBJECT
    description: str
    required: bool = False
    enum: Tuple[str, ...] = ()
    format: Optional[str] = None     # JSON Schema format: "email", "date-time", "uri"; "binary" for raw bytes
    items: Optional[str] = None      # type of each item of an ARRAY
    or_boolean: bool = False         # takes true or false as well as `type`
    default: Any = None
    providers: Tuple[str, ...] = ()  # provider types that read it; () means every provider
    # An instance name of the provider set at this kirak.json path (ProviderKindSpec.manifest_path), e.g.
    # "payments": openapi.json lists the app's configured names as its enum.
    instances: str = ""


@dataclass(frozen=True)
class OperationSpec:
    """A module operation: kirak.<module>.<name>(params). Fires before_<name> and after_<name>."""

    name: str
    description: str
    params: Tuple[ParamSpec, ...] = ()
    effect: str = READ
    # False when the operation is not called by an app or a model with JSON arguments
    # (provider webhooks, raw file uploads, request-bound browser flows), or when its
    # arguments or result carry a credential (password, token, one-time code, API key), which
    # must not pass through a model's context.
    tool_safe: bool = True
    # True when it also takes keys its params do not list (ai.run_agent: the agent's own
    # input_schema fields), so the params check (kirak/core/param_check.py) does not refuse them.
    additional_params: bool = False
    # Which providers support it, when not all do: a capability mixin every supporting
    # provider implements, or fixed provider types. At most one of the two.
    capability: Optional[str] = None
    providers: Tuple[str, ...] = ()
    # JSON Schema of the result envelope's `data`, when the module builds it the same way for
    # every provider; None where a provider's answer decides the shape.
    result: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ModuleSpec:
    """A module that kirak.json can enable under "modules" (auth is always on)."""

    name: str
    summary: str
    pip_extra: Optional[str] = None
    install_check: Optional[str] = None
    always_enabled: bool = False
    manifest_section: Optional[str] = None   # key in kirak.json, schema from manifest.schema.json
    models_file: Optional[str] = None        # bundled models file, relative to the kirak package
    hook_model: Optional[str] = None         # model name hooks are registered on
    operations: Tuple[OperationSpec, ...] = ()
    extra_hook_events: Tuple[HookEventSpec, ...] = ()
    provider_kinds: Tuple[ProviderKindSpec, ...] = ()
    env_vars: Tuple[EnvVarSpec, ...] = ()    # read when the module is enabled
    # For callers of the module's HTTP routes (GET /docs): the few things an agent would get
    # wrong without being told, and the kirak.json settings worth stating with their values.
    api_notes: Tuple[str, ...] = ()
    api_settings: Tuple[str, ...] = ()
    error_codes: Tuple[ErrorCodeSpec, ...] = ()   # the module's own codes, beyond CORE_ERROR_CODES
    # True when the routes serve operators and tooling (admin role, operator keys), not app
    # clients; GET /docs lists them under System APIs.
    system_api: bool = False


@dataclass(frozen=True)
class AIModelProviderSpec:
    """A model provider agents can name as "<prefix>:<model>"."""

    name: str
    prefixes: Tuple[str, ...]
    pip_extra: str
    install_check: str
    api_key_env: Tuple[str, ...]   # read by the provider's SDK, not by Kirak
    website: Optional[str] = None


@dataclass(frozen=True)
class LifecycleCallbackSpec:
    name: str
    signature: str
    fires: str
    passed_to: str


@dataclass(frozen=True)
class ResourceSpec:
    """An official SDK or coding-agent integration that GET /docs points agents to."""

    name: str
    url: Optional[str] = None   # None: not published yet, so not shown


# ProviderRegistry's built-in table entry: ("package.module:ClassName", pip extra or None).
BuiltinTableEntry = Tuple[str, Optional[str]]
