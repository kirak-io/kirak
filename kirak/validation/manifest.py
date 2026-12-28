# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Checks of kirak.json (merged with kirak.local.json): every problem, not just the first.

check_manifest(data) is what startup runs (kirak.core.manifest.load_manifest): the JSON
Schema, social login settings. With extra=True, `kirak validate` adds what
startup checks later, while modules and providers are set up (enabled modules, provider
sets, database settings, social login names), and what it does not check at all (unknown
or missing provider settings, secrets written in kirak.json, extras not installed).
"""
from __future__ import annotations

import ipaddress
import os
from typing import Any, Dict, Iterable, List, Optional, Set
from urllib.parse import urlsplit

from kirak import schemas
from kirak.core.problems import Problem, error, warning
from kirak.validation.models import schema_code

MANIFEST_FILE = "kirak.json"

SOCIAL_SETTING_NOT_ALLOWED = "social_setting_not_allowed"
UNKNOWN_MODULE = "unknown_module"
MODULE_NOT_INSTALLED = "module_not_installed"
DATABASE_NAME_MISSING = "database_name_missing"
DATABASE_POOL = "database_pool"
NO_PROVIDERS = "no_providers"
DEFAULT_PROVIDER_MISSING = "default_provider_missing"
DEFAULT_PROVIDER_UNKNOWN = "default_provider_unknown"
RESERVED_PROVIDER_KEY = "reserved_provider_key"
UNKNOWN_PROVIDER_TYPE = "unknown_provider_type"
PROVIDER_NOT_INSTALLED = "provider_not_installed"
PROVIDER_SETTING_MISSING = "provider_setting_missing"
UNKNOWN_PROVIDER_SETTING = "unknown_provider_setting"
SECRET_IN_MANIFEST = "secret_in_manifest"
SINGLE_DATABASE_SCHEDULER = "single_database_scheduler"
STORAGE_VISIBILITY_INVALID = "storage_visibility_invalid"
INTEGRATION_URL_NOT_HTTPS = "integration_url_not_https"
INTEGRATION_SCOPE_ON_API_KEY = "integration_scope_on_api_key"
INTEGRATION_KEY_OWNER_INVALID = "integration_key_owner_invalid"
INTEGRATION_KEYRING_MISSING = "integration_keyring_missing"
STORAGE_SIGNING_KEY_MISSING = "storage_signing_key_missing"
UNKNOWN_SOCIAL_PROVIDER = "unknown_social_provider"
SOCIAL_PROVIDER_NOT_INSTALLED = "social_provider_not_installed"
SOCIAL_CREDENTIALS_MISSING = "social_credentials_missing"
SOCIAL_PROVIDER_NO_REDIRECT = "social_provider_no_redirect"
INVALID_REDIRECT_URL = "invalid_redirect_url"
RATE_LIMIT_DISABLED = "rate_limit_disabled"
INVALID_TRUSTED_PROXY = "invalid_trusted_proxy"
INVALID_OAUTH_URL = "invalid_oauth_url"
OAUTH_BASE_URL_MISSING = "oauth_base_url_missing"

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Provider sets that must not be empty when their module is enabled (ProviderSet required=True).
_REQUIRED_SETS = {"payments", "scheduler", "storage"}
# Keys Kirak adds to every provider config ("type" is the one users write).
_RESERVED_PROVIDER_KEYS = {"name"}
# Keys every provider instance may carry besides its type's own settings.
_COMMON_PROVIDER_KEYS = {"type"}


def _schema(data: Dict[str, Any], file: str) -> List[Problem]:
    errors = sorted(schemas.iter_errors("manifest", data), key=lambda e: list(map(str, e.absolute_path)))
    problems = []
    for e in errors:
        path = schemas.error_path(e)
        problems.append(error(schema_code(e.validator), e.message, file, "" if path == "root" else path))
    return problems


def _social_fields(data: Dict[str, Any], file: str) -> List[Problem]:
    from kirak.catalog.specs.auth import social_settings

    from kirak.auth.social.settings import backend_for_block, backend_manifest_settings, setting_prefix

    social = (data.get("auth") or {}).get("social") or {}
    problems = []
    for provider, settings in social.items():
        if not isinstance(settings, dict):
            continue  # the schema reports it
        secrets: Dict[str, str] = {}
        backend = backend_for_block(provider)
        allowed = list(social_settings(provider, backend.protocol if backend is not None else ""))
        if backend is not None:
            keys, secret_settings = backend_manifest_settings(backend)
            allowed += sorted(k for k in keys if k not in allowed)
            secrets = {s.lower(): setting_prefix(backend.name) + s for s in secret_settings}
        for key in sorted(k for k in settings if k in secrets):
            # No "secret: ..." wording: the CLI masks text shaped like a key-value secret.
            problems.append(error(SOCIAL_SETTING_NOT_ALLOWED, (
                f"auth.social.{provider}.{key} does not belong in kirak.json. Remove it and set "
                f"{secrets[key]} in the environment."
            ), file, f"auth.social.{provider}.{key}"))
        bad = sorted(k for k in settings if k not in allowed and k not in secrets)
        if bad:
            problems.append(error(SOCIAL_SETTING_NOT_ALLOWED, (
                f"auth.social.{provider} does not accept {', '.join(bad)}; allowed: {', '.join(allowed)}. "
                "Secrets stay in the environment."
            ), file, f"auth.social.{provider}"))
    return problems


def _rate_limit_disabled(data: Dict[str, Any], file: str) -> List[Problem]:
    rl = data.get("rate_limit")
    if isinstance(rl, dict) and rl.get("enabled") is False:
        return [warning(RATE_LIMIT_DISABLED, (
            "rate_limit.enabled is false: the model (CRUD and GraphQL), auth and MCP server rate limits "
            "are off; the AI, storage, payments and integrations cost limits stay on. Do not deploy with "
            "rate limiting disabled."
        ), file, "rate_limit.enabled")]
    return []


def _redirect_url_problem(url: str) -> Optional[str]:
    """Why an auth.redirect_urls entry cannot be used, or None. Entries are matched exactly,
    so a wildcard or a query would never match and is a mistake."""
    parsed = urlsplit(url)
    if not parsed.scheme or not (parsed.netloc or parsed.path):
        return "is not an absolute URL (https://... or an app scheme such as com.example.app://auth)"
    if parsed.query or parsed.fragment or "*" in url:
        return "must not have a query, fragment or wildcard; entries are matched exactly"
    if parsed.scheme == "http" and parsed.hostname not in _LOCAL_HOSTS:
        return "uses plain http; use https (http is accepted only for localhost)"
    return None


def _redirect_urls(data: Dict[str, Any], file: str) -> List[Problem]:
    urls = (data.get("auth") or {}).get("redirect_urls") or []
    problems = []
    for index, url in enumerate(urls):
        reason = _redirect_url_problem(url)
        if reason:
            problems.append(error(INVALID_REDIRECT_URL, f"auth.redirect_urls entry '{url}' {reason}.",
                                  file, f"auth.redirect_urls.{index}"))
    return problems


def _oauth_settings(data: Dict[str, Any]) -> Dict[str, Any]:
    """The mcp.oauth block when it is switched on, else {}."""
    settings = (data.get("mcp") or {}).get("oauth") or {}
    return settings if settings.get("enabled") else {}


def _web_url_problem(url: str) -> Optional[str]:
    """Why a URL cannot be used for an OAuth sign-in, or None."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.fragment:
        return "is not an absolute https URL without a fragment"
    if parsed.scheme == "http" and parsed.hostname not in _LOCAL_HOSTS:
        return "uses plain http; OAuth needs https (http is accepted only for localhost)"
    return None


