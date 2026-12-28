# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Finding an instance, and the app's own settings the module uses for it: base_url, the mount path, the
redirect allow-list and the JWT secret the connect links are signed with."""
import base64
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from kirak.auth.config import AuthConfig
from kirak.core import http
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.integrations.profile_rules import host_allowed

from . import store
from .provider_errors import OK, classify
from .providers.oauth2 import OAuth2Integration

DEFAULT_MOUNT = "/integrations"
ERROR_CODE = "INTEGRATION_PROVIDER"


def instance(module: Any, name: str) -> Any:
    """The configured instance called name. An unknown name is INTEGRATION_UNKNOWN (404)."""
    if name not in module.instance_names:
        raise KirakException(f"No integration named '{name}' is configured in kirak.json",
                             code="INTEGRATION_UNKNOWN", status_code=404)
    return module.instance(name)


def oauth_provider(module: Any, name: str) -> OAuth2Integration:
    provider = instance(module, name)
    if not isinstance(provider, OAuth2Integration):
        raise KirakException(f"'{name}' is an api_key integration; it has no connect flow",
                             code="INTEGRATION_NOT_OAUTH", status_code=400)
    if provider.app_grant:
        raise KirakException(f"'{name}' uses the client_credentials grant: the app has one token and users do not "
                             "connect", code="INTEGRATION_APP_GRANT", status_code=400)
    return provider


def _manifest(module: Any) -> Any:
    kirak_instance = getattr(module, "_kirak_instance", None)
    return getattr(kirak_instance, "manifest", None)


def public_base(module: Any) -> str:
    """The app's public address (base_url in kirak.json). The provider redirects to it, so it must be set."""
    base = getattr(_manifest(module), "base_url", "") or ""
    if not base:
        raise ConfigurationError("base_url in kirak.json is needed for the connect links and the provider's "
                                 "redirect", config_key="base_url")
    return base.rstrip("/")


def mount_path(module: Any) -> str:
    """The path the module's routes are mounted at: routes.module_prefixes["integrations"], else /integrations."""
    routes = getattr(_manifest(module), "routes", None)
    prefixes = getattr(routes, "module_prefixes", None) or {}
    return prefixes.get("integrations") or DEFAULT_MOUNT


def redirect_uri(module: Any, name: str) -> str:
    return f"{public_base(module)}{mount_path(module)}/{name}/callback"


def check_return_to(module: Any, return_to: str) -> None:
    """return_to must be one of auth.redirect_urls, as social login requires."""
    auth = getattr(_manifest(module), "auth", None)
    if return_to not in set(getattr(auth, "redirect_urls", None) or []):
        raise KirakException("return_to is not one of auth.redirect_urls in kirak.json.",
                             code="INVALID_REDIRECT", status_code=400)


def state_secret() -> str:
    """The key the ticket and the state are signed with: the JWT secret, as social login uses."""
    secret = AuthConfig().jwt_secret_key
    if not secret:
        raise ConfigurationError("The connect flow needs KIRAK_AUTH_JWT_SECRET_KEY: connect links are signed "
                                 "with it", config_key="KIRAK_AUTH_JWT_SECRET_KEY")
    return secret


def api_hosts(provider: Any, values: Dict[str, Dict[str, str]]) -> List[str]:
    """The hosts a provider's API calls may reach: its base_url host and allowed_hosts. A base_url that needs a
    connection value not yet known (the account lookup runs before the connection exists) contributes its host
    when the host part can be filled already (fixed text or a setting, the value only in the path), and no host
    when the value is the host."""
    try:
        base = provider.fill(provider.base_url, values) if provider.base_url else ""
    except ConfigurationError:
        base = _filled_origin(provider, values)
    hosts = [urlsplit(base).hostname or ""] if base else []
    for entry in provider.allowed_hosts:
        # An entry may hold a placeholder too (Docusign's {settings.auth_host}); one not yet known adds no host.
        try:
            hosts.append(provider.fill(entry, values))
        except ConfigurationError:
            continue
    return [host for host in hosts if host]


