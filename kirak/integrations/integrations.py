# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The integrations module: named provider instances, the connection model and the module's router."""

import logging
import os
from pathlib import Path
import asyncio
from typing import Any, Dict, Optional, Tuple

from kirak.core.base_module import BaseModule
from kirak.core import http

from kirak.core.exceptions import ConfigurationError, KirakException
from kirak.core.manifest import IntegrationsManifest
from kirak.core.providers import ProviderSet
from kirak.core.utils.background import run_in_background

from .operations.connect import (
    _finish_connect,
    _open_connect,
    _start_connect,
)
from .client import CallScope, connections as _connections, paginate as _paginate
from .operations.calls import _check_connection, _delete, _get, _patch, _post, _put
from .operations.keys import _save_key
from .operations.webhook import (_handle_webhook, forget_user_events, prune_events, retry_events, run_handlers,
                                 run_within)
from .operations.connections import _disconnect, _list_connections, _list_integrations, _set_site, disconnect_all
from .instances import instance
from .profile_files import find_profile, packaged_profiles, project_profiles
from .profile_rules import merge
from .providers.registry import create_integrations_registry

ENV_PREFIX = "KIRAK_INTEGRATION"
KEYRING_ENV = "KIRAK_AUTH_ENCRYPTION_KEYS"
PROXY_NOT_ALLOWED = "INTEGRATION_PROXY_NOT_ALLOWED"

_logger = logging.getLogger("kirak.integrations")


