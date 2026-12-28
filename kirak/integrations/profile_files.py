# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Loading and checking integration profiles: the bundled ones (kirak/integrations/profiles/) and the
project's own (integrations/<name>.json, flat, like agents/ and mcp/)."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from kirak import schemas
from kirak.catalog.types import SecretSpec
from kirak.core.problems import ERROR, Problem, error, warning

PACKAGED_DIR = Path(__file__).resolve().parent / "profiles"
PROJECT_DIR = "integrations"
MANIFEST_FILE = "kirak.json"

PROFILE_INVALID = "integration_profile_invalid"
PROFILE_OVERRIDES_BUNDLED = "integration_profile_overrides_bundled"
PROFILE_PLACEHOLDER = "integration_profile_placeholder"
PROFILE_HOST_NOT_ALLOWED = "integration_profile_host_not_allowed"
PROFILE_CONNECT_AFTER_CONNECT = "integration_profile_connect_after_connect"
PROFILE_CONNECTION_TOO_EARLY = "integration_profile_connection_too_early"
PROFILE_SITES_MISSING = "integration_profile_sites_missing"
PROFILE_TOKEN_HOST_OPEN = "integration_profile_token_host_open"
PROFILE_SECRETS = "integration_profile_secrets"
# token_auth values that send the client secret, and a revoke's client_auth values that do.
_SECRET_TOKEN_AUTH = ("basic", "body")
_SECRET_REVOKE_AUTH = ("basic", "body", "secret_header")
# The URLs that carry the client secret or a token to the provider's own endpoints.
_TOKEN_URL_FIELDS = ("token_url", "refresh_url", "revoke_url")
# A pattern that only lists literal values: no character class, wildcard or repeat once escapes are removed.
_OPEN_PATTERN = re.compile(r"[\[\].*+?{}]")
WEBHOOK_TOKEN_SIGNATURE = "integration_webhook_token_signature"
PROFILE_UNKNOWN = "integration_profile_unknown"
INSTANCE_TYPE_MISSING = "integration_type_missing"
INSTANCE_TYPE_MISMATCH = "integration_type_mismatch"
INVALID_JSON = "invalid_json"

# The fields whose values may hold placeholders ({settings.x}, {connect.x}, {connection.x}).
_URL_FIELDS = ("authorize_url", "token_url", "refresh_url", "revoke_url")