def _filled_origin(provider: Any, values: Dict[str, Dict[str, str]]) -> str:
    """base_url's scheme and host filled on their own, or "" while they need a value not yet known (Zoho Projects'
    https://{settings.api_host}/api/v3/portal/{connection.portal_id} before the portal is picked)."""
    template = provider.base_url
    start = template.find("://")
    end = template.find("/", start + 3 if start >= 0 else 0)
    try:
        return provider.fill(template if end < 0 else template[:end], values)
    except ConfigurationError:
        return ""


# Where an OAuth access token goes unless the profile's auth.key says otherwise. Always the Bearer scheme
# (RFC 6750): the token response's token_type is not a scheme -- HubSpot refuses "bearer", Slack says "user".
BEARER = {"in": "header", "name": "Authorization", "prefix": "Bearer "}


def token_placement(provider: Any) -> Dict[str, Any]:
    """Where an oauth2 instance's access token goes: the profile's auth.key (Shopify's X-Shopify-Access-Token),
    else Authorization: Bearer."""
    return provider.effective.get("key") or BEARER


def placed(placement: Dict[str, Any], credential: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """(headers, query params) that carry a credential where placement says: a header with an optional prefix,
    a query parameter, or HTTP Basic with the credential as the user name (and a fixed password, often none), or as
    the password when the placement names a user name (filled already: Twilio's Account SID, Mailgun's api)."""
    name = placement.get("name") or "Authorization"
    if placement.get("in") == "query":
        return {}, {name: credential}
    if placement.get("in") == "basic":
        if placement.get("username"):
            pair = f"{placement['username']}:{credential}".encode("utf-8")
        else:
            pair = f"{credential}:{placement.get('password') or ''}".encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(pair).decode("ascii")}, {}
    return {name: f"{placement.get('prefix') or ''}{credential}"}, {}


async def _request(provider: Any, url: str, access_token: str, values: Dict[str, Dict[str, str]],
               method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Any:
    """One request with the connection's token, outside the client. The URL must be on the instance's host
    list: the profile names it, and the token must not go anywhere else."""
    hosts = api_hosts(provider, values)
    if not host_allowed(url, hosts):
        raise ConfigurationError(f"integration {provider.name}: the profile's URL {urlsplit(url).hostname} is not "
                                 "on the instance's host list (base_url or allowed_hosts)", config_key="allowed_hosts")
    headers, params = placed(token_placement(provider), access_token)
    started = time.monotonic()
    async with http.client(timeout=provider.timeout, allowed_hosts=hosts) as client:
        response = await http.send(client, method, url, error_code=ERROR_CODE, params=params or None, json=body,
                                   headers={"Accept": "application/json",
                                            **provider.default_headers(values, partial=True), **headers})
    provider.log_request(response, started)
    return response


async def token_still_works(provider: Any, row: Dict[str, Any]) -> bool:
    """Whether the connection's token passes the profile's verify request now. Asked before a 401 ends a
    connection that has no refresh token: a 401 from one endpoint (outside the grant, a glitch) is not proof
    the token is gone. A provider that cannot be asked counts as working: an unknown answer ends nothing."""
    verify = getattr(provider, "verify", None) or provider.effective.get("verify") or {}
    if not verify.get("path") or not provider.base_url:
        return False
    values = provider.value_sets(connection=row.get("connection_values") or {})
    url = provider.fill(provider.base_url, values).rstrip("/") + verify["path"]
    try:
        response = await _request(provider, url, store.read_credentials(row)["access_token"], values,
                                  verify.get("method") or "GET", verify.get("body"))
    except KirakException:
        return True
    return classify(response, provider.effective["errors"]).kind == OK


async def get_json(provider: Any, url: str, access_token: str, values: Dict[str, Dict[str, str]],
                   method: str = "GET", body: Optional[Dict[str, Any]] = None) -> Any:
    """The JSON answer to a request with the connection's token, for the account lookup and the expiry lookup.
    GET, or POST for a service whose endpoints take POST only: with no body (Dropbox), or the profile's fixed
    JSON body (a GraphQL query, Linear)."""
    response = await _request(provider, url, access_token, values, method, body)
    http.classify(response, ERROR_CODE)
    if response.status_code == 204 or not response.content.strip():
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise http.GatewayUnavailable(ERROR_CODE, f"{ERROR_CODE} returned a body that is not JSON") from exc


def optional_str(value: Optional[Any]) -> Optional[str]:
    return None if value is None else str(value)
