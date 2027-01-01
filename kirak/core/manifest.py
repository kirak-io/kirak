# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak.json manifest -- framework-level settings loaded at startup.

kirak.json is REQUIRED. Every Kirak project must have a kirak.json file in
the project root: the directory the app is started from, next to main.py. Run
`kirak new <name>` to scaffold a project with a starter kirak.json.

Non-secret configuration belongs in kirak.json.
Secrets (keys, passwords, tokens, connection strings) belong in .env.

Usage:
    from kirak.core.manifest import load_manifest
    manifest = load_manifest()
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from kirak import schemas

logger = logging.getLogger("kirak.manifest")

DEFAULT_MANIFEST_FILENAME = "kirak.json"
# Optional file next to kirak.json, merged over it. Holds the values that differ per
# environment (database host, base_url, CORS origins) so kirak.json stays the same everywhere.
LOCAL_OVERRIDE_FILENAME = "kirak.local.json"
# The lowest bcrypt cost a password hash uses; a lower auth.bcrypt_rounds is raised to it.
MIN_BCRYPT_ROUNDS = 10


# ---------------------------------------------------------------------------
# Section dataclasses -- one per module / top-level group
# ---------------------------------------------------------------------------

@dataclass
class CorsManifest:
    enabled: bool = True
    allow_credentials: bool = True
    allow_methods: List[str] = field(default_factory=lambda: ["*"])
    allow_headers: List[str] = field(default_factory=lambda: ["*"])
    origins: List[str] = field(default_factory=list)
    allow_origin_regex: Optional[str] = None


@dataclass
class DocsManifest:
    # GET <path>: the API described for AI agents (kirak/docs). enabled: false registers no route.
    enabled: bool = True
    path: str = "/docs"
    public: bool = True


@dataclass
class RoutesManifest:
    # URL paths of Kirak's routers. auth_prefix None keeps "/auth"; a module missing from
    # module_prefixes keeps "/<module slug>".
    crud_prefix: str = ""
    auth_prefix: Optional[str] = None
    module_prefixes: Dict[str, str] = field(default_factory=dict)


@dataclass
class OpenAPIManifest:
    # GET /openapi.json, expanded per model. enabled: false registers no route.
    enabled: bool = True
    public: bool = True


@dataclass
class SdkManifest:
    # The client types file of `kirak gen types`; `kirak run` refreshes it. The app does not read it.
    types: str = ""
    register: bool = True


# Social login settings that are not secrets, per provider; declared with the auth module.
from kirak.catalog.specs.auth import GENERIC_SOCIAL_FIELDS, SOCIAL_PROVIDER_FIELDS  # noqa: E402


@dataclass
class AuthManifest:
    jwt_algorithm: str = "HS256"
    # Neither set: 15 minutes (kirak.auth.utils.jwt.access_token_expire_seconds). Minutes wins over hours.
    access_token_expire_hours: Optional[int] = None
    access_token_expire_minutes: Optional[int] = None
    refresh_token_expire_days: int = 14
    # A rotated refresh token presented again within this window is a retry, not a theft.
    refresh_token_reuse_interval_seconds: int = 10
    cookie_name: str = ""
    # When set, the refresh token is only an HttpOnly cookie of this name, never in a response body.
    refresh_cookie_name: str = ""
    cookie_domain: str = ""
    social_providers: List[str] = field(default_factory=list)
    # Provider name -> {client_id, redirect_uri, ...}; see SOCIAL_PROVIDER_FIELDS
    social: Dict[str, Dict[str, str]] = field(default_factory=dict)
    forgot_password_page_url: str = ""
    verify_email_page_url: str = ""
    # Exact URLs a browser social sign-in may return to with a one-time code (app schemes,
    # web pages); empty means sign-ins answer with JSON only.
    redirect_urls: List[str] = field(default_factory=list)
    bcrypt_rounds: int = 12
    password_complexity: bool = True
    # "closed": the sign-up routes (register, a first code or social sign-in) create no account.
    registration: str = "open"
    # Channels a user may sign in by with a one-time code (POST /auth/request-otp): sms, email.
    code_sign_in: List[str] = field(default_factory=lambda: ["sms"])
    # Time between closing an account and deleting its data: immediate, 24h or 30d.
    account_close_window: str = "30d"
    # A user who closed their own account may reopen it at sign-in until its purge_at.
    account_reopen: bool = True
    # Where auth emails go when the app has no email provider (with KIRAK_AUTH_EMAIL_RELAY_TOKEN).
    email_relay_url: str = ""

    def __post_init__(self):
        # A cheaper hash is cheaper to crack once the password table leaks, so a lower value is raised.
        if self.bcrypt_rounds < MIN_BCRYPT_ROUNDS:
            logger.warning("auth.bcrypt_rounds %s is below %s; using %s",
                           self.bcrypt_rounds, MIN_BCRYPT_ROUNDS, MIN_BCRYPT_ROUNDS)
            self.bcrypt_rounds = MIN_BCRYPT_ROUNDS


