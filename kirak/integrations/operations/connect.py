# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The connect flow, as three operations: start_connect (the app asks for a link), open_connect (the browser
follows it to the provider) and finish_connect (the provider's redirect back to Kirak). Each checks what it is
given before it does anything; a value that fails a check is refused before the provider is asked."""
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

from kirak.auth.utils.token_blacklist import use_once
from kirak.core.error_response import create_success_response
from kirak.core.exceptions import AuthenticationError, ConfigurationError, KirakException
from kirak.core.http import KIND_REJECTED, GatewayError
from kirak.core.oauth import derive_pkce_verifier
from kirak.monitoring.audit import emit_audit_event

from .. import state as connect_state
from .. import store
from ..instances import check_return_to, get_json, mount_path, oauth_provider, public_base, redirect_uri, state_secret
from ..limits import CONNECT_PER_USER, enforce
from ..profile_rules import host_allowed
from ..tokens import (PROVIDER_ERROR, dotted, expires_at_from, id_token_claims, label_of, parse_token_response,
                      refresh_expires_at, utc_now)

INVALID_CONNECT = "INTEGRATION_CONNECT_INVALID"
CANCELLED = "INTEGRATION_CANCELLED"
LIMIT = "INTEGRATION_CONNECTION_LIMIT"


def caller_id(current_user: Optional[Dict[str, Any]]) -> Any:
    """The signed-in user's id. A guest, or a caller with no user (the system without one), is refused:
    Kirak never guesses whose account a connect is for."""
    user = current_user or {}
    if user.get("role") in (None, "guest") or user.get("user_id") is None:
        raise AuthenticationError("Authentication required")
    return user["user_id"]


def connect_values(provider: Any, given: Dict[str, Any]) -> Dict[str, str]:
    """The values the app passes for the profile's connect section (for example a Shopify shop). Every declared
    value is required, and each must match its pattern; a value the profile does not declare is refused."""
    declared = provider.effective["declared"]["connect"]
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise KirakException(f"connect has values the profile does not declare: {', '.join(unknown)}",
                             code=INVALID_CONNECT, status_code=400)
    values = {}
    for key, spec in declared.items():
        raw = given.get(key)
        if raw is None or str(raw) == "":
            raise KirakException(f"connect.{key} is required", code=INVALID_CONNECT, status_code=400)
        value = str(raw)
        pattern = spec.get("pattern")
        if pattern and not re.fullmatch(pattern, value):
            raise KirakException(f"connect.{key} does not match its pattern", code=INVALID_CONNECT, status_code=400)
        values[key] = value
    return values


def max_connections(provider: Any) -> Optional[int]:
    """The app's cap on connections to one service (limits.max_connections in the profile), or None."""
    cap = (provider.effective.get("limits") or {}).get("max_connections")
    return int(cap) if cap else None


async def connection_limit_reached(module: Any, provider: Any, user_id: Any) -> bool:
    """Whether a new connection by this user would be refused by the cap. A reconnect that replaces the user's
    row does not add one, so it is never refused."""
    cap = max_connections(provider)
    if cap is None:
        return False
    if not provider.multiple_accounts and await store.find(module._kirak, {"integration": provider.name,
                                                                          "user_id": user_id}):
        return False
    return await store.count(module._kirak, {"integration": provider.name}) >= cap


async def check_connection_limit(module: Any, provider: Any, user_id: Any) -> None:
    if await connection_limit_reached(module, provider, user_id):
        cap = max_connections(provider)
        noun = "connection" if cap == 1 else "connections"
        raise KirakException(f"{provider.name} allows {cap} {noun} for this app, and they are all in use",
                             code=LIMIT, status_code=409)


async def spend(module: Any, csrf: str, expires_at: Any) -> bool:
    """Record a ticket or state as used: True the first time. A replay is False."""
    return await use_once(module._kirak, f"integration:{csrf}", expires_at)


async def _start_connect(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    user_id = caller_id(current_user)
    name = payload["integration"]
    provider = oauth_provider(module, name)
    return_to = payload["return_to"]
    check_return_to(module, return_to)
    connect = connect_values(provider, payload.get("connect") or {})
    await enforce(module, f"connect:user:{user_id}", CONNECT_PER_USER)
    await check_connection_limit(module, provider, user_id)
    ticket = connect_state.new_ticket(state_secret(), user_id, name, return_to, connect)
    url = f"{public_base(module)}{mount_path(module)}/{name}/connect?{urlencode({'ticket': ticket})}"
    return create_success_response(data={"connect_url": url, "expires_in": connect_state.TICKET_TTL_SECONDS})


async def _open_connect(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    """The browser's GET: the ticket is the authority, so no bearer token is needed."""
    name = payload["integration"]
    provider = oauth_provider(module, name)
    secret = state_secret()
    ticket = connect_state.read(payload.get("ticket") or "", secret, connect_state.TICKET_KIND)
    fields = connect_state.fields(ticket)
    if fields["integration"] != name:
        raise connect_state.invalid_state()
    if not await spend(module, ticket.csrf_token, ticket.expires_at):
        raise connect_state.invalid_state()
    state, csrf = connect_state.new_state(secret, fields["user_id"], name, fields["return_to"], fields["connect"])
    challenge = connect_state.pkce_challenge(derive_pkce_verifier(secret, state)) if provider.pkce else None
    url = provider.build_authorize_url(state, redirect_uri(module, name),
                                       provider.value_sets(connect=fields["connect"]), challenge)
    return create_success_response(data={"authorize_url": url, "state_cookie": csrf,
                                         "hop_cookie": state if provider.login_hop else None})


def login_hop(module: Any, name: str, query: Dict[str, str], state_cookie: Optional[str],
              hop_cookie: Optional[str]) -> Tuple[str, Dict[str, str]]:
    """(URL, query) of the service's next step, for a profile with auth.login_hop. After consent the service
    sends the browser to the app's log-in URL with the URL to go back to and its own values (Amazon SP-API's
    amazon_callback_uri and amazon_state); the app sends it there with them, its state and its redirect_uri.
    The state comes from the browser's hop cookie and must match its state cookie, so only the browser that
    started the connect gets through. Nothing is spent here: the callback checks the state again."""
    provider = oauth_provider(module, name)
    hop = provider.login_hop
    if not hop:
        raise KirakException(f"The profile of {name} has no auth.login_hop", code=INVALID_CONNECT, status_code=404)
    state = hop_cookie or ""
    params = connect_state.read(state, state_secret(), connect_state.STATE_KIND)
    if connect_state.fields(params)["integration"] != name or not connect_state.same_cookie(state_cookie,
                                                                                          params.csrf_token):
        raise connect_state.invalid_state()
    target = query.get(hop["next_param"]) or ""
    if urlsplit(target).scheme != "https" or not host_allowed(target, hop["next_hosts"]):
        raise KirakException(f"The URL in {hop['next_param']} is not one the profile allows",
                             code=INVALID_CONNECT, status_code=400)
    passed = {key: query[key] for key in hop.get("pass") or [] if query.get(key)}
    return target, {**passed, "state": state, "redirect_uri": provider.sent_redirect_uri(redirect_uri(module, name))}


async def _finish_connect(module: Any, model_name: Any, payload: Dict[str, Any], current_user: Any) -> Dict[str, Any]:
    """The provider's redirect. Before the state is spent, a bad state raises (there is no trusted return_to to
    send the user back to). After it, every outcome is returned as data, so the route can send the user back
    to return_to with the error in the query."""
    name = payload["integration"]
    provider = oauth_provider(module, name)
    value = payload.get("state") or ""
    params = connect_state.read(value, state_secret(), connect_state.STATE_KIND)
    fields = connect_state.fields(params)
    if fields["integration"] != name or not connect_state.same_cookie(payload.get("cookie"), params.csrf_token):
        raise connect_state.invalid_state()
    if not await spend(module, params.csrf_token, params.expires_at):
        raise connect_state.invalid_state()
    outcome = {"integration": name, "return_to": fields["return_to"]}
    trace = {"step": "callback"}
    try:
        connection_id, status = await _complete(module, provider, value, fields, payload, trace)
    except KirakException as exc:
        module.logger.warning("integration %s connect failed at the %s step: %s", name, trace["step"],
                              _failure_detail(exc))
        return create_success_response(data={**outcome, "status": None, "error": exc.code, "connection_id": None})
    except Exception as exc:
        # Logged by type only: the exception text can carry the provider's URL or body.
        module.logger.error("integration %s connect failed at the %s step: %s", name, trace["step"],
                            type(exc).__name__)
        return create_success_response(data={**outcome, "status": None, "error": PROVIDER_ERROR, "connection_id": None})
    return create_success_response(data={**outcome, "status": status, "error": None, "connection_id": connection_id})


def _failure_detail(exc: KirakException) -> str:
    """What a failed connect step logs: the error, the provider's status, error name and short description.
    Never the code or a token: the gateway error keeps only a scrubbed body and reason."""
    details = getattr(exc, "details", None) or {}
    body = details.get("body") if isinstance(details.get("body"), dict) else {}
    error = details.get("provider_error") or body.get("error")
    parts = [str(exc.code), str(exc.message)]
    if details.get("status") is not None:
        parts.append(f"HTTP {details['status']}")
    if isinstance(error, str) and error:
        parts.append(f"provider error {error}")
    reason = getattr(exc, "reason", None)
    if reason:
        parts.append(f"({reason})")
    return "; ".join(parts)


async def _complete(module: Any, provider: Any, state_value: str, fields: Dict[str, Any],
                    payload: Dict[str, Any], trace: Dict[str, str]) -> Tuple[Any, str]:
    code = _callback_code(provider, payload)
    if payload.get("error") or not code:
        raise KirakException("The connection was cancelled at the provider", code=CANCELLED, status_code=400)
    values = provider.value_sets(connect=fields["connect"])
    # Values known before the exchange (the callback's, the connect call's) may decide the token endpoint:
    # Zoho names the user's data center on the callback, and the code must be exchanged there.
    values["connection"] = _early_values(provider, payload.get("callback") or {}, values)
    verifier = derive_pkce_verifier(state_secret(), state_value) if provider.pkce else None
    trace["step"] = "token exchange"
    body = await provider.exchange_code(code, redirect_uri(module, provider.name), verifier, values)
    tokens = parse_token_response(body, provider.token_path, provider.token_fields)
    access = tokens.credentials["access_token"]
    expires_in = tokens.expires_in
    if expires_in is None:
        trace["step"] = "expiry lookup"
        expires_in = await expiry_lookup(provider, access, values)
    trace["step"] = "sites"
    # The sites request may use a value from the token response (Zoho Books' api_domain).
    sites = await _sites(provider, access, {**values, "connection": {**values["connection"],
                                                                    **_token_values(provider, body)}})
    site = _default_site(sites)
    trace["step"] = "connection values"
    connection_values = await _connection_values(provider, body, payload.get("callback") or {}, values, access,
                                                 site)
    trace["step"] = "account lookup"
    # The lookup URL may use a value just read for the connection (Pipedrive's api_domain).
    values = {**values, "connection": connection_values}
    account_id, account_label = await _account(provider, body, tokens, access, values, connection_values)
    granted = tokens.granted_scopes if tokens.granted_scopes is not None else list(provider.scopes)
    trace["step"] = "save"
    row_id, status = await _save(module, provider, fields["user_id"], account_id, account_label,
                                 connection_values, tokens.credentials, granted, expires_at_from(expires_in),
                                 refresh_expires_at(tokens, provider.refresh_lifetime_days), sites, site)
    emit_audit_event(f"integrations.{'reconnected' if status == 'reconnected' else 'connected'}",
                     actor_id=str(fields["user_id"]),
                     metadata={"integration": provider.name, "connection_id": row_id,
                               "account_label": account_label})
    return row_id, status


def _callback_code(provider: Any, payload: Dict[str, Any]) -> Optional[str]:
    """The code on the callback: in code, or in the field the profile names (Amazon's spapi_oauth_code)."""
    if provider.code_param == "code":
        return payload.get("code")
    return (payload.get("callback") or {}).get(provider.code_param)


async def expiry_lookup(provider: Any, access: str, values: Dict[str, Any]) -> Optional[int]:
    """The token's lifetime, from the profile's expiry_lookup, when the token response had no expires_in."""
    lookup = provider.expiry_lookup or {}
    if not lookup.get("url"):
        return None
    body = await get_json(provider, provider.fill(lookup["url"], values), access, values)
    seconds = dotted(body, lookup.get("path"))
    return int(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None


EARLY_SOURCES = ("callback", "connect")


def _checked(key: str, spec: Dict[str, Any], raw: Any) -> str:
    """A connection value that the provider gave and that matches its pattern, or that its closed map turns into
    the value saved (Zoho's location: eu -> projects.zoho.eu); otherwise the connect fails. A mapped value needs
    no pattern: only the map's own values, written in the profile, are ever produced."""
    if spec.get("map") is not None:
        mapped = spec["map"].get(str(raw)) if raw is not None else None
        if mapped is None:
            raise GatewayError(PROVIDER_ERROR, f"The provider did not give a usable {key}", KIND_REJECTED,
                               details={"connection_value": key})
        return str(mapped)
    pattern = spec.get("pattern")
    if raw is None or (pattern and not re.fullmatch(pattern, str(raw))):
        raise GatewayError(PROVIDER_ERROR, f"The provider did not give a usable {key}", KIND_REJECTED,
                           details={"connection_value": key})
    return str(raw)


def _early_value(spec: Dict[str, Any], key: str, callback: Dict[str, Any], values: Dict[str, Any]) -> Any:
    if spec.get("from") == "callback":
        return dotted(callback, spec.get("path")) if spec.get("path") else callback.get(spec.get("key") or key)
    return values["connect"].get(spec.get("key") or key)


def _early_values(provider: Any, callback: Dict[str, Any], values: Dict[str, Any]) -> Dict[str, str]:
    """The connection values that need no token: from the callback's query or the connect call."""
    return {key: _checked(key, spec, _early_value(spec, key, callback, values))
            for key, spec in provider.effective["declared"]["connection"].items()
            if spec.get("from") in EARLY_SOURCES}


async def _sites(provider: Any, access: str, values: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every site the token reaches, from the profile's sites request: its id, label, whether it is the default,
    and the connection values it sets. A site whose values fail their patterns is left out; no usable site fails
    the connect."""
    spec = provider.effective.get("sites") or {}
    if not spec:
        return []
    answer = await get_json(provider, provider.fill(spec["url"], values), access, values, spec.get("method") or "GET",
                            spec.get("body"))
    items = dotted(answer, spec["items_path"]) if spec.get("items_path") else answer
    if not isinstance(items, list):
        raise GatewayError(PROVIDER_ERROR, "The provider did not give a list of sites", KIND_REJECTED)
    declared = {key: entry for key, entry in provider.effective["declared"]["connection"].items()
                if entry.get("from") == "site"}
    sites = []
    for item in items:
        if not _where_matches(item, spec.get("where")):
            continue
        site_id = dotted(item, spec["id"])
        if site_id is None:
            continue
        try:
            site_values = {key: _checked(key, entry, dotted(item, entry.get("path") or key))
                           for key, entry in declared.items()}
        except GatewayError:
            continue
        sites.append({"id": str(site_id), "label": label_of(item, spec.get("label")), "values": site_values,
                      "default": bool(spec.get("default")) and dotted(item, spec["default"]) is True})
    if not sites:
        raise GatewayError(PROVIDER_ERROR, "The provider gave no usable site", KIND_REJECTED)
    return sites


def _where_matches(item: Any, where: Optional[Dict[str, Any]]) -> bool:
    """Whether a listed site has every field of `where` with its value, such as Harvest's accounts of product
    harvest, which leave out Forecast's."""
    return all(dotted(item, field) == value for field, value in (where or {}).items())


def _default_site(sites: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The site marked default, else the first; None for a profile without sites."""
    return next((site for site in sites if site["default"]), sites[0]) if sites else None


def _token_values(provider: Any, body: Any) -> Dict[str, str]:
    """The connection values read from the token response."""
    return {key: _checked(key, spec, dotted(body, spec.get("path") or key))
            for key, spec in provider.effective["declared"]["connection"].items() if spec.get("from") == "token"}


async def _connection_values(provider: Any, body: Any, callback: Dict[str, Any], values: Dict[str, Any],
                             access: str, site: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """The values the profile's connection section names, each from its source: the token response, the
    callback's query, the connect call, or a request. A value the provider did not give fails the connect."""
    found: Dict[str, str] = {}
    for key, spec in provider.effective["declared"]["connection"].items():
        source = spec.get("from")
        if source == "token":
            raw = dotted(body, spec.get("path") or key)
        elif source in EARLY_SOURCES:
            raw = _early_value(spec, key, callback, values)
        elif source == "site":
            raw = (site or {}).get("values", {}).get(key)
        elif source == "request":
            url = provider.fill(spec.get("url"), values)
            raw = dotted(await get_json(provider, url, access, values, spec.get("method") or "GET", spec.get("body")),
                         spec.get("path") or key)
        else:
            raw = None
        found[key] = _checked(key, spec, raw)
    return found


async def _account(provider: Any, body: Any, tokens: Any, access: str,
                   values: Dict[str, Any], connection_values: Dict[str, str]) -> Tuple[str, Optional[str]]:
    """Who connected: the profile's account section says where the id and label are read from. Without it the
    account id is empty, which is only allowed with multiple_accounts false."""
    spec = provider.effective.get("account") or {}
    if not spec:
        return "", None
    source = spec.get("from")
    if source == "id_token":
        data = id_token_claims(tokens.credentials.get("id_token"))
    elif source == "token":
        data = body
    elif source == "connection":
        data = connection_values
    elif source == "request":
        data = await get_json(provider, provider.fill(spec.get("url"), values), access, values,
                              spec.get("method") or "GET", spec.get("body"))
    else:
        raise ConfigurationError(f"integration {provider.name}: the profile's account.from is not known",
                                 config_key="account")
    account_id = dotted(data, spec.get("id"))
    if account_id is None:
        raise GatewayError(PROVIDER_ERROR, "The provider did not give the account id", KIND_REJECTED)
    label = label_of(data, spec.get("label"))
    return str(account_id), label


async def _save(module: Any, provider: Any, user_id: Any, account_id: str, account_label: Optional[str],
                connection_values: Dict[str, str], credentials: Dict[str, Any], scopes: list,
                expires_at: Any, refresh_expires: Any = None, sites: Optional[list] = None,
                site: Optional[Dict[str, Any]] = None) -> Tuple[Any, str]:
    """Write the connection: a new row, or the user's existing one replaced (one row per user unless
    multiple_accounts is on, which keys the row by account)."""
    rows = await store.find(module._kirak, {"integration": provider.name, "user_id": user_id})
    existing = _matching_row(provider, rows, account_id)
    values = {
        "integration": provider.name,
        "user_id": user_id,
        "account_id": account_id,
        "account_label": account_label,
        "status": "active",
        "scopes": " ".join(scopes),
        "connection_values": connection_values or None,
        "expires_at": expires_at,
        "refresh_expires_at": refresh_expires,
        "sites": [{key: entry[key] for key in ("id", "label", "values")} for entry in sites] if sites else None,
        "site_id": site["id"] if site else None,
        "last_error": None,
        "refreshed_at": utc_now(),
        **store.sealed(credentials, user_id, provider.name, account_id, connection_values),
    }
    if existing is None:
        row_id = await store.save(module._kirak, None, {**values, "version": 1})
        return row_id, "connected"
    values["version"] = int(existing.get("version") or 0) + 1
    await store.save(module._kirak, existing["id"], values)
    return existing["id"], "reconnected"


def _matching_row(provider: Any, rows: list, account_id: str) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    if not provider.multiple_accounts:
        return rows[0]
    return next((row for row in rows if row.get("account_id") == account_id), None)