def read_json(path: Path) -> Tuple[Any, Optional[str]]:
    """The parsed file, or the error text when it cannot be read."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def schema_problems(data: Any, file: str) -> List[Problem]:
    problems = []
    for err in schemas.iter_errors("integration_profile", data):
        path = "/".join(str(part) for part in err.absolute_path)
        where = path or "profile"
        problems.append(error(PROFILE_INVALID, f"{file}: {where}: {err.message}", file, path))
    return problems


def _placeholder_fields(data: Dict[str, Any]) -> Iterator[Tuple[str, str]]:
    """(field, text) for every value that may hold a placeholder."""
    api = data.get("api") or {}
    auth = data.get("auth") or {}
    if isinstance(api.get("base_url"), str):
        yield "api.base_url", api["base_url"]
    for host in api.get("allowed_hosts") or []:
        if isinstance(host, str):
            yield "api.allowed_hosts", host
    for name, value in (api.get("default_headers") or {}).items():
        if isinstance(value, str):
            yield f"api.default_headers.{name}", value
    for name, value in (api.get("default_params") or {}).items():
        if isinstance(value, str):
            yield f"api.default_params.{name}", value
    for key in _URL_FIELDS:
        if isinstance(auth.get(key), str):
            yield f"auth.{key}", auth[key]
    username = (auth.get("key") or {}).get("username")
    if isinstance(username, str):
        yield "auth.key.username", username
    expiry = auth.get("expiry_lookup")
    if isinstance(expiry, dict) and isinstance(expiry.get("url"), str):
        yield "auth.expiry_lookup.url", expiry["url"]
    for scope in (data.get("scopes") or {}).get("default") or []:
        if isinstance(scope, str):
            yield "scopes.default", scope
    for name, value in (auth.get("client_credentials_params") or {}).items():
        if isinstance(value, str):
            yield f"auth.client_credentials_params.{name}", value
    for name, value in (auth.get("authorize_params") or {}).items():
        if isinstance(value, str):
            yield f"auth.authorize_params.{name}", value
    if isinstance(auth.get("redirect_uri"), str):
        yield "auth.redirect_uri", auth["redirect_uri"]


# Filled from the instance's settings alone: scopes are fixed per instance, and an app-level token has no
# connect call or connection.
_SETTINGS_ONLY_FIELDS = ("scopes.", "auth.client_credentials_params.", "auth.authorize_params.", "auth.redirect_uri")
# {client_secret} and {request_time} are filled only in the headers of API calls.
_HEADER_ONLY_FIELD = "api.default_headers."


def placeholder_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """Rule 1 of the design: a placeholder must name a declared key, and that key needs a pattern, so a
    value cannot point a token at another host."""
    from kirak.integrations.profile_rules import placeholders

    from kirak.integrations.profile_rules import CLIENT_ID

    declared = {kind: data.get(kind) or {} for kind in ("settings", "connect", "connection")}
    problems = []
    for field, text in _placeholder_fields(data):
        if CLIENT_ID in text:
            problems.extend(_client_id_problems(data, field, text, file))
        problems.extend(_header_only_problems(data, field, text, file))
        for kind, key in placeholders(text):
            entry = declared[kind].get(key)
            if kind != "settings" and field.startswith(_SETTINGS_ONLY_FIELDS):
                problems.append(error(PROFILE_PLACEHOLDER, (
                    f"{file}: {field} uses {{{kind}.{key}}}; it may use only {{settings.x}}"
                ), file, field))
            elif not isinstance(entry, dict):
                problems.append(error(PROFILE_PLACEHOLDER, (
                    f"{file}: {field} uses {{{kind}.{key}}}, which the profile does not declare under {kind}"
                ), file, field))
            elif not entry.get("pattern") and not entry.get("map"):
                problems.append(error(PROFILE_PLACEHOLDER, (
                    f"{file}: {kind}.{key} is used in {field} and needs a pattern or a map"
                ), file, f"{kind}.{key}"))
    return problems


def _after_connect_fields(data: Dict[str, Any]) -> Iterator[Tuple[str, str]]:
    """(field, text) for every value used after the connect: refreshing, revoking, expiry and API calls.
    refresh_url defaults to token_url, so token_url counts when no refresh_url is given."""
    auth = data.get("auth") or {}
    for field, text in _placeholder_fields(data):
        if field not in ("auth.authorize_url", "auth.token_url") and not field.startswith(_SETTINGS_ONLY_FIELDS):
            yield field, text
    if not auth.get("refresh_url") and isinstance(auth.get("token_url"), str):
        yield "auth.token_url (the refresh endpoint, as no refresh_url is given)", auth["token_url"]


def connect_after_connect_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """{connect.x} is what the user typed at connect and is kept only until the code exchange; a URL used later
    (a refresh, a revoke, an API call) must read the value saved on the connection, {connection.x}."""
    from kirak.integrations.profile_rules import placeholders

    problems = []
    for field, text in _after_connect_fields(data):
        for kind, key in placeholders(text):
            if kind != "connect":
                continue
            problems.append(error(PROFILE_CONNECT_AFTER_CONNECT, (
                f"{file}: {field} uses {{connect.{key}}}, which is gone after the connect; use {{connection.<key>}} "
                f"with a connection value taken from connect.{key}" + (
                    ", and set auth.refresh_url" if field.startswith("auth.token_url") else "")
            ), file, field.split(" ", 1)[0]))
    return problems


def _early_keys(data: Dict[str, Any]) -> set:
    return {key for key, spec in (data.get("connection") or {}).items()
            if isinstance(spec, dict) and spec.get("from") in ("callback", "connect")}


def connection_too_early_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """The authorize URL is built before any connection value exists, and the token exchange before
    those read with the token; token_url may use only the callback's and the connect call's values."""
    from kirak.integrations.profile_rules import placeholders

    auth = data.get("auth") or {}
    early = _early_keys(data)
    problems = []
    for field, allowed in (("authorize_url", set()), ("token_url", early)):
        text = auth.get(field)
        if not isinstance(text, str):
            continue
        for kind, key in placeholders(text):
            if kind == "connection" and key not in allowed:
                problems.append(error(PROFILE_CONNECTION_TOO_EARLY, (
                    f"{file}: auth.{field} uses {{connection.{key}}}, which is not known yet when it is used"
                    + ("; a token_url may only use a connection value from the callback or the connect call"
                       if field == "token_url" else "")
                ), file, f"auth.{field}"))
    problems.extend(_sites_too_early(data, early, file))
    return problems


def _sites_too_early(data: Dict[str, Any], early: set, file: str) -> List[Problem]:
    """The sites are listed after the token exchange and before the values read by a request or from the
    active site, so the sites URL may use only the callback's, the connect call's and the token's values."""
    from kirak.integrations.profile_rules import placeholders

    text = (data.get("sites") or {}).get("url")
    if not isinstance(text, str):
        return []
    allowed = early | {key for key, spec in (data.get("connection") or {}).items()
                       if isinstance(spec, dict) and spec.get("from") == "token"}
    return [error(PROFILE_CONNECTION_TOO_EARLY, (
        f"{file}: sites.url uses {{connection.{key}}}, which is not known yet when the sites are listed; it may "
        "only use a connection value from the callback, the connect call or the token response"
    ), file, "sites.url") for kind, key in placeholders(text) if kind == "connection" and key not in allowed]