def _mcp_oauth(data: Dict[str, Any], file: str) -> List[Problem]:
    settings = _oauth_settings(data)
    if not settings:
        return []
    problems = []
    for value, path in ((settings.get("login_page_url"), "mcp.oauth.login_page_url"),
                        (data.get("base_url"), "base_url")):
        reason = _web_url_problem(value) if value else None
        if reason:
            problems.append(error(INVALID_OAUTH_URL, f"{path} '{value}' {reason}; mcp.oauth is enabled.", file, path))
    return problems


def _mcp_oauth_base_url(data: Dict[str, Any], file: str) -> List[Problem]:
    if not _oauth_settings(data) or data.get("base_url"):
        return []
    return [error(OAUTH_BASE_URL_MISSING, (
        "mcp.oauth is enabled, but base_url is not set: it is the address OAuth clients sign in at. "
        "Set base_url to the app's public URL."
    ), file, "base_url")]


def _trusted_proxies(data: Dict[str, Any], file: str) -> List[Problem]:
    entries = (data.get("rate_limit") or {}).get("trusted_proxy_ips") or []
    problems = []
    for index, entry in enumerate(entries):
        try:
            ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError:
            problems.append(error(INVALID_TRUSTED_PROXY, (
                f"rate_limit.trusted_proxy_ips entry '{entry}' is not an IP address or CIDR range "
                "(for example 10.0.0.5 or 173.245.48.0/20)."
            ), file, f"rate_limit.trusted_proxy_ips.{index}"))
    return problems