@dataclass
class DatabaseManifest:
    """Database connection settings. Only the password is a secret (DB_PASSWORD)."""

    type: str = "mysql"
    host: str = "localhost"
    port: Optional[int] = None  # None means the default port of the type
    name: str = ""
    user: str = "root"
    pool_min: int = 1
    pool_max: int = 10
    pool_recycle_seconds: int = 3600


@dataclass
class BrandingManifest:
    """Appearance of Kirak's built-in emails and pages."""

    logo: str = ""
    support_email: str = ""
    website_url: str = ""
    login_url: str = ""
    primary_bg_color: str = "#000000"
    secondary_bg_color: str = "#E7054C"
    primary_text_color: str = "#000000"
    secondary_text_color: str = "#FFFFFF"


@dataclass
class RateLimitManifest:
    enabled: bool = True
    default_max_requests: int = 100
    default_window_seconds: int = 60
    trusted_proxy_ips: List[str] = field(default_factory=list)
    # A header the trusted proxy sets to the client's IP (e.g. cf-connecting-ip); "" reads X-Forwarded-For only
    client_ip_header: str = ""


@dataclass
class RedisManifest:
    # Start of every Redis key Kirak writes; unique per app when apps share a Redis database
    key_prefix: str = "kirak"


@dataclass
class CacheManifest:
    enabled: bool = False          # opt-in at the framework level for V1
    default_ttl_seconds: int = 60


@dataclass
class ProvidersManifest:
    """Shape shared by every provider-backed module section in kirak.json."""

    default_provider: Optional[str] = None
    providers: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class NotificationsManifest:
    email_from_address: Optional[str] = None
    email_from_name: Optional[str] = None
    sms_from_number: Optional[str] = None
    attachment_base_path: Optional[str] = None
    # One provider set per channel: {"default_provider": ..., "providers": {...}}
    email: Dict[str, Any] = field(default_factory=dict)
    sms: Dict[str, Any] = field(default_factory=dict)
    push: Dict[str, Any] = field(default_factory=dict)
    im: Dict[str, Any] = field(default_factory=dict)
    webhook: Dict[str, Any] = field(default_factory=dict)
    # Event types users set preferences for, by name; empty: event_type is a free-form label
    event_types: Dict[str, Any] = field(default_factory=dict)


@dataclass
class StorageManifest(ProvidersManifest):
    image_allowed_types: str = "jpg,jpeg,png,webp,gif"
    image_max_size: str = "5mb"
    image_compress_quality: int = 85
    image_max_width: int = 2000
    image_max_height: int = 2000
    file_allowed_types: str = "pdf,doc,docx,xls,xlsx,csv,txt,zip"
    file_max_size: str = "10mb"
    default_thumbnails: Optional[str] = None
    thumbnail_mode: str = "sync"
    # Lifetime of a signed URL (seconds) for a private instance when get_url is called
    # without an explicit expires.
    signed_url_ttl: int = 3600


SCHEDULER_MODE_LOOPS = "loops"
SCHEDULER_MODE_TICK = "tick"
SCHEDULER_DEFAULT_JOB_TIMEOUT_S = 3600
# A tick's budget is at most 25 s and a paid request times out at 30 s, so a tick-mode job
# must be able to finish inside 20 s. Longer jobs need Cloud Run Jobs, which are deferred.
TICK_MAX_JOB_TIMEOUT_S = 20