def sites_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """A connection value read from the active site needs the sites section that lists them."""
    if data.get("sites"):
        return []
    return [error(PROFILE_SITES_MISSING, (
        f"{file}: connection.{key} has from site, but the profile has no sites section to list them"
    ), file, f"connection.{key}") for key, spec in (data.get("connection") or {}).items()
        if isinstance(spec, dict) and spec.get("from") == "site"]


def _is_closed(pattern: str) -> bool:
    return not _OPEN_PATTERN.search(re.sub(r"\\.", "", pattern))


def token_host_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """A token-type URL whose whole host is a value from the callback or the connect call sends the
    client secret (or a token) wherever that value points, and both can be forged. Its pattern must list the
    allowed values (Zoho's accounts\\.zoho\\.(com|eu|...)), not match a family of hosts."""
    auth = data.get("auth") or {}
    declared = {"connection": data.get("connection") or {}, "connect": data.get("connect") or {}}
    early = _early_keys(data)
    problems = []
    for field in _TOKEN_URL_FIELDS:
        text = auth.get(field)
        if not isinstance(text, str):
            continue
        host = _template_host(text)
        if not host.startswith("{") or not host.endswith("}"):
            continue
        kind, _, key = host[1:-1].partition(".")
        # Settings come from the app's own kirak.json; a value read with the token is refused on its own.
        if kind not in ("connect", "connection") or (kind == "connection" and key not in early):
            continue
        spec = (declared.get(kind) or {}).get(key)
        pattern = spec.get("pattern") if isinstance(spec, dict) else None
        if isinstance(pattern, str) and _is_closed(pattern):
            continue
        problems.append(error(PROFILE_TOKEN_HOST_OPEN, (
            f"{file}: auth.{field} takes its host from {{{kind}.{key}}}, which a request can forge, and the client "
            f"secret goes there. Give {kind}.{key} a pattern that lists the allowed values, such as "
            "^https://accounts\\.example\\.(com|eu)$, with no character classes, wildcards or repeats"
        ), file, f"{kind}.{key}"))
    return problems