def check_manifest_basic(data: Dict[str, Any], file: str = MANIFEST_FILE) -> List[Problem]:
    """What load_manifest() checks: the schema, social login settings, redirect URLs and trusted proxies."""
    problems = _schema(data, file)
    if problems:
        return problems + _rate_limit_disabled(data, file)
    return (_social_fields(data, file) + _redirect_urls(data, file) + _mcp_oauth(data, file)
            + _trusted_proxies(data, file)
            + _rate_limit_disabled(data, file))


# ---------------------------------------------------------------------------
# Extra checks (kirak validate)
# ---------------------------------------------------------------------------

def _enabled_modules(data: Dict[str, Any], extras: Optional[Set[str]], file: str) -> tuple:
    from kirak.catalog import assemble, specs

    problems = []
    enabled = []
    modules = data.get("modules") or []
    if not isinstance(modules, list):
        return enabled, problems
    for name in modules:
        spec = specs.MODULES_BY_NAME.get(str(name).lower().strip())
        if spec is None or spec.always_enabled:
            known = ", ".join(m.name for m in specs.MODULES if not m.always_enabled)
            problems.append(error(UNKNOWN_MODULE, f"Unknown module '{name}'. Modules: {known}", file, "modules"))
            continue
        if not assemble.is_installed(spec.pip_extra, spec.install_check, extras):
            problems.append(error(MODULE_NOT_INSTALLED, (
                f"Module '{spec.name}' is enabled but not installed: {assemble.install_hint(spec.pip_extra)}"
            ), file, "modules"))
        enabled.append(spec)
    return enabled, problems


def _database(data: Dict[str, Any], file: str) -> List[Problem]:
    database = data.get("database") or {}
    problems = []
    if not database.get("name"):
        problems.append(error(DATABASE_NAME_MISSING, "database.name is required; set it to your database name.",
                              file, "database.name"))
    pool_min, pool_max = database.get("pool_min", 1), database.get("pool_max", 10)
    if isinstance(pool_min, int) and isinstance(pool_max, int) and pool_min > pool_max:
        problems.append(error(DATABASE_POOL, f"database.pool_min ({pool_min}) must not exceed database.pool_max ({pool_max}).",
                              file, "database.pool_min"))
    return problems