class IntegrationsModule(BaseModule):
    """Users connect accounts and the app calls their APIs. Routes and operations come in phases 4 and 5;
    this phase validates the setup and creates the connection model."""

    def __init__(self, db_pool: Any = None, auth: Any = None, kirak: Any = None, kirak_instance: Any = None):
        super().__init__(db_pool=db_pool, auth=auth, slug="integrations")
        self._kirak = kirak
        self._kirak_instance = kirak_instance
        self._registry = create_integrations_registry()
        self._providers = self._build_provider_set()
        self._transports: Dict[str, Any] = {}
        self._locks: Dict[Any, asyncio.Lock] = {}
        self._webhook_handlers: Dict[Tuple[str, str], list] = {}
        self._webhook_tasks: set = set()

    def _setup_module(self) -> None:
        self.model_name = "integration_connections"
        self._default_model = "integration_connections"
        self.operations = {
            "_list_integrations": _list_integrations,
            "_list_connections": _list_connections,
            "_start_connect": _start_connect,
            "_open_connect": _open_connect,
            "_finish_connect": _finish_connect,
            "_disconnect": _disconnect,
            "_set_site": _set_site,
            "_get": _get,
            "_post": _post,
            "_put": _put,
            "_patch": _patch,
            "_delete": _delete,
            "_check_connection": _check_connection,
            "_save_key": _save_key,
            "_handle_webhook": _handle_webhook,
        }

    def _build_provider_set(self) -> ProviderSet:
        manifest = (
            self._kirak_instance.manifest.integrations
            if self._kirak_instance and hasattr(self._kirak_instance, "manifest")
            else IntegrationsManifest()
        )
        return ProviderSet(
            self._registry,
            None,
            manifest.providers,
            module=self,
            env_prefix=ENV_PREFIX,
            required=False,
            config_section="integrations",
            has_default=False,   # every call names its integration
        )

    @property
    def instance_names(self) -> list:
        return list(self._providers.names)

    def instance(self, name: str) -> Any:
        return self._providers.get(name)

    def provider_sets(self) -> list:
        return [self._providers]

    async def list_integrations(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "list_integrations", params or {})

    async def list_connections(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "list_connections", params or {})

    async def start_connect(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "start_connect", params)

    async def open_connect(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "open_connect", params)

    async def finish_connect(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "finish_connect", params)

    async def disconnect(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "disconnect", params)

    async def proxy(self, operation: str, params: dict) -> dict:
        """A method operation (get, post, put, patch or delete) through dispatch, as the proxy routes call it.
        An app-owned key is refused: the proxy lets the caller choose any path, method and body, which with the
        app's key is the app owner's whole account. App code calls client() in a route of its own instead."""
        provider = instance(self, params.get("integration"))
        if (provider.TYPE_NAME == "api_key" and provider.key_owner == "app") or getattr(provider, "app_grant", False):
            raise KirakException(
                f"'{provider.name}' uses the app's own key or token, which the proxy routes do not expose. Call it with "
                f"kirak.integrations.client(\"{provider.name}\") in a route of your own.",
                code=PROXY_NOT_ALLOWED, status_code=403)
        return await self.dispatch(self.model_name, operation, params)

    async def handle_webhook(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "handle_webhook", params)

    def on_webhook(self, name: str, event: str = "*"):
        """Register a handler for an integration's webhook events: `@kirak.integrations.on_webhook("github",
        "issues.opened")`. The handler gets (event, connection): the event's name and body, and the connection the
        event belongs to (its id, label and scopes), or None when no connection matches. "*" is every event."""
        def decorator(handler):
            self._webhook_handlers.setdefault((name, event), []).append(handler)
            return handler
        return decorator

    def webhook_handlers_for(self, name: str, event: str) -> list:
        return [handler for (instance_name, pattern), handlers in self._webhook_handlers.items()
                if instance_name == name and pattern in ("*", event) for handler in handlers]

    async def run_webhook_handlers(self, name: str, event: str, data: Any, connection: Any, row_id: Any,
                                   budget: float) -> Optional[str]:
        """Run the event's handlers, waiting up to budget seconds: their outcome (processed or failed), or None
        when they are still running; the run then finishes in the background and the event row keeps the outcome."""
        task = run_in_background(run_handlers(self, name, event, data, connection, row_id))
        self._webhook_tasks.add(task)
        task.add_done_callback(self._webhook_tasks.discard)
        return await run_within(task, budget)

    async def retry_webhook_events(self, limit: int = 100) -> int:
        """Run again the webhook events whose run was lost (the worker stopped) or that failed and are due, up to
        five runs each; returns how many ran. Call it from a scheduled job, every minute or so."""
        return await retry_events(self, limit)

    async def drain_webhooks(self) -> None:
        """Wait for the background handlers to finish (shutdown, and tests)."""
        while self._webhook_tasks:
            await asyncio.gather(*list(self._webhook_tasks), return_exceptions=True)

    async def prune_webhook_events(self, days: int = 7) -> int:
        """Delete the webhook event rows older than `days` (the payloads go with them). Call it from a scheduled job."""
        return await prune_events(self, days)

    async def save_key(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "save_key", params)

    async def check_connection(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "check_connection", params)

    async def set_site(self, params: Optional[dict] = None) -> dict:
        return await self.dispatch(self.model_name, "set_site", params)

    def client(self, name: str, *, user_id: Any = None, connection_id: Any = None) -> CallScope:
        """`async with module.client("github") as gh:` gives an httpx.AsyncClient with the user's credentials, for
        the signed-in user, or for user_id (system code), or for one connection_id."""
        return CallScope(self, name, user_id=user_id, connection_id=connection_id)

    async def connections(self, name: str, user_id: Any = None) -> list:
        return await _connections(self, name, user_id=user_id)

    def paginate(self, name: str, path: str, *, params: Optional[dict] = None, user_id: Any = None,
                 connection_id: Any = None, items_path: Optional[str] = None, next_path: Optional[str] = None,
                 body: Optional[dict] = None):
        """Every item of a paged list: `async for item in kirak.integrations.paginate("github", "/user/repos")`.
        items_path / next_path override the profile's for this call (`items_path="files"` for Google Drive). A
        body makes every page a POST with the paging values in the body (Dropbox's list_folder, Notion's search)."""
        return _paginate(self, name, path, params=params, user_id=user_id, connection_id=connection_id,
                         items_path=items_path, next_path=next_path, body=body)

    async def get(self, name: str, path: str, *, user_id: Any = None, connection_id: Any = None, **kwargs: Any):
        return await self._call("get", name, path, user_id, connection_id, **kwargs)

    async def post(self, name: str, path: str, *, user_id: Any = None, connection_id: Any = None, **kwargs: Any):
        return await self._call("post", name, path, user_id, connection_id, **kwargs)

    async def put(self, name: str, path: str, *, user_id: Any = None, connection_id: Any = None, **kwargs: Any):
        return await self._call("put", name, path, user_id, connection_id, **kwargs)

    async def patch(self, name: str, path: str, *, user_id: Any = None, connection_id: Any = None, **kwargs: Any):
        return await self._call("patch", name, path, user_id, connection_id, **kwargs)

    async def delete(self, name: str, path: str, *, user_id: Any = None, connection_id: Any = None, **kwargs: Any):
        return await self._call("delete", name, path, user_id, connection_id, **kwargs)

    async def _call(self, method: str, name: str, path: str, user_id: Any, connection_id: Any, **kwargs: Any):
        async with self.client(name, user_id=user_id, connection_id=connection_id) as api:
            return await api.request(method.upper(), path, **kwargs)

    def dependency(self, name: str):
        """A FastAPI dependency: the signed-in user's client for the route, closed after the response."""
        module = self

        async def _client():
            async with module.client(name) as api:
                yield api

        return _client

    def transport_for(self, provider: Any) -> Any:
        """The transport all calls to one instance share, so connections are pooled across requests."""
        if provider.name not in self._transports:
            self._transports[provider.name] = http.transport()
        return self._transports[provider.name]

    def refresh_lock(self, row_id: Any) -> asyncio.Lock:
        """The per-connection lock of this process; the lease in the row covers the other workers."""
        if row_id not in self._locks:
            self._locks[row_id] = asyncio.Lock()
        return self._locks[row_id]

    async def disconnect_all(self, user_id: Any) -> int:
        """Revoke and delete every connection of a user. Call it before deleting the user (the table cannot
        cascade on the users table)."""
        return await disconnect_all(self, user_id)

    async def account_closed(self, user_id: Any) -> None:
        """Revoked at close, not at purge: a closed account keeps no live access at the providers."""
        await forget_user_events(self, user_id)
        await disconnect_all(self, user_id)

    async def purge_account(self, user_id: Any) -> None:
        await self.account_closed(user_id)

    def effective_config(self, instance: Dict[str, Any]) -> Dict[str, Any]:
        """The instance's configuration with its profile's facts under it (kirak.json wins)."""
        name = instance.get("profile")
        if not name:
            return merge({}, instance)
        project = self._project_profiles()
        profile = find_profile(str(name), project)
        if profile is None:
            raise ConfigurationError(
                f"integration profile '{name}' is neither bundled nor a valid integrations/{name}.json "
                "(run kirak validate to see the problems in the file)",
                config_key="profile")
        if name in project and name in packaged_profiles():
            _logger.info("integration '%s' uses integrations/%s.json in place of the bundled '%s' profile",
                         instance.get("name"), name, name)
        return merge(profile, instance)

    def _project_profiles(self) -> Dict[str, Any]:
        path = getattr(getattr(self._kirak_instance, "manifest", None), "_path", None)
        if not path:
            return {}
        profiles, _ = project_profiles(Path(path).parent)
        return profiles

    def validate_startup(self) -> None:
        # No fallback to the JWT secret: stored tokens must not depend on it.
        if not os.getenv(KEYRING_ENV, "").strip():
            raise ConfigurationError(
                f"The integrations module needs {KEYRING_ENV} (base64 keys, comma separated). "
                "Stored tokens and keys are encrypted with it.",
                config_key=KEYRING_ENV,
            )

    def router(self) -> Any:
        from .router import get_router
        return get_router(self)