def _template_host(url: str) -> str:
    """The host part of a URL that may hold placeholders, as written: "{settings.auth_host}",
    "{connect.shop}.myshopify.com". A URL that starts with a placeholder ("{connection.api_domain}/v1") has that
    placeholder as its host."""
    rest = url.split("://", 1)[1] if "://" in url else url
    if not rest.startswith("{") or "://" in url:
        return rest.split("/", 1)[0].split("?", 1)[0].lower()
    return rest[:rest.index("}") + 1] if "}" in rest else rest


def _host_covered(host: str, hosts: List[str]) -> bool:
    """Whether a host as written is on the profile's host list as written: the same text, or under a "*." entry.
    A host with a placeholder is compared as text, or by the fixed domain after it (Shopify's
    "{connect.shop}.myshopify.com" under "*.myshopify.com")."""
    for entry in hosts:
        if host == entry:
            return True
        if entry.startswith("*.") and host.endswith(entry[1:]) and host != entry[2:]:
            return True
    return False


def lookup_host_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """Every URL the module calls with the token outside the client (the account lookup, a connection
    value read by a request, the expiry lookup) must be on the host list, the base_url host or allowed_hosts.
    The runtime refuses it otherwise, but only after a user has signed in."""
    api = data.get("api") or {}
    hosts = [_template_host(api["base_url"])] if isinstance(api.get("base_url"), str) else []
    hosts += [str(h).lower() for h in api.get("allowed_hosts") or [] if isinstance(h, str)]
    lookups: List[Tuple[str, str]] = []
    account = data.get("account") or {}
    if account.get("from") == "request" and isinstance(account.get("url"), str):
        lookups.append(("account.url", account["url"]))
    for key, spec in (data.get("connection") or {}).items():
        if isinstance(spec, dict) and spec.get("from") == "request" and isinstance(spec.get("url"), str):
            lookups.append((f"connection.{key}.url", spec["url"]))
    expiry = (data.get("auth") or {}).get("expiry_lookup")
    if isinstance(expiry, dict) and isinstance(expiry.get("url"), str):
        lookups.append(("auth.expiry_lookup.url", expiry["url"]))
    sites = data.get("sites") or {}
    if isinstance(sites.get("url"), str):
        lookups.append(("sites.url", sites["url"]))
    problems = []
    for field, url in lookups:
        host = _template_host(url)
        if not _host_covered(host, hosts):
            problems.append(error(PROFILE_HOST_NOT_ALLOWED, (
                f"{file}: {field} calls {host}, which is not the api.base_url host or in api.allowed_hosts; the "
                "connect would be refused after the user signs in. Add it to api.allowed_hosts"
            ), file, field))
    return problems


def _client_id_problems(data: Dict[str, Any], field: str, text: str, file: str) -> List[Problem]:
    """{client_id} is the instance's own client id. It has no pattern, so it may not decide a host, and an
    api_key instance has none."""
    if (data.get("auth") or {}).get("type") != "oauth2":
        return [error(PROFILE_PLACEHOLDER, f"{file}: {field} uses {{client_id}}, which only an oauth2 instance has",
                      file, field)]
    in_host = field == "api.allowed_hosts" or (not field.startswith(("api.default_headers", "api.default_params"))
                                               and "{client_id}" in _template_host(text))
    if in_host:
        return [error(PROFILE_PLACEHOLDER, (
            f"{file}: {field} uses {{client_id}} in a host; it may only be in a URL's path or query, or a header"
        ), file, field)]
    return []


def _header_only_problems(data: Dict[str, Any], field: str, text: str, file: str) -> List[Problem]:
    """{client_secret} and {request_time} go only in api.default_headers, which reach only the API's own hosts;
    the secret is an oauth2 instance's, which an api_key instance does not have."""
    from kirak.integrations.profile_rules import CLIENT_SECRET, REQUEST_TIME

    problems = []
    for token in (CLIENT_SECRET, REQUEST_TIME):
        if token in text and not field.startswith(_HEADER_ONLY_FIELD):
            problems.append(error(PROFILE_PLACEHOLDER, (
                f"{file}: {field} uses {token}, which is filled only in api.default_headers"
            ), file, field))
    if CLIENT_SECRET in text and (data.get("auth") or {}).get("type") != "oauth2":
        problems.append(error(PROFILE_PLACEHOLDER, (
            f"{file}: {field} uses {CLIENT_SECRET}, which only an oauth2 instance has"
        ), file, field))
    return problems