def _database_driver(data: Dict[str, Any], extras: Optional[Set[str]], file: str) -> List[Problem]:
    from kirak.catalog.project import DATABASE_DRIVER_NOT_INSTALLED, missing_database_driver

    message = missing_database_driver(data, extras)
    return [error(DATABASE_DRIVER_NOT_INSTALLED, message, file, "database.type")] if message else []


def _at_path(data: Dict[str, Any], dotted: str) -> Dict[str, Any]:
    node: Any = data
    for key in dotted.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _instance_problems(kind, name: str, cfg: Dict[str, Any], extras, file: str) -> List[Problem]:
    from kirak.catalog import assemble

    where = f"{kind.manifest_path}.providers.{name}"
    problems = []
    reserved = _RESERVED_PROVIDER_KEYS & set(cfg)
    if reserved:
        problems.append(error(RESERVED_PROVIDER_KEY, f"{where} uses reserved key(s): {', '.join(sorted(reserved))}",
                              file, where))
    provider_type = cfg.get("type")
    if provider_type is None:
        # Only an integration may leave out its type (its profile sets it); the integrations check reports why
        # it could not be found.
        return problems
    by_type = {p.type: p for p in kind.providers}
    spec = by_type.get(provider_type)
    if spec is None:
        third_party = {ep.name for ep in assemble.entry_points(kind.entry_point_group)}
        if provider_type not in third_party:
            known = ", ".join(sorted(set(by_type) | third_party))
            # A warning: the app may register the type with register_provider() in
            # on_kirak_ready, which runs before startup checks provider types.
            problems.append(warning(UNKNOWN_PROVIDER_TYPE, (
                f"{where} has type '{provider_type}', which is neither built in nor added by an installed "
                f"package. Startup fails unless the app registers it with register_provider() in "
                f"on_kirak_ready. Types: {known}"
            ), file, f"{where}.type"))
        return problems

    if not assemble.is_installed(spec.pip_extra, spec.install_check, extras):
        problems.append(error(PROVIDER_NOT_INSTALLED, (
            f"{where} ({provider_type}) is not installed: {assemble.install_hint(spec.pip_extra)}"
        ), file, f"{where}.type"))
    secrets = set(spec.secret_fields)
    settings = {s.name for s in spec.settings}
    for key in sorted(set(cfg) - _COMMON_PROVIDER_KEYS - _RESERVED_PROVIDER_KEYS):
        if key in secrets:
            env_var = f"{kind.env_prefix}_{name}_{key}".upper()
            problems.append(error(SECRET_IN_MANIFEST, (
                # No "secret: ..." wording: the CLI masks text shaped like a key-value secret.
                f"{where}.{key} does not belong in kirak.json. Remove it and set {env_var} in the environment."
            ), file, f"{where}.{key}"))
        elif key not in settings:
            problems.append(warning(UNKNOWN_PROVIDER_SETTING, (
                f"{where}.{key} is not a setting of '{provider_type}' and is ignored. "
                f"Settings: {', '.join(sorted(settings)) or '(none)'}"
            ), file, f"{where}.{key}"))
    for setting in spec.settings:
        # A key written as null or "" is as unset as a missing one; the provider fails on first use
        if setting.required and _blank(cfg.get(setting.name)):
            problems.append(error(PROVIDER_SETTING_MISSING, (
                f"{where} ({provider_type}) needs '{setting.name}': {setting.description}"
            ), file, where))
    return problems


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _is_set(name: str, env_names: Optional[Set[str]]) -> bool:
    """With env_names (the names the runtime will have, e.g. from the project's .env), whether
    name is one of them; without, whether this process has it."""
    if env_names is None:
        return bool(os.getenv(name, "").strip())
    return name in env_names