@dataclass
class SchedulerManifest(ProvidersManifest):
    # loops: the process runs its own cron and queue loops. tick: no background loops; an external
    # caller drives the scheduler through POST /_kirak/scheduler/tick (the instance may sleep between calls)
    mode: str = SCHEDULER_MODE_LOOPS
    # tick mode only: the shortest gap between two firings of a cron, code or runtime. The
    # default is the paid floor; a host can set a longer one.
    min_interval_seconds: int = 900
    # tick mode only: POSTed {"next_due": T} after each schedule or enqueue write, with the tick
    # token. Empty: no notify.
    next_due_webhook_url: str = ""
    poll_interval: int = 5
    concurrency: int = 4
    default_queue: str = "default"
    # Extra queues to consume besides default_queue
    queues: List[str] = field(default_factory=list)
    # Seconds a job may run before the worker stops it; a job still running well past this
    # is treated as orphaned by a crashed worker and put back in the queue. Unset: the mode's
    # default, resolved in __post_init__ so every reader sees a number
    job_timeout: Optional[float] = None
    # Tick mode only: most jobs one tick starts, whatever budget is left. None: no cap. Serverless
    # hosts set it to bound CPU per request, which the clock budget does not measure
    max_jobs_per_tick: Optional[int] = None
    max_retries: int = 3
    retry_backoff: int = 60
    # Days a finished (done / failed) job is kept before it is removed; 0 keeps them forever
    job_retention_days: int = 7

    def __post_init__(self) -> None:
        if self.job_timeout is None:
            self.job_timeout = (
                TICK_MAX_JOB_TIMEOUT_S if self.mode == SCHEDULER_MODE_TICK else SCHEDULER_DEFAULT_JOB_TIMEOUT_S
            )


MONITORING_SINK_SQLITE = "sqlite"
MONITORING_SINK_STDOUT = "stdout"


@dataclass
class MonitoringManifest:
    sinks: List[str] = field(default_factory=lambda: [MONITORING_SINK_SQLITE])
    db_path: str = "var/kirak/metrics.db"
    batch_interval_seconds: int = 5
    retention_days: int = 7
    audit_retention_days: int = 30
    sample_rate: float = 1.0
    slow_request_threshold_ms: int = 500
    max_db_size_mb: int = 200
    queue_max_size: int = 10_000
    log_capture_level: str = "WARNING"
    log_queue_max_size: int = 5_000


@dataclass
class AIManifest:
    # pydantic-ai model string: "provider:model-name", e.g. "anthropic:claude-haiku-4-5-20251001"
    # Must be set in kirak.json -> ai -> default_model or passed per-request.
    default_model: Optional[str] = None
    conversation_ttl_seconds: int = 3600
    # Token threshold at which compaction triggers. None disables compaction entirely.
    compaction_token_threshold: Optional[int] = 150_000
    # Read timeout (seconds) for each provider call. A hung provider fails after this
    # instead of pydantic-ai's 600s default; total run length is bounded by max_turns.
    request_timeout_seconds: int = 60
    # USD per 1M tokens by model string, for models genai-prices does not price:
    # {"openai-chat:google.gemma-4-31b": {"input": 0.14, "output": 0.40, "cache_read": ...}}
    model_prices: Dict[str, Dict[str, float]] = field(default_factory=dict)


@dataclass
class IntegrationsManifest:
    # Provider instances (oauth2, api_key) by name; see kirak/catalog/specs/integrations.py.
    # No default_provider: every call names its integration.
    providers: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass
class PaymentsManifest(ProvidersManifest):
    # Defaults for every provider instance; an instance entry can override them.
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None
    require_auth: bool = True
    # ensure_plan creates billable objects at the gateway, so it is opt-in.
    plan_catalog: bool = False


@dataclass
class VectorManifest:
    # One provider set per category: {"default_provider": ..., "providers": {...}}
    store: Dict[str, Any] = field(default_factory=dict)
    embedding: Dict[str, Any] = field(default_factory=dict)


@dataclass
class MCPOAuthManifest:
    """Sign-in to the app's MCP servers with OAuth (kirak/auth/oauth_server/)."""

    enabled: bool = False
    # The app's own sign-in and consent page; empty means Kirak's (/oauth/sign-in)
    login_page_url: str = ""
    # "closed": only clients added with `kirak mcp oauth-client add` may connect
    registration: str = "open"
    access_token_minutes: int = 60
    refresh_token_days: int = 30


@dataclass
class MCPManifest:
    # Host names the MCP endpoints accept; empty means base_url's host (kirak/mcp/server.py)
    allowed_hosts: List[str] = field(default_factory=list)
    oauth: MCPOAuthManifest = field(default_factory=MCPOAuthManifest)

    def __post_init__(self):
        if isinstance(self.oauth, dict):
            self.oauth = MCPOAuthManifest(**self.oauth)


# ---------------------------------------------------------------------------
# Top-level manifest dataclass
# ---------------------------------------------------------------------------