def login_hop_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """auth.login_hop sends the browser to a URL the service gives: each allowed host must be a host or a
    leading '*.' wildcard, never every host."""
    from kirak.integrations.profile_rules import bad_host_entry

    hosts = ((data.get("auth") or {}).get("login_hop") or {}).get("next_hosts") or []
    return [error(PROFILE_PLACEHOLDER, f"{file}: auth.login_hop.next_hosts entry {entry!r}: {bad_host_entry(entry)}",
                  file, "auth.login_hop.next_hosts") for entry in hosts if bad_host_entry(entry)]


def webhook_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """A token webhook scheme works, but is weaker than a signature: say so."""
    signature = ((data.get("webhooks") or {}).get("signature") or {})
    if signature.get("kind") != "token":
        return []
    return [warning(WEBHOOK_TOKEN_SIGNATURE, (
        f"{file}: webhooks.signature.kind is token: the header carries the shared secret itself, not a signature "
        "of the body, so anyone who sees one delivery's headers can forge others. Use the service's signed "
        "webhooks when it has them"
    ), file, "webhooks.signature.kind")]


def profile_problems(data: Any, file: str) -> List[Problem]:
    problems = schema_problems(data, file)
    if not problems and isinstance(data, dict):
        problems.extend(placeholder_problems(data, file))
        problems.extend(connect_after_connect_problems(data, file))
        problems.extend(connection_too_early_problems(data, file))
        problems.extend(token_host_problems(data, file))
        problems.extend(sites_problems(data, file))
        problems.extend(lookup_host_problems(data, file))
        problems.extend(webhook_problems(data, file))
        problems.extend(login_hop_problems(data, file))
        problems.extend(secrets_problems(data, file))
    return problems


def _errors(problems: List[Problem]) -> List[Problem]:
    return [problem for problem in problems if problem.severity == ERROR]


@lru_cache(maxsize=None)
def packaged_profiles() -> Dict[str, Dict[str, Any]]:
    """The bundled profiles by name. A bundled profile that does not validate is a bug in Kirak."""
    profiles: Dict[str, Dict[str, Any]] = {}
    for path in sorted(PACKAGED_DIR.glob("*.json")):
        data, failure = read_json(path)
        if failure is not None:
            raise RuntimeError(f"bundled integration profile {path.name} cannot be read: {failure}")
        problems = _errors(profile_problems(data, path.name))
        if problems:
            raise RuntimeError(f"bundled integration profile {path.name} is invalid: {problems[0].message}")
        profiles[data["name"]] = data
    return profiles


def project_profiles(root: Path) -> Tuple[Dict[str, Dict[str, Any]], List[Problem]]:
    """The project's profiles by name, and the problems with its files. A file's name must be the profile's
    name. A project profile with a bundled profile's name replaces it, with a warning: the project no longer gets
    Kirak's fixes to that profile."""
    profiles: Dict[str, Dict[str, Any]] = {}
    problems: List[Problem] = []
    directory = root / PROJECT_DIR
    if not directory.is_dir():
        return profiles, problems
    bundled = packaged_profiles()
    for path in sorted(directory.glob("*.json")):
        relative = f"{PROJECT_DIR}/{path.name}"
        data, failure = read_json(path)
        if failure is not None:
            problems.append(error(INVALID_JSON, f"Cannot read {relative}: {failure}", relative))
            continue
        file_problems = profile_problems(data, relative)
        problems.extend(file_problems)
        if _errors(file_problems):
            continue
        name = data["name"]
        if name != path.stem:
            problems.append(error(PROFILE_INVALID, (
                f"{relative}: the profile is named '{name}', but the file is named '{path.stem}'; the file "
                "name must be the profile name"
            ), relative, "name"))
            continue
        if name in bundled:
            problems.append(warning(PROFILE_OVERRIDES_BUNDLED, (
                f"{relative} replaces the bundled '{name}' profile; updates to the bundled profile will not "
                "apply while this file exists"
            ), relative, "name"))
        profiles[name] = data
    return profiles, problems