def _storage_visibility(instances: Dict[str, Any], where: str, file: str,
                        env_names: Optional[Set[str]]) -> List[Problem]:
    """Each instance's visibility is public or private, and a private local instance (the
    default) has a URL signing key -- its serve route refuses every file without one."""
    from kirak.storage import signing

    problems = []
    needs_key = False
    for name, cfg in instances.items():
        if not isinstance(cfg, dict):
            continue
        visibility = cfg.get("visibility")
        if visibility is not None and str(visibility).strip().lower() not in ("public", "private"):
            problems.append(error(STORAGE_VISIBILITY_INVALID, (
                f"{where}.providers.{name}.visibility is '{visibility}'; use 'public' or 'private'"
            ), file, f"{where}.providers.{name}.visibility"))
        is_private = str(visibility or "private").strip().lower() != "public"
        if cfg.get("type") == "local" and is_private:
            needs_key = True
    has_key = _is_set(signing.SIGNING_KEY_ENV, env_names) or _is_set(signing.FALLBACK_KEY_ENV, env_names)
    if needs_key and not has_key:
        problems.append(error(STORAGE_SIGNING_KEY_MISSING, (
            f"A private local storage instance needs a URL signing key. Set {signing.SIGNING_KEY_ENV} "
            f"(or {signing.FALLBACK_KEY_ENV}) in the environment, or set \"visibility\": \"public\" to "
            f"serve its files without a signature."
        ), file, where))
    return problems


_INTEGRATION_URL_KEYS = ("base_url", "authorize_url", "token_url", "refresh_url", "revoke_url")
_INTEGRATION_KEYRING_ENV = "KIRAK_AUTH_ENCRYPTION_KEYS"


def _integration_instances(instances: Dict[str, Any], where: str, file: str,
                           env_names: Optional[Set[str]]) -> List[Problem]:
    problems = []
    if not _is_set(_INTEGRATION_KEYRING_ENV, env_names):
        problems.append(error(INTEGRATION_KEYRING_MISSING, (
            f"{where} has providers but {_INTEGRATION_KEYRING_ENV} is not set; stored tokens and keys need it"
        ), file, where))
    for name, cfg in instances.items():
        if not isinstance(cfg, dict):
            continue
        instance = f"{where}.providers.{name}"
        for key in _INTEGRATION_URL_KEYS:
            value = cfg.get(key)
            if isinstance(value, str) and not value.startswith("https://"):
                problems.append(error(INTEGRATION_URL_NOT_HTTPS, f"{instance}.{key} must be an https:// URL",
                                      file, f"{instance}.{key}"))
        if cfg.get("type") == "api_key":
            if "scope" in cfg:
                problems.append(error(INTEGRATION_SCOPE_ON_API_KEY, (
                    f"{instance}.scope is set, but an api_key integration has no scopes"
                ), file, f"{instance}.scope"))
            if cfg.get("key_owner") not in ("app", "user"):
                problems.append(error(INTEGRATION_KEY_OWNER_INVALID, (
                    f"{instance}.key_owner must be 'app' (one key from the environment) or 'user' (each user saves one)"
                ), file, f"{instance}.key_owner"))
    return problems


def _default_problems(default: Any, instances: Dict[str, Any], where: str, file: str) -> List[Problem]:
    if not default:
        return [error(DEFAULT_PROVIDER_MISSING, f"{where}.default_provider is required", file,
                      f"{where}.default_provider")]
    if default not in instances:
        return [error(DEFAULT_PROVIDER_UNKNOWN, (
            f"{where}.default_provider '{default}' is not listed in providers ({', '.join(instances)})"
        ), file, f"{where}.default_provider")]
    return []