@dataclass
class KirakManifest:
    """Parsed and validated contents of kirak.json."""

    # The Kirak version the project's files are written for; read by `kirak upgrade` only
    kirak_version: str = ""
    # The API's own version, title and description, published in openapi.json and /docs
    version: str = "1.0.0"
    title: str = "Kirak API"
    description: str = ""
    log_level: str = "INFO"
    log_path: str = "logs"
    # "file" (kirak.log in log_path), "stdout" (text lines on stdout, no file) or "both"
    log_output: str = "file"
    # "text" (DEFAULT_LOG_FORMAT, the default) or "json" (one JSON object per line with a
    # severity field, for Cloud Logging and similar collectors). Only affects stdout output.
    log_format: str = "text"
    log_max_size_mb: int = 5
    log_backup_count: int = 1
    assets_path: Optional[str] = None
    strict_access: bool = False
    # Strict-Transport-Security; only for an app served over HTTPS
    hsts: bool = False
    hook_timeout_seconds: float = 5.0
    # Name shown in OTP texts and as the authenticator app issuer
    project_name: str = ""
    # Public base URL of the app, for links in emails and social login callbacks
    base_url: str = ""
    # Records per chunk for bulk delete and destroy
    bulk_chunk_size: int = 500
    # Largest request body in MB, except the storage upload routes (image_max_size / file_max_size)
    max_body_mb: int = 10
    modules: List[str] = field(default_factory=list)

    database: DatabaseManifest = field(default_factory=DatabaseManifest)
    branding: BrandingManifest = field(default_factory=BrandingManifest)
    cors: CorsManifest = field(default_factory=CorsManifest)
    docs: DocsManifest = field(default_factory=DocsManifest)
    routes: RoutesManifest = field(default_factory=RoutesManifest)
    openapi: OpenAPIManifest = field(default_factory=OpenAPIManifest)
    sdk: SdkManifest = field(default_factory=SdkManifest)
    auth: AuthManifest = field(default_factory=AuthManifest)
    rate_limit: RateLimitManifest = field(default_factory=RateLimitManifest)
    redis: RedisManifest = field(default_factory=RedisManifest)
    cache: CacheManifest = field(default_factory=CacheManifest)
    notifications: NotificationsManifest = field(default_factory=NotificationsManifest)
    storage: StorageManifest = field(default_factory=StorageManifest)
    scheduler: SchedulerManifest = field(default_factory=SchedulerManifest)
    monitoring: MonitoringManifest = field(default_factory=MonitoringManifest)
    ai: AIManifest = field(default_factory=AIManifest)
    payments: PaymentsManifest = field(default_factory=PaymentsManifest)
    integrations: IntegrationsManifest = field(default_factory=IntegrationsManifest)
    vector: VectorManifest = field(default_factory=VectorManifest)
    mcp: MCPManifest = field(default_factory=MCPManifest)
    hooks: Dict[str, Any] = field(default_factory=dict)
    custom: Dict[str, Any] = field(default_factory=dict)

    _path: Optional[Path] = field(default=None, repr=False, compare=False)

    @property
    def loaded(self) -> bool:
        return self._path is not None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def find_social_settings(social: Dict[str, Dict[str, str]], provider: str) -> Dict[str, str]:
    """The auth.social block of a provider; hyphens and underscores in the name are interchangeable."""
    wanted = provider.replace("-", "_").lower()
    for name, settings in social.items():
        if name.replace("-", "_").lower() == wanted:
            return settings
    return {}


def _validate(data: Dict[str, Any], path: Path) -> None:
    # The schema (kirak/schemas/manifest.schema.json), social settings and redirect URLs;
    # every problem is reported, one per line.
    from kirak.core.problems import WARNING
    from kirak.validation.manifest import check_manifest_basic

    problems = check_manifest_basic(data, str(path))
    for problem in problems:
        if problem.severity == WARNING:
            logger.warning("kirak.json (%s): %s", path, problem.message)
    errors = [problem for problem in problems if problem.severity != WARNING]
    if not errors:
        return
    lines = []
    for problem in errors:
        where = f" (at '{problem.path}')" if problem.code.startswith("schema_") and problem.path else ""
        lines.append(f"kirak.json validation failed ({path}): {problem.message}{where}")
    raise ValueError("\n".join(lines))