def used_secrets(auth: Dict[str, Any], webhooks: Optional[Dict[str, Any]],
                 token_auth: Optional[str] = None, api: Optional[Dict[str, Any]] = None) -> List[str]:
    """The secrets a profile's facts make Kirak read, by Kirak's names. token_auth is the instance's, when kirak.json
    sets its own; api is the profile's api section, whose headers may send the client secret (Etsy)."""
    if auth.get("type") == "api_key":
        names = ["api_key"]
    else:
        names = _oauth2_secret_names(auth, webhooks, token_auth or auth.get("token_auth") or "basic")
        if "client_secret" not in names and _headers_send_secret(api):
            names.insert(0, "client_secret")
    if _checked_with_webhook_secret(webhooks):
        names.append("webhook_secret")
    return names


def _headers_send_secret(api: Optional[Dict[str, Any]]) -> bool:
    from kirak.integrations.profile_rules import CLIENT_SECRET

    return any(isinstance(value, str) and CLIENT_SECRET in value
               for value in ((api or {}).get("default_headers") or {}).values())


def _oauth2_secret_names(auth: Dict[str, Any], webhooks: Optional[Dict[str, Any]], token_auth: str) -> List[str]:
    revoke_auth = (auth.get("revoke") or {}).get("client_auth") or token_auth
    sends_secret = (token_auth in _SECRET_TOKEN_AUTH
                    or auth.get("call_with") == "client_secret"
                    or (webhooks or {}).get("secret") == "client_secret"
                    or (bool(auth.get("revoke_url")) and revoke_auth in _SECRET_REVOKE_AUTH))
    names = ["client_secret"] if sends_secret else []
    if token_auth == "private_key_jwt":
        names.append("private_key")
    return names


def secrets_problems(data: Dict[str, Any], file: str) -> List[Problem]:
    """PROF-SECRETS: the secrets section lists exactly the secrets the profile uses, so the setup text shown for
    each one is never missing or for a secret nothing reads. A public client (token_auth none) needs PKCE."""
    auth = data.get("auth") or {}
    used = used_secrets(auth, data.get("webhooks"), api=data.get("api"))
    declared = data.get("secrets") or {}
    problems = [error(PROFILE_SECRETS, (
        f"{file}: the profile uses {name} but does not declare it under secrets; add its label and where"
    ), file, "secrets") for name in used if name not in declared]
    problems += [error(PROFILE_SECRETS, (
        f"{file}: secrets.{name} is declared but the profile never uses it; remove it"
    ), file, f"secrets.{name}") for name in declared if name not in used]
    if auth.get("token_auth") == "none" and auth.get("pkce") is False:
        problems.append(error(PROFILE_SECRETS, (
            f"{file}: auth.token_auth none is a public client with no secret, which needs PKCE; remove pkce false"
        ), file, "auth.pkce"))
    return problems


def _checked_with_webhook_secret(webhooks: Optional[Dict[str, Any]]) -> bool:
    """Whether the profile's webhooks are checked with the instance's webhook secret: not a public key, which the
    settings hold, and not the client secret."""
    if not webhooks or (webhooks.get("signature") or {}).get("kind") == "public_key":
        return False
    return (webhooks.get("secret") or "webhook_secret") == "webhook_secret"


def _with_setup_text(specs: Tuple[SecretSpec, ...], profile: Optional[Dict[str, Any]]) -> Tuple[SecretSpec, ...]:
    """Each secret with its profile's label and where text, when the profile declares it."""
    declared = (profile or {}).get("secrets") or {}
    return tuple(replace(spec, label=declared[spec.name].get("label"), where=declared[spec.name].get("where"))
                 if isinstance(declared.get(spec.name), dict) else spec for spec in specs)


