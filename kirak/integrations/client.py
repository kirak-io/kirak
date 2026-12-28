# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The authenticated client: `client()` returns a real httpx.AsyncClient that adds the connection's credentials to
every request, refreshes the token when it must, and sends only to the instance's hosts. The methods get, post,
put, patch and delete are one-call shortcuts; `connections()` lists a user's connections.

The client's pool is the module's: one transport per instance, shared by every call. Closing a call's client
closes its request state and leaves the pool open."""
import asyncio
import logging
import random
import time
from datetime import timedelta
from typing import Any, AsyncIterator, Dict, Optional

import httpx

from kirak.core import http
from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.http import KIND_REJECTED, GatewayError
from kirak.monitoring.audit import record_integration_call

from . import app_token, quota, refresh, store
from .instances import api_hosts, instance, placed, token_placement
from .operations.connections import describe
from .provider_errors import TOKEN_INVALID, Answer, classify, needs_body
from .tokens import PROVIDER_ERROR, dotted, utc_now

logger = logging.getLogger(__name__)

LAST_USED_INTERVAL = timedelta(seconds=60)
RECENT_REFRESH = timedelta(seconds=60)
HOST_ERROR_CODE = "INTEGRATION_HOST_NOT_ALLOWED"
DEFAULT_FIRST_PAGE = 1


class CallClient(httpx.AsyncClient):
    """The client a caller gets. aclose() ends this call only; the shared transport stays open for the next one."""

    _quota_scope: Optional[tuple] = None  # (provider, connection id), set by build()

    async def aclose(self) -> None:
        return None

    @property
    def quota(self) -> Optional[Dict[str, Any]]:
        """The provider's last known rate limit for this call's connection (or the instance), as this process saw
        it: remaining, limit and reset_at (epoch seconds) of the most constrained limit, and `limits` with each by
        name (OpenAI's requests and tokens). None until a response has said what it is."""
        if self._quota_scope is None:
            return None
        known = quota.quotas_of(*self._quota_scope)
        tightest = quota.quota_of(*self._quota_scope)
        if tightest is None:
            return None
        view = lambda q: {"remaining": q.remaining, "limit": q.limit, "reset_at": q.reset_at}  # noqa: E731
        return {**view(tightest), "limits": {name: view(q) for name, q in known.items()}}


def _replayable(request: httpx.Request) -> bool:
    """A request whose body can be sent again: no body, or bytes. Any other stream (a file, a generator, a
    multipart form) is sent once, so a 401 is returned as it is."""
    return request.stream is None or isinstance(request.stream, httpx.ByteStream)


def _audit(provider: Any, request: httpx.Request, response: httpx.Response, started: float,
           connection_id: Any) -> None:
    """One audited call, when the instance has audit_requests on (and the sample draws it). The record has the
    path without its query, never a header, a token, a key or a body."""
    if not provider.audit_requests or random.random() >= provider.audit_sample_rate:
        return
    record_integration_call({
        "integration": provider.name,
        "method": request.method,
        "host": request.url.host,
        "path": request.url.path,
        "status": response.status_code,
        "duration_ms": (time.monotonic() - started) * 1000,
        "bytes": int(response.headers.get("content-length") or 0),
        "connection_id": None if connection_id is None else str(connection_id),
    })


async def _classified(response: httpx.Response, errors: Dict[str, Any]) -> Answer:
    if needs_body(response, errors):
        await response.aread()
    return classify(response, errors)


def _refresh_may_help(answer: Answer, row: Dict[str, Any]) -> bool:
    """Whether an invalid token is worth a refresh. A name the provider gave for it (Slack's token_revoked,
    invalid_token in the challenge) always is. A plain 401 is not when the token was issued or refreshed within
    the last minute: then it is not expired (a provider without a profile entry may answer a missing scope with
    a plain 401), and refreshing on every such call would churn tokens."""
    if answer.named:
        return True
    last = row.get("refreshed_at")
    return last is None or utc_now() - last >= RECENT_REFRESH


def _place_key(request: httpx.Request, placement: Dict[str, Any], key: str) -> None:
    """The key or token goes where the profile or kirak.json says: a header (with an optional prefix) or a query
    param."""
    headers, params = placed(placement, key)
    request.headers.update(headers)
    if params:
        request.url = request.url.copy_merge_params(params)


CALL_WITH_CLIENT_SECRET = "client_secret"


def _call_credential(provider: Any, credentials: Dict[str, Any]) -> str:
    """The credential an oauth2 call carries: the connection's access token, or with auth.call_with client_secret the
    app's client secret (Stripe Connect's platform key; the connection's account goes in a header)."""
    if provider.effective.get("call_with") != CALL_WITH_CLIENT_SECRET:
        return credentials["access_token"]
    if not provider.client_secret:
        raise ConfigurationError(f"integrations.providers.{provider.name}.client_secret is not set, which "
                                 "auth.call_with client_secret needs", config_key="client_secret")
    return provider.client_secret


class ConnectionAuth(httpx.Auth):
    """Credentials of a saved connection: a bearer token (oauth2), or the user's own key (api_key). The token is
    refreshed before the request when it is near expiry, and once after a 401."""

    def __init__(self, module: Any, provider: Any, row: Dict[str, Any]) -> None:
        self.module = module
        self.provider = provider
        self.row = row

    async def async_auth_flow(self, request: httpx.Request):
        started = time.monotonic()
        self.row = await refresh.ensure_fresh(self.module, self.provider, self.row)
        connection_id = self.row.get("id")
        self._apply(request)
        refreshed = attempts = 0
        while True:
            await quota.hold(self.provider, connection_id, request.url.path)
            response = yield request
            await quota.after_response(self.provider, connection_id, response, request.url.path)
            answer = await _classified(response, self.provider.effective["errors"])
            if answer.kind == TOKEN_INVALID and not refreshed and _replayable(request) \
                    and _refresh_may_help(answer, self.row):
                refreshed = 1
                row = await refresh.after_unauthorized(self.module, self.provider, connection_id,
                                                       self.row["version"], answer.code or "unauthorized",
                                                       named=answer.named)
                if row is not None:
                    self.row = row
                    self._apply(request)
                    continue
            delay = quota.should_retry(self.provider, request.method, response, attempts)
            if delay is None:
                break
            attempts += 1
            await asyncio.sleep(delay)
        await self._touch()
        self.module.logger.debug("integration %s %s %s%s %s %dms", self.provider.name, request.method,
                                 request.url.host, request.url.path, response.status_code,
                                 int((time.monotonic() - started) * 1000))
        _audit(self.provider, request, response, started, connection_id)

    def _apply(self, request: httpx.Request) -> None:
        credentials = store.read_credentials(self.row)
        request.headers.update(self.provider.timed_headers(
            self.provider.value_sets(connection=self.row.get("connection_values") or {})))
        if self.provider.TYPE_NAME == "oauth2":
            _place_key(request, token_placement(self.provider), _call_credential(self.provider, credentials))
            return
        _place_key(request, self.provider.placement, credentials["api_key"])

    async def _touch(self) -> None:
        """last_used_at, written at most once a minute per connection."""
        last = self.row.get("last_used_at")
        if last is not None and utc_now() - last < LAST_USED_INTERVAL:
            return
        await store.update_where(self.module._kirak, {"id": self.row["id"]}, {"last_used_at": utc_now()})


class AppKeyAuth(httpx.Auth):
    """The app's own key, from the environment (key_owner app). No connection row."""

    def __init__(self, provider: Any, key: str) -> None:
        self.provider = provider
        self.key = key

    async def async_auth_flow(self, request: httpx.Request):
        started = time.monotonic()
        _place_key(request, self.provider.placement, self.key)
        request.headers.update(self.provider.timed_headers(self.provider.value_sets()))
        attempts = 0
        while True:
            await quota.hold(self.provider, None, request.url.path)
            response = yield request
            await quota.after_response(self.provider, None, response, request.url.path)
            delay = quota.should_retry(self.provider, request.method, response, attempts)
            if delay is None:
                break
            attempts += 1
            await asyncio.sleep(delay)
        _audit(self.provider, request, response, started, None)


async def caller_user_id(module: Any) -> Any:
    """The signed-in user of the current request or call, as dispatch decides it -- so the developer's own route
    needs no code to set it -- or None (guest, or the system without a user)."""
    from kirak.auth.operations.get_current_user import current_caller

    user = await current_caller(module.auth)
    if user.get("role") in (None, "guest", "system"):
        return None
    return user.get("user_id") or user.get("id")


async def resolve_row(module: Any, provider: Any, user_id: Any, connection_id: Any) -> Dict[str, Any]:
    """The connection a call uses. connection_id wins; else the user's only connection. Kirak never guesses whose
    account a call is for: no user, or several connections without a connection_id, is refused."""
    if connection_id is not None:
        rows = await store.find(module._kirak, {"id": connection_id, "integration": provider.name})
        if not rows or (user_id is not None and rows[0]["user_id"] != user_id):
            raise KirakException("No such connection", code="INTEGRATION_CONNECTION_NOT_FOUND", status_code=404)
        return rows[0]
    if user_id is None:
        user_id = await caller_user_id(module)
    if user_id is None:
        raise KirakException("The client needs a user: pass user_id or connection_id",
                             code="INTEGRATION_USER_REQUIRED", status_code=400)
    rows = await store.find(module._kirak, {"integration": provider.name, "user_id": user_id})
    if not rows:
        raise KirakException(f"The user has no {provider.name} connection", code="INTEGRATION_NOT_CONNECTED",
                             status_code=409)
    if len(rows) > 1:
        raise KirakException("The user has several connections to this integration: pass connection_id",
                             code="INTEGRATION_CONNECTION_REQUIRED", status_code=400)
    return rows[0]


async def build(module: Any, name: str, user_id: Any = None, connection_id: Any = None) -> CallClient:
    provider = instance(module, name)
    if provider.TYPE_NAME == "api_key" and provider.key_owner == "app":
        if not provider.api_key:
            raise ConfigurationError(f"KIRAK_INTEGRATION_{name.upper()}_API_KEY is not set",
                                     config_key="api_key")
        auth: httpx.Auth = AppKeyAuth(provider, provider.api_key)
        values = provider.value_sets()
    else:
        if getattr(provider, "app_grant", False):
            row = await app_token.app_row(module, provider)
        else:
            row = await resolve_row(module, provider, user_id, connection_id)
        if row.get("status") != "active":
            raise refresh.needs_reauth()
        await refresh.ensure_readable(module, provider, row)
        row = await refresh.rekey_if_stale(module, row)
        auth = ConnectionAuth(module, provider, row)
        values = provider.value_sets(connection=row.get("connection_values") or {})
    base = provider.fill(provider.base_url, values) if provider.base_url else ""
    if not base:
        raise ConfigurationError(f"integrations.providers.{name}.base_url is not set", config_key="base_url")
    client = http.client(timeout=provider.timeout, allowed_hosts=api_hosts(provider, values),
                         host_error_code=HOST_ERROR_CODE, transport=module.transport_for(provider),
                         base_url=base, auth=auth, client_class=CallClient)
    client.headers.update(provider.default_headers(values))  # a request's own headers win; auth sets its own
    client.params = provider.default_params(values)  # a request's own query param of the same name wins
    client._quota_scope = (provider, getattr(auth, "row", {}).get("id") if isinstance(auth, ConnectionAuth) else None)
    return client


class CallScope:
    """`async with module.client(name) as api:` builds the client on entry and closes the call's state on exit."""

    def __init__(self, module: Any, name: str, user_id: Any = None, connection_id: Any = None) -> None:
        self.module = module
        self.name = name
        self.user_id = user_id
        self.connection_id = connection_id
        self._client: Optional[CallClient] = None

    async def __aenter__(self) -> CallClient:
        self._client = await build(self.module, self.name, self.user_id, self.connection_id)
        return self._client

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self._client.aclose()


async def connections(module: Any, name: str, user_id: Any = None) -> list:
    """The connections of a user to an integration, described without credentials."""
    user_id = user_id if user_id is not None else await caller_user_id(module)
    if user_id is None:
        raise KirakException("connections needs a user: pass user_id", code="INTEGRATION_USER_REQUIRED",
                             status_code=400)
    instance(module, name)
    rows = await store.find(module._kirak, {"integration": name, "user_id": user_id})
    return [describe(row) for row in rows]


def _next_page(spec: Dict[str, Any], response: httpx.Response, body: Any, items: list,
               path: str, query: Dict[str, Any]) -> Optional[tuple]:
    """(path, query) of the next page, or None after the last one, for the profile's pagination style. query is
    the request body instead when the pages are POSTed (paginate() given a body)."""
    style = spec.get("style")
    if spec.get("more") and dotted(body, spec["more"]) is not True:
        return None
    if style == "link_header":
        target = response.links.get("next", {}).get("url")
        return (target, {}) if target else None
    if style == "next_url":
        target = dotted(body, spec.get("next"))
        return (target, {}) if target else None
    if style == "cursor":
        if spec.get("next_from_last"):
            cursor = dotted(items[-1], spec["next_from_last"]) if items else None
        else:
            cursor = dotted(body, spec.get("next"))
        if not cursor:
            return None
        if spec.get("continue_path"):
            return (spec["continue_path"], {spec["param"]: cursor})
        return (path, {**query, spec["param"]: cursor})
    if style == "offset":
        offset = int(query.get(spec["offset_param"], 0)) + len(items)
        total = dotted(body, spec.get("total")) if spec.get("total") else None
        if not items or (total is not None and offset >= int(total)):
            return None
        return (path, {**query, spec["offset_param"]: offset})
    if style == "page":
        if not items:
            return None
        return (path, {**query, spec["param"]: int(query.get(spec["param"], 1)) + 1})
    raise ConfigurationError(f"the profile's pagination style '{style}' is not known", config_key="pagination")


def _under_base(target: str, base_path: str) -> str:
    """A next link without a host, as a path under the instance's base URL. Salesforce's nextRecordsUrl starts at
    the host (/services/data/v60.0/query/...), so it repeats the base URL's own path."""
    base = base_path.rstrip("/") + "/"
    return target[len(base) - 1:] if base != "/" and target.startswith(base) else target


async def paginate(module: Any, name: str, path: str, *, params: Optional[Dict[str, Any]] = None,
                   user_id: Any = None, connection_id: Any = None, items_path: Optional[str] = None,
                   next_path: Optional[str] = None, body: Optional[Dict[str, Any]] = None) -> AsyncIterator[Any]:
    """Every item of a paged list, across the pages, through the connection's client (so every page is checked
    against the instance's hosts). The profile's pagination section says how the next page is found and where
    the items are; items_path and next_path override its items_path and next for this call, for a profile that
    covers several APIs (Google: Drive lists `files`, Calendar `items`, Gmail `messages`).

    With a body, every page is a POST with a JSON body, and the cursor, page size, offset or page number go in
    the body instead of the query (Dropbox's list_folder, Notion's search). params still go in the query.

    A page that repeats the one before ends the list: Smartsheet answers a page number past the end with its last
    page, and a list that is not paged ignores the paging parameter. So does a 204, which has no body: Zoho CRM
    answers a search with no match with it."""
    provider = instance(module, name)
    spec = dict(provider.effective.get("pagination") or {})
    if not spec.get("style"):
        raise ConfigurationError(f"integration {name}: its profile has no pagination section", config_key="pagination")
    if items_path:
        spec["items_path"] = items_path
    if next_path:
        spec["next"] = next_path
    in_body = body is not None
    if in_body and spec["style"] in ("link_header", "next_url"):
        raise ConfigurationError(f"integration {name}: its pagination style '{spec['style']}' pages by URL; "
                                 "paginate() takes a body only with the cursor, offset or page style",
                                 config_key="pagination")
    query: Dict[str, Any] = dict(params or {})
    # The paging values go where the provider reads them: the query, or the JSON body of a POSTed list.
    paging: Dict[str, Any] = dict(body or {}) if in_body else query
    if spec.get("size_param") and spec.get("max_size"):
        paging.setdefault(spec["size_param"], spec["max_size"])
    if spec["style"] == "offset":
        paging.setdefault(spec["offset_param"], 0)
    if spec["style"] == "page":
        paging.setdefault(spec["param"], spec.get("first", DEFAULT_FIRST_PAGE))
    previous: Optional[list] = None
    async with module.client(name, user_id=user_id, connection_id=connection_id) as api:
        while True:
            if in_body:
                response = await api.post(path, params=query or None, json=paging)
            else:
                response = await api.get(path, params=query or None)
            http.classify(response, "INTEGRATION_PROVIDER")
            if response.status_code == 204:
                return
            page = response.json()
            items = dotted(page, spec.get("items_path")) if spec.get("items_path") else page
            if not isinstance(items, list):
                fields = ", ".join(k for k, v in page.items() if isinstance(v, list)) if isinstance(page, dict) else ""
                hint = f" (lists in it: {fields})" if fields else ""
                raise GatewayError(PROVIDER_ERROR, f"A page has no list of items at items_path "
                                   f"'{spec.get('items_path') or ''}'{hint}: pass items_path to paginate()",
                                   KIND_REJECTED)
            if items and items == previous:
                logger.debug("integration %s: %s repeated a page; the list ends there", name, path)
                return
            previous = items
            for item in items:
                yield item
            following = _next_page(spec, response, page, items, path, paging)
            if following is None:
                return
            path, paging = following
            path = _under_base(path, api.base_url.path) if spec["style"] in ("link_header", "next_url") else path
            if not in_body:
                query = paging