def _provider_sets(module, data: Dict[str, Any], extras, file: str, env_names: Optional[Set[str]]) -> List[Problem]:
    problems = []
    configured_any = False
    for kind in module.provider_kinds:
        provider_set = _at_path(data, kind.manifest_path)
        instances = provider_set.get("providers") or {}
        where = kind.manifest_path
        if not instances:
            if module.name in _REQUIRED_SETS:
                problems.append(error(NO_PROVIDERS, f"No providers configured in {where}.providers", file, where))
            continue
        configured_any = True
        # A set whose calls always name their instance has no default (the schema refuses the key).
        if kind.has_default:
            problems.extend(_default_problems(provider_set.get("default_provider"), instances, where, file))
        for name, cfg in instances.items():
            if isinstance(cfg, dict):
                problems.extend(_instance_problems(kind, name, cfg, extras, file))
        if module.name == "scheduler":
            databases = [n for n, c in instances.items() if isinstance(c, dict) and c.get("type") == "database"]
            if len(databases) > 1:
                problems.append(error(SINGLE_DATABASE_SCHEDULER, (
                    f"scheduler providers: at most one 'database' provider is allowed, found {len(databases)}: "
                    f"{', '.join(databases)}"
                ), file, "scheduler.providers"))
        if module.name == "storage":
            problems.extend(_storage_visibility(instances, where, file, env_names))
        if module.name == "integrations":
            problems.extend(_integration_instances(instances, where, file, env_names))
    if module.name == "vector" and not configured_any:
        problems.append(error(NO_PROVIDERS, (
            "The vector module is enabled but has no providers: configure vector.store and/or vector.embedding"
        ), file, "vector"))
    return problems


def _social_providers(data: Dict[str, Any], file: str) -> List[Problem]:
    from kirak.auth.social.credentials import missing_settings, secret_variable
    from kirak.auth.social.discovery import find_backend, no_redirect_problem
    from kirak.core.manifest import find_social_settings

    problems = []
    social = (data.get("auth") or {}).get("social") or {}
    for name in (data.get("auth") or {}).get("social_providers") or []:
        backend = find_backend(str(name).strip().lower())
        if backend is None:
            problems.append(error(UNKNOWN_SOCIAL_PROVIDER, (
                f"Unknown social provider '{name}'. `kirak catalog --json` lists the accepted names "
                "(social_providers)."
            ), file, "auth.social_providers"))
        elif backend.missing_packages:
            problems.append(error(SOCIAL_PROVIDER_NOT_INSTALLED, (
                f"Social provider '{name}' needs {', '.join(backend.missing_packages)}: {backend.install_hint}"
            ), file, "auth.social_providers"))
        elif no_redirect_problem(backend):
            problems.append(error(SOCIAL_PROVIDER_NO_REDIRECT, no_redirect_problem(backend), file, "auth.social_providers"))
        else:
            for key in missing_settings(backend, find_social_settings(social, backend.name)):
                message = f"Social provider '{name}' is enabled but auth.social.{backend.name}.{key} is not set."
                if key == "client_id":
                    message += f" Its client secret goes in {secret_variable(backend)} in the environment."
                problems.append(error(SOCIAL_CREDENTIALS_MISSING, message, file, f"auth.social.{backend.name}.{key}"))
    return problems


def check_manifest(data: Dict[str, Any], file: str = MANIFEST_FILE, *, extra: bool = False,
                   available_extras: Optional[Iterable[str]] = None,
                   env_names: Optional[Iterable[str]] = None) -> List[Problem]:
    """Every problem in a kirak.json (already merged with kirak.local.json). env_names: the
    variable names the runtime will have; None = this process's environment."""
    problems = check_manifest_basic(data, file)
    if not extra:
        return problems
    from kirak.catalog import assemble

    extras = assemble.covered_extras(available_extras) if available_extras is not None else None
    # Module names need only a list, so they are reported along with schema errors.
    enabled, module_problems = _enabled_modules(data, extras, file)
    problems.extend(module_problems)
    if any(p.code.startswith("schema_") for p in problems):
        # The remaining checks assume a well-formed config.
        return problems
    problems.extend(_database(data, file))
    problems.extend(_database_driver(data, extras, file))
    names = set(env_names) if env_names is not None else None
    for module in enabled:
        problems.extend(_provider_sets(module, data, extras, file, names))
    problems.extend(_social_providers(data, file))
    problems.extend(_mcp_oauth_base_url(data, file))
    return problems
