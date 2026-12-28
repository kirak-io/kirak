# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The sign-in flow of kirak.auth.oauth_server, apart from HTTP (routes.py)."""
from __future__ import annotations

import hmac
from typing import Any, Dict, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from kirak.auth.social.redirect import _CHALLENGE, _VERIFIER, PKCE_S256, _challenge_of
from kirak.auth.utils.connected_apps import end_connected_apps
from kirak.core.utils.ids import uuid7

from . import sealed
from .clients import ClientDirectory
from .protocol import (
    ACCESS_DENIED, INVALID_GRANT, INVALID_REQUEST, INVALID_TARGET, UNSUPPORTED_GRANT_TYPE,
    UNSUPPORTED_RESPONSE_TYPE, OAuthError, Resource, is_loopback_redirect, same_resource, with_params,
)
from .tokens import TokenIssuer, TokenReader, allowed_user

SIGN_IN_PATH = "/oauth/sign-in"
MAX_STATE_LENGTH = 2000
_INVALID_CODE = "The authorization code is invalid, expired or was already used"
_REQUEST_EXPIRED = "This sign-in request has expired or was already answered. Start again from the app."


class RedirectError(Exception):
    """An error the client is told by sending the browser back to it."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


class OAuthServer:
    def __init__(self, auth: Any, settings: Any, issuer: str, resources: Iterable[Resource]):
        self.auth = auth
        self.settings = settings
        self.issuer = issuer
        self.resources: Dict[str, Resource] = {resource.name: resource for resource in resources}
        self.clients = ClientDirectory(auth.kirak, settings.registration == "open")
        self.tokens = TokenIssuer(auth, issuer, settings.access_token_minutes, settings.refresh_token_days)

    @property
    def sign_in_url(self) -> str:
        return self.settings.login_page_url or self.issuer + SIGN_IN_PATH

    def resource_metadata_url(self, resource: Resource) -> str:
        """Where a server's metadata is: the well-known part goes before the URL's path (RFC 9728)."""
        parts = urlsplit(resource.url)
        return f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"

    def token_reader(self, resource: Resource) -> TokenReader:
        return TokenReader(self.auth, resource)

    def resource_metadata(self, resource: Resource) -> Dict[str, Any]:
        return {
            "resource": resource.url,
            "resource_name": resource.description,
            "authorization_servers": [self.issuer],
            "scopes_supported": [resource.scope],
            "bearer_methods_supported": ["header"],
        }

    def metadata(self) -> Dict[str, Any]:
        answer = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "revocation_endpoint": f"{self.issuer}/oauth/revoke",
            "scopes_supported": [resource.scope for resource in self.resources.values()],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": [PKCE_S256],
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": self.clients.open_registration,
        }
        if self.clients.open_registration:
            answer["registration_endpoint"] = f"{self.issuer}/oauth/register"
        return answer

    # ---- authorize ----

    async def authorize(self, query: Mapping[str, str]) -> str:
        """The sign-in page's URL for a client's request. Raises OAuthError, to show the person,
        until the redirect URI is known to be the client's; RedirectError after."""
        client_id, redirect_uri = query.get("client_id"), query.get("redirect_uri")
        if not client_id or not redirect_uri:
            raise OAuthError(INVALID_REQUEST, "client_id and redirect_uri are required")
        client = await self.clients.find(client_id)
        if not client.allows(redirect_uri):
            raise OAuthError(INVALID_REQUEST, "redirect_uri is not one of the app's registered addresses")
        state = query.get("state")
        try:
            resource = self._check_request(query)
        except OAuthError as exc:
            raise RedirectError(self._answer_url(redirect_uri, state, error=exc.code,
                                                 error_description=exc.description)) from exc
        request = sealed.seal(self.auth, sealed.REQUEST, {
            "client": client.summary(),
            "redirect_uri": redirect_uri,
            "code_challenge": query["code_challenge"],
            "server": resource.name,
            "state": state,
        })
        return with_params(self.sign_in_url, {"oauth_request": request})

    def _check_request(self, query: Mapping[str, str]) -> Resource:
        if query.get("response_type") != "code":
            raise OAuthError(UNSUPPORTED_RESPONSE_TYPE, "response_type must be code")
        if query.get("code_challenge_method") != PKCE_S256 or not _CHALLENGE.match(query.get("code_challenge") or ""):
            raise OAuthError(INVALID_REQUEST, "PKCE is required: code_challenge with code_challenge_method S256")
        if len(query.get("state") or "") > MAX_STATE_LENGTH:
            raise OAuthError(INVALID_REQUEST, f"state must be at most {MAX_STATE_LENGTH} characters")
        resource = self.find_resource(query.get("resource"))
        return resource or self._resource_of_scope(query.get("scope"))

    def find_resource(self, url: Optional[str]) -> Optional[Resource]:
        """The MCP server a resource parameter names; None without one."""
        if not url:
            return None
        for resource in self.resources.values():
            if same_resource(url, resource.url):
                return resource
        raise OAuthError(INVALID_TARGET, "resource is not the URL of an MCP server of this app")

    def _resource_of_scope(self, scope: Optional[str]) -> Resource:
        """For a client that sends no resource parameter: the one server its scope names, or the
        app's only server."""
        named = [r for r in self.resources.values() if r.scope in (scope or "").split()]
        candidates = named or list(self.resources.values())
        if len(candidates) != 1:
            raise OAuthError(INVALID_TARGET, "resource is required: the URL of the MCP server")
        return candidates[0]

    def _answer_url(self, redirect_uri: str, state: Optional[str], **params: str) -> str:
        return with_params(redirect_uri, {**params, "state": state, "iss": self.issuer})

    # ---- the sign-in page ----

    def _open_request(self, value: Any) -> Dict[str, Any]:
        request = sealed.unseal(self.auth, sealed.REQUEST, value)
        if request is None or request["server"] not in self.resources:
            raise OAuthError(INVALID_REQUEST, _REQUEST_EXPIRED)
        return request

    def describe_request(self, value: Any) -> Dict[str, Any]:
        """What the consent page shows."""
        request = self._open_request(value)
        client, resource = request["client"], self.resources[request["server"]]
        redirect = urlsplit(request["redirect_uri"])
        return {
            "client": {"name": client["name"], "uri": client["uri"], "verified_host": client["verified_host"]},
            "redirect_host": redirect.hostname or f"{redirect.scheme}:",
            "redirect_is_local": is_loopback_redirect(request["redirect_uri"]),
            "server": {"name": resource.name, "description": resource.description},
            "scope": resource.scope,
        }

    async def decide(self, value: Any, approve: bool, user_id: Any) -> str:
        """Where the browser goes after the user's answer: back to the client, with a code or
        with access_denied."""
        request = self._open_request(value)
        resource = self.resources[request["server"]]
        if approve:
            await allowed_user(self.auth, user_id, resource)
        if not await sealed.spend(self.auth, request):
            raise OAuthError(INVALID_REQUEST, _REQUEST_EXPIRED)
        if not approve:
            return self._answer_url(request["redirect_uri"], request["state"], error=ACCESS_DENIED,
                                    error_description="The user did not approve the request")
        code = sealed.seal(self.auth, sealed.CODE, {
            "grant_id": str(uuid7()),
            "user_id": str(user_id),
            "client": request["client"],
            "redirect_uri": request["redirect_uri"],
            "code_challenge": request["code_challenge"],
            "server": request["server"],
        })
        return self._answer_url(request["redirect_uri"], request["state"], code=code)

    # ---- tokens ----

    async def token(self, form: Mapping[str, str]) -> Dict[str, Any]:
        client_id = form.get("client_id")
        if not client_id:
            raise OAuthError(INVALID_REQUEST, "client_id is required")
        grant_type = form.get("grant_type")
        if grant_type == "refresh_token":
            return await self.tokens.refresh(form.get("refresh_token"), client_id, self.resources,
                                             self.find_resource(form.get("resource")))
        if grant_type == "authorization_code":
            return await self._exchange_code(form, client_id)
        raise OAuthError(UNSUPPORTED_GRANT_TYPE, "grant_type must be authorization_code or refresh_token")

    async def _exchange_code(self, form: Mapping[str, str], client_id: str) -> Dict[str, Any]:
        code = sealed.unseal(self.auth, sealed.CODE, form.get("code"))
        if code is None:
            raise OAuthError(INVALID_GRANT, _INVALID_CODE)
        # Spent before the rest is checked, so the verifier cannot be guessed at.
        if not await sealed.spend(self.auth, code):
            # A code used twice was seen by someone else: what it opened ends.
            await end_connected_apps(self.auth, code["user_id"], code["grant_id"])
            raise OAuthError(INVALID_GRANT, _INVALID_CODE)
        verifier = form.get("code_verifier") or ""
        proven = _VERIFIER.match(verifier) and hmac.compare_digest(_challenge_of(verifier), code["code_challenge"])
        if not proven or client_id != code["client"]["id"] or form.get("redirect_uri") != code["redirect_uri"]:
            raise OAuthError(INVALID_GRANT, _INVALID_CODE)
        resource = self.resources.get(code["server"])
        if resource is None or self.find_resource(form.get("resource")) not in (None, resource):
            raise OAuthError(INVALID_TARGET, "The code is for another MCP server")
        return await self.tokens.connect(code["grant_id"], code["user_id"], code["client"], resource)

    async def revoke(self, form: Mapping[str, str]) -> None:
        if not form.get("token"):
            raise OAuthError(INVALID_REQUEST, "token is required")
        await self.tokens.revoke(form["token"], form.get("client_id"), self.resources)