def oauth2_secrets(root: Path, cfg: Dict[str, Any]) -> Tuple[SecretSpec, ...]:
    """The secrets an oauth2 instance reads: the client secret when the client sends it, the private key when it
    signs a JWT instead (token_auth private_key_jwt), and the webhook secret only when its profile signs webhooks
    with it. A public client (token_auth none) reads no client secret. An unknown profile is validation's to
    report."""
    from kirak.catalog.specs.integrations import CLIENT_SECRET, PRIVATE_KEY_REQUIRED, WEBHOOK_SECRET

    by_name = {spec.name: spec for spec in (CLIENT_SECRET, PRIVATE_KEY_REQUIRED, WEBHOOK_SECRET)}
    profile = _instance_profile(root, cfg)
    auth = {**((profile or {}).get("auth") or {}), "type": "oauth2"}
    names = used_secrets(auth, (profile or {}).get("webhooks"), cfg.get("token_auth"), (profile or {}).get("api"))
    return _with_setup_text(tuple(by_name[name] for name in names), profile)


def api_key_secrets(root: Path, cfg: Dict[str, Any]) -> Tuple[SecretSpec, ...]:
    """The app's key for key_owner app (none for key_owner user, whose users save their own), and the webhook secret
    when the profile signs webhooks with it."""
    from kirak.catalog.specs.integrations import APP_KEY, WEBHOOK_SECRET

    profile = _instance_profile(root, cfg)
    key = (APP_KEY,) if cfg.get("key_owner") == "app" else ()
    if _checked_with_webhook_secret((profile or {}).get("webhooks")):
        return _with_setup_text((*key, WEBHOOK_SECRET), profile)
    return _with_setup_text(key, profile)


def _instance_profile(root: Path, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = cfg.get("profile")
    return find_profile(str(name), project_profiles(root)[0]) if name else None


def find_profile(name: str, project: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    if project and name in project:
        return project[name]
    return packaged_profiles().get(name)


def fill_instance_types(manifest: Dict[str, Any], root: Path) -> Tuple[Dict[str, Any], List[Problem]]:
    """kirak.json with each integration's `type` taken from its profile's auth.type when kirak.json leaves
    it out, and the problems: no type and no profile, a type that differs from the profile's, or no type and
    a profile that cannot be found. The manifest passed in is not changed."""
    section = manifest.get("integrations")
    instances = section.get("providers") if isinstance(section, dict) else None
    if not isinstance(instances, dict):
        return manifest, []
    project = project_profiles(root)[0]
    filled: Dict[str, Any] = {}
    problems: List[Problem] = []
    for name, cfg in instances.items():
        filled[name] = cfg
        if not isinstance(cfg, dict):
            continue
        where = f"integrations.providers.{name}"
        given, profile_name = cfg.get("type"), cfg.get("profile")
        if not profile_name:
            if not given:
                problems.append(error(INSTANCE_TYPE_MISSING, (
                    f"{where} needs 'type' (oauth2 or api_key), or a 'profile' to take it from"
                ), MANIFEST_FILE, f"{where}.type"))
            continue
        profile = find_profile(str(profile_name), project)
        if profile is None:
            if not given:
                problems.append(error(PROFILE_UNKNOWN, (
                    f"{where}.profile '{profile_name}' is neither bundled nor in integrations/<name>.json"
                ), MANIFEST_FILE, f"{where}.profile"))
            continue
        expected = profile["auth"]["type"]
        if not given:
            filled[name] = {**cfg, "type": expected}
        elif given != expected:
            problems.append(error(INSTANCE_TYPE_MISMATCH, (
                f"{where}.type is '{given}', but profile '{profile_name}' is {expected}. Remove 'type': "
                "the profile sets it"
            ), MANIFEST_FILE, f"{where}.type"))
    return {**manifest, "integrations": {**dict(section or {}), "providers": filled}}, problems