def _build_manifest(raw: Dict[str, Any], path: Path) -> KirakManifest:
    def _section(cls, key):
        data = raw.get(key) or {}
        valid = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in valid})

    return KirakManifest(
        kirak_version=str(raw.get("kirak_version", "")),
        version=str(raw.get("version", "1.0.0")),
        title=str(raw.get("title") or "Kirak API"),
        description=str(raw.get("description", "")),
        log_level=str(raw.get("log_level", "INFO")),
        log_path=str(raw.get("log_path", "logs")),
        log_output=str(raw.get("log_output", "file")),
        log_format=str(raw.get("log_format", "text")),
        log_max_size_mb=int(raw.get("log_max_size_mb", 5)),
        log_backup_count=int(raw.get("log_backup_count", 1)),
        strict_access=bool(raw.get("strict_access", False)),
        hsts=bool(raw.get("hsts", False)),
        hook_timeout_seconds=float(raw.get("hook_timeout_seconds", 5.0)),
        project_name=str(raw.get("project_name", "")),
        base_url=str(raw.get("base_url", "")).rstrip("/"),
        bulk_chunk_size=int(raw.get("bulk_chunk_size", 500)),
        max_body_mb=int(raw.get("max_body_mb", 10)),
        assets_path=raw.get("assets_path"),
        modules=list(raw.get("modules", [])),
        database=_section(DatabaseManifest, "database"),
        branding=_section(BrandingManifest, "branding"),
        cors=_section(CorsManifest, "cors"),
        docs=_section(DocsManifest, "docs"),
        routes=_section(RoutesManifest, "routes"),
        openapi=_section(OpenAPIManifest, "openapi"),
        sdk=_section(SdkManifest, "sdk"),
        auth=_section(AuthManifest, "auth"),
        rate_limit=_section(RateLimitManifest, "rate_limit"),
        redis=_section(RedisManifest, "redis"),
        cache=_section(CacheManifest, "cache"),
        notifications=_section(NotificationsManifest, "notifications"),
        storage=_section(StorageManifest, "storage"),
        scheduler=_section(SchedulerManifest, "scheduler"),
        monitoring=_section(MonitoringManifest, "monitoring"),
        ai=_section(AIManifest, "ai"),
        payments=_section(PaymentsManifest, "payments"),
        integrations=_section(IntegrationsManifest, "integrations"),
        vector=_section(VectorManifest, "vector"),
        mcp=_section(MCPManifest, "mcp"),
        hooks=dict(raw.get("hooks", {})),
        custom=dict(raw.get("custom", {})),
        _path=path,
    )


# ---------------------------------------------------------------------------
# Public loader
# ---------------------------------------------------------------------------

def _merge_override(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Objects merge key by key; every other value (lists included) is replaced."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_override(merged[key], value)
            continue
        merged[key] = value
    return merged


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path.name} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} ({path}) must contain a JSON object")
    return data


def load_manifest(root: Optional[Path] = None) -> KirakManifest:
    """
    Read kirak.json from the project root and return a populated KirakManifest.

    The project root is the directory the app is started from (where main.py is), or
    "root" when given. A kirak.local.json next to kirak.json, when present, is merged over
    it before validation.

    Raises:
        FileNotFoundError: If the project root has no kirak.json. kirak.json is required.
        ValueError: If the file contains invalid JSON or fails schema validation.
    """
    candidate = Path(root or Path.cwd()) / DEFAULT_MANIFEST_FILENAME
    if not candidate.exists():
        raise FileNotFoundError(
            f"kirak.json not found in {candidate.parent}. Every Kirak project requires a kirak.json "
            "in its root, next to main.py; start the app from that directory.\n"
            "Run `kirak new <project-name>` to scaffold a new project with kirak.json."
        )

    logger.info("Loading manifest from %s", candidate)
    raw = schemas.strip_schema_key(_read_json(candidate))

    override_path = candidate.with_name(LOCAL_OVERRIDE_FILENAME)
    if override_path.exists():
        logger.info("Merging %s over %s", override_path.name, candidate.name)
        raw = _merge_override(raw, schemas.strip_schema_key(_read_json(override_path)))

    _validate(raw, candidate)
    raw = _with_integration_types(raw, candidate)
    return _build_manifest(raw, candidate)


def _with_integration_types(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """An integration that names a profile may leave out `type`; it is filled from the profile here, before
    the provider set reads it."""
    from kirak.integrations.profile_files import fill_instance_types

    filled, problems = fill_instance_types(raw, path.parent)
    if problems:
        raise ValueError("\n".join(f"kirak.json validation failed ({path}): {p.message}" for p in problems))
    return filled
