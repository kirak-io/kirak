# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The oauth2 provider type: a user connects their own account. This class builds the authorize URL and the
token and revoke requests, from the effective configuration; the connect flow (operations/connect.py) and
the client (client.py) call it."""
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from kirak.core import http
from kirak.core.exceptions import ConfigurationError
from kirak.core.provider_check import (
    CHECK_INCONCLUSIVE, CHECK_NOT_SUPPORTED, CREDENTIALS_INVALID, CREDENTIALS_MALFORMED, CREDENTIALS_MISSING, LIVE,
    OFFLINE, REDIRECT_URI_MISMATCH, CheckResult, http_request, provider_error_code,
)

from ..profile_rules import CLIENT_ID, GRANT_CLIENT_CREDENTIALS, GRANT_CODE, GRANTS, placeholders
from .base import PENDING, IntegrationProvider

ERROR_CODE = "INTEGRATION_PROVIDER"
# A token request whose code cannot be valid: the provider's answer tells whether the client was accepted.
CHECK_CODE = "kirak-integration-check-invalid-code"
CODE_REJECTED = frozenset({"invalid_grant", "bad_verification_code", "invalid_code"})
CLIENT_REJECTED = frozenset({"invalid_client", "unauthorized_client", "incorrect_client_credentials"})
# Given only once the client was accepted (GitHub): the callback is not registered with the provider.
REDIRECT_REJECTED = frozenset({"redirect_uri_mismatch"})
PRIVATE_KEY_JWT = "private_key_jwt"
PUBLIC_CLIENT = "none"  # token_auth: a public client sends only its id, and must use PKCE (RFC 7636)
SECRET_HEADER = "secret_header"  # a revoke's client_auth: the secret in Authorization (Square)
JWT_BEARER = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"  # RFC 7523 section 2.2
DEFAULT_JWT_LIFETIME = 300
JWT_REUSE_MARGIN = 60  # a JWT standing in for the secret is signed again this long before it expires
TOKEN_URL = "{token_url}"
# The key types an algorithm needs.
JWT_KEY_TYPES = {"ES": ec.EllipticCurvePrivateKey, "RS": rsa.RSAPrivateKey, "PS": rsa.RSAPrivateKey}
# A refresh holds the user's call: a hanging token endpoint fails it after this (or the instance timeout).
REFRESH_TIMEOUT_SECONDS = 15.0
# The profile's auth.check: which request proves the client credentials.
CHECK_CLIENT_CREDENTIALS = "client_credentials"
CHECK_NONE = "none"


class OAuth2Integration(IntegrationProvider):
    TYPE_NAME = "oauth2"
    SECRET_FIELDS = ("client_secret", "webhook_secret", "private_key")

    def __init__(self, config: Dict[str, Any], module: Any = None) -> None:
        super().__init__(config, module)
        effective = self.effective
        self.client_id: Optional[str] = config.get("client_id")
        # The name the service gives the client id in the authorize URL and token request bodies (TikTok's
        # client_key); the value is always the instance's client_id.
        self.client_id_param: str = effective["client_id_param"]
        self.authorize_url: Optional[str] = config.get("authorize_url") or effective["authorize_url"]
        self.token_url: Optional[str] = config.get("token_url") or effective["token_url"]
        self.refresh_url: Optional[str] = config.get("refresh_url") or effective["refresh_url"]
        self.revoke_url: Optional[str] = config.get("revoke_url") or effective["revoke_url"]
        # The profile's auth.revoke, for a service that does not revoke the RFC 7009 way.
        self.revoke_spec: Dict[str, Any] = dict(effective.get("revoke") or {})
        self.scope: Any = config.get("scope")
        self._scopes: List[str] = list(effective["scopes"])
        self.scope_param = effective["scope_param"]
        self.scope_separator = effective["scope_separator"]
        self.authorize_params: Dict[str, Any] = {**effective["authorize_params"], **(config.get("authorize_params") or {})}
        # Standard authorize fields the service does not take (Amazon's consent URL has application_id and state).
        self.authorize_omit = frozenset(effective["authorize_omit"])
        # A registered name sent as redirect_uri instead of the callback URL (eBay's RuName), from settings.
        self.redirect_uri_template: Optional[str] = effective["redirect_uri"]
        # The callback field that holds the code (Amazon's spapi_oauth_code).
        self.code_param: str = effective["code_param"]
        self.login_hop: Dict[str, Any] = effective["login_hop"]
        self.grant: str = config.get("grant") or GRANT_CODE
        if self.grant not in GRANTS:
            raise ConfigurationError(f"integrations.providers.{self.name}.grant must be one of {', '.join(GRANTS)}",
                                     config_key="grant")
        if self.grant not in effective["grants"]:
            raise ConfigurationError(f"integrations.providers.{self.name}.grant is {self.grant}, which its profile "
                                     "does not support (auth.grants)", config_key="grant")
        self.token_params: Dict[str, str] = effective["token_params"]
        self.client_credentials_params: Dict[str, str] = effective["client_credentials_params"]
        self.refresh_params: Dict[str, str] = effective["refresh_params"]
        self.pkce: bool = bool(config["pkce"]) if config.get("pkce") is not None else bool(effective["pkce"])
        self.token_auth: str = config.get("token_auth") or effective["token_auth"]
        if self.token_auth == PUBLIC_CLIENT and not self.pkce:
            raise ConfigurationError(f"integrations.providers.{self.name}: token_auth none is a public client with no "
                                     "secret, which needs PKCE; do not turn pkce off", config_key="pkce")
        self.token_format: str = effective["token_format"]
        self.token_path: str = effective["token_path"]
        self.token_fields: Dict[str, str] = effective["token_fields"]
        self.refresh_lifetime_days: Optional[int] = effective["refresh_lifetime_days"]
        self.refresh_rotates: bool = effective["refresh_rotates"]
        self.expiry_lookup = effective["expiry_lookup"]
        self.client_secret: Optional[str] = config.get("client_secret")
        self.private_key: Optional[str] = config.get("private_key")
        self.jwt_spec: Dict[str, Any] = effective["jwt"]
        self._jwt_secret: Optional[Tuple[str, float]] = None  # (jwt, exp) of a JWT that stands in for the secret
        self.webhook_secret: Optional[str] = config.get("webhook_secret")

    @property
    def scopes(self) -> List[str]:
        """The scopes the instance asks for, with {settings.x} filled: a scope may name the instance's own host
        (Dataverse's https://<environment>/user_impersonation)."""
        if not any(placeholders(scope) for scope in self._scopes):
            return list(self._scopes)
        values = {"settings": self.setting_values(), "connect": {}, "connection": {}, "client": {}}
        return [self.fill(scope, values) for scope in self._scopes]

    def sent_redirect_uri(self, callback: str) -> str:
        """What goes in redirect_uri on the authorize URL and the code exchange: the callback URL, or the name the
        service registered for it (eBay's RuName, whose accept URL is the callback)."""
        if not self.redirect_uri_template:
            return callback
        return self.fill(self.redirect_uri_template, {"settings": self.setting_values(), "connect": {},
                                                      "connection": {}, "client": {}})

    def build_authorize_url(self, state: str, redirect_uri: str, values: Dict[str, Dict[str, str]],
                            challenge: Optional[str] = None) -> str:
        """The provider's authorize URL for one connect. The challenge is the PKCE S256 challenge, when the
        instance uses PKCE. Scopes go in the parameter the profile names, or nowhere when it names none."""
        params: Dict[str, Any] = {
            self.client_id_param: self.client_id,
            "redirect_uri": self.sent_redirect_uri(redirect_uri),
            "response_type": "code",
            "state": state,
        }
        for field in self.authorize_omit:
            params.pop(field, None)
        if self.scope_param and self.scopes:
            params[self.scope_param] = self.scope_separator.join(self.scopes)
        if self.pkce and challenge:
            params["code_challenge"] = challenge
            params["code_challenge_method"] = "S256"
        params.update({key: self.fill(str(value), values) for key, value in self.authorize_params.items()})
        return f"{self.endpoint(self.authorize_url, values, 'authorize_url')}?{urlencode(params)}"

    async def exchange_code(self, code: str, redirect_uri: str, verifier: Optional[str],
                            values: Dict[str, Dict[str, str]]) -> Any:
        """The token response for an authorization code (RFC 6749 section 4.1.3)."""
        # The grant's own fields come last: a profile's extra fields cannot replace them.
        form: Dict[str, Any] = {**self.filled_params(self.token_params, values), "grant_type": "authorization_code",
                                "code": code, "redirect_uri": self.sent_redirect_uri(redirect_uri)}
        if self.pkce and verifier:
            form["code_verifier"] = verifier
        return await self.token_json(self.token_url, form, values)

    def filled_params(self, params: Dict[str, str], values: Dict[str, Dict[str, str]]) -> Dict[str, str]:
        """A token request's fixed fields with their placeholders filled, as URLs are: Auth0's audience holds the
        tenant domain, which only the instance's settings know."""
        return {key: self.fill(value, values) for key, value in params.items()}

    @property
    def app_grant(self) -> bool:
        """An app-level instance: one token from the client credentials, no user connects."""
        return self.grant == GRANT_CLIENT_CREDENTIALS

    async def app_token_request(self, values: Dict[str, Dict[str, str]]) -> httpx.Response:
        """The raw answer to a client credentials grant (RFC 6749 section 4.4): the app's own token."""
        form: Dict[str, Any] = {**self.filled_params(self.client_credentials_params, values),
                                "grant_type": GRANT_CLIENT_CREDENTIALS}
        if self.scope_param and self.scopes:
            form[self.scope_param] = self.scope_separator.join(self.scopes)
        return await self.token_post(self.token_url, form, values, timeout=min(REFRESH_TIMEOUT_SECONDS, self.timeout))

    async def refresh_request(self, refresh_token: str, values: Dict[str, Dict[str, str]]) -> httpx.Response:
        """The raw answer to a refresh (RFC 6749 section 6); for an app-level instance, a new client credentials
        grant. The caller reads it: a refusal means the grant is gone, a 5xx means try again later, so it is not
        classified here."""
        if self.app_grant:
            return await self.app_token_request(values)
        form: Dict[str, Any] = {**self.filled_params(self.refresh_params, values), "grant_type": "refresh_token",
                                "refresh_token": refresh_token}
        return await self.token_post(self.refresh_url, form, values,
                                     timeout=min(REFRESH_TIMEOUT_SECONDS, self.timeout))

    async def revoke(self, token: str, hint: str, values: Dict[str, Dict[str, str]]) -> None:
        """Ask the provider to revoke a token. Only called when the profile has a revoke_url: RFC 7009, or the
        request the profile's auth.revoke describes (GitHub's DELETE with Basic auth and a JSON body, Dropbox's
        bearer call with no body). A refusal raises a gateway error; the caller logs it."""
        spec = self.revoke_spec
        if not spec:
            await self.token_json(self.revoke_url, {"token": token, "token_type_hint": hint}, values)
            return
        url = self.endpoint(self.revoke_url, values, "revoke_url")
        headers = {"Accept": "application/json"}
        body: Dict[str, Any] = {}
        if spec.get("credential") == "bearer":
            headers["Authorization"] = f"Bearer {token}"
        else:
            body[spec.get("token_param") or "token"] = token
        auth = self.authenticate(body, spec.get("client_auth") or self.token_auth, url)
        if spec.get("client_auth") == SECRET_HEADER:
            headers["Authorization"] = f"{spec.get('secret_prefix') or ''}{self.client_secret or ''}"
            body[self.client_id_param] = self.client_id
        fmt = spec.get("format") or "form"
        send_kw: Dict[str, Any] = {}
        if body and fmt == "json":
            send_kw["json"] = body
        elif body and fmt == "form":
            send_kw["data"] = body
        started = time.monotonic()
        async with http.client(timeout=self.timeout, allowed_hosts=[urlsplit(url).hostname or ""]) as client:
            response = await http.send(client, spec.get("method") or "POST", url, error_code=ERROR_CODE,
                                       headers=headers, auth=auth, **send_kw)
        self.log_request(response, started)
        http.classify(response, ERROR_CODE)

    async def token_json(self, url_template: Optional[str], form: Dict[str, Any],
                         values: Dict[str, Dict[str, str]]) -> Any:
        """The JSON body of a token-type answer, or None for an empty 2xx. A refusal raises a gateway error."""
        response = http.classify(await self.token_post(url_template, form, values), ERROR_CODE)
        if response.status_code == 204 or not response.content.strip():
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise http.GatewayUnavailable(ERROR_CODE, f"{ERROR_CODE} returned a body that is not JSON") from exc

    async def token_post(self, url_template: Optional[str], form: Dict[str, Any],
                         values: Dict[str, Dict[str, str]], timeout: Optional[float] = None) -> httpx.Response:
        """POST to a token-type endpoint with the client credentials, the way the profile says to send them.
        The request goes only to the URL's own host; the placeholder rules keep that host what the profile
        declared. Not retried: a token request may already have been spent."""
        url = self.endpoint(url_template, values, "token_url")
        headers = {"Accept": "application/json"}
        body = dict(form)
        auth = self.client_proof(body, url)
        send_kw = {"json": body} if self.token_format == "json" else {"data": body}
        started = time.monotonic()
        async with http.client(timeout=timeout or self.timeout, allowed_hosts=[urlsplit(url).hostname or ""]) as client:
            response = await http.send(client, "POST", url, error_code=ERROR_CODE, headers=headers, auth=auth,
                                       **send_kw)
        self.log_request(response, started)
        return response

    def client_proof(self, body: Dict[str, Any], url: str) -> Optional[Tuple[str, str]]:
        """The client's proof on a token request, as token_auth says. A public client (none) sends its id in the
        body (RFC 6749 section 4.1.3) and no secret."""
        if self.token_auth == PUBLIC_CLIENT:
            body[self.client_id_param] = self.client_id
            return None
        return self.authenticate(body, self.token_auth, url)

    def authenticate(self, body: Dict[str, Any], how: str, url: str) -> Optional[Tuple[str, str]]:
        """Put the client's proof on a token-type request: HTTP Basic (returned as the auth pair), the id and secret
        in the body, or a signed JWT in the body (private_key_jwt). "none" sends nothing."""
        if how == "basic":
            return (self.client_id or "", self.client_secret or "")
        if how == "body":
            body.update({self.client_id_param: self.client_id, "client_secret": self.client_secret})
        elif how == PRIVATE_KEY_JWT:
            body.update(self._jwt_fields(url))
        return None

    def _jwt_fields(self, url: str) -> Dict[str, Any]:
        token = self.signed_jwt(url)
        if self.jwt_spec.get("as") == "client_secret":
            return {"client_id": self.client_id, "client_secret": token}
        return {"client_id": self.client_id, "client_assertion_type": JWT_BEARER, "client_assertion": token}

    def _jwt_text(self, template: str, url: str) -> str:
        return self.fill(template.replace(TOKEN_URL, url), self.value_sets())

    def _signing_key(self) -> str:
        if not self.private_key:
            raise ConfigurationError(f"KIRAK_INTEGRATION_{self.name.upper()}_PRIVATE_KEY is not set; it signs the "
                                     "client's JWT (token_auth private_key_jwt)", config_key="private_key")
        # An environment variable often holds the PEM on one line with \n for the line breaks.
        return self.private_key.replace("\\n", "\n")

    def signed_jwt(self, url: str) -> str:
        """The client's JWT for a request to url. A JWT that stands in for the secret is reused until shortly
        before it expires; a client assertion is signed for each request, with its own jti."""
        as_secret = self.jwt_spec.get("as") == "client_secret"
        now = time.time()
        if as_secret and self._jwt_secret and self._jwt_secret[1] - JWT_REUSE_MARGIN > now:
            return self._jwt_secret[0]
        lifetime = int(self.jwt_spec.get("lifetime") or DEFAULT_JWT_LIFETIME)
        templates = self.jwt_spec.get("claims") or {"iss": CLIENT_ID, "sub": CLIENT_ID, "aud": TOKEN_URL}
        claims: Dict[str, Any] = {key: self._jwt_text(value, url) for key, value in templates.items()}
        claims.update(iat=int(now), exp=int(now) + lifetime)
        if not as_secret:
            claims["jti"] = secrets.token_urlsafe(16)
        header = {key: self._jwt_text(value, url) for key, value in (self.jwt_spec.get("header") or {}).items()}
        token = jwt.encode(claims, self._signing_key(), algorithm=self.jwt_spec["algorithm"], headers=header or None)
        if as_secret:
            self._jwt_secret = (token, now + lifetime)
        return token

    def _check_offline(self) -> Optional[CheckResult]:
        """For private_key_jwt: the private key is set, is a PEM private key, and fits the algorithm."""
        if self.token_auth != PRIVATE_KEY_JWT:
            return None
        if not self.private_key:
            return CheckResult.failed(CREDENTIALS_MISSING, "The private key is not set", layer=OFFLINE)
        try:
            key = load_pem_private_key(self._signing_key().encode(), password=None)
        except (ValueError, TypeError):
            return CheckResult.failed(CREDENTIALS_MALFORMED, "The private key is not a PEM private key without a "
                                      "password", layer=OFFLINE)
        algorithm = str(self.jwt_spec.get("algorithm") or "")
        if not isinstance(key, JWT_KEY_TYPES.get(algorithm[:2], ())):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"The private key does not fit {algorithm}", layer=OFFLINE)
        return None

    def endpoint(self, template: Optional[str], values: Dict[str, Dict[str, str]], setting: str) -> str:
        """An endpoint URL with its placeholders filled. A missing URL is the app's configuration to fix."""
        if not template:
            raise ConfigurationError(f"integrations.providers.{self.name}.{setting} is not set: set it in "
                                     "kirak.json or choose a profile that has it", config_key=setting)
        return self.fill(template, values)

    async def _check_live(self, *, write: bool, timeout: float) -> CheckResult:
        """Client credentials against the token endpoint, with a code that cannot be valid. A provider that
        accepts the client but refuses the code proves the credentials (RFC 6749 section 5.2)."""
        try:
            url = self.fill(self.token_url, self.value_sets())
        except ConfigurationError:
            return CheckResult.unverified(PENDING, "The token endpoint needs a value that is not in kirak.json yet",
                                          layer=LIVE)
        if not url:
            return CheckResult.unverified(PENDING, "The live check runs once the instance's endpoints are known "
                                          "(a profile, or token_url for oauth2)", layer=LIVE)
        probe = CHECK_CLIENT_CREDENTIALS if self.app_grant else self.effective["check"]
        if probe == CHECK_NONE:
            return CheckResult.unverified(CHECK_NOT_SUPPORTED, "This provider checks a code before the client, so no "
                                          "request can prove the client credentials; connect an account to test them",
                                          layer=LIVE)
        if probe == CHECK_CLIENT_CREDENTIALS:
            form: Dict[str, Any] = {"grant_type": "client_credentials"}
        else:
            from ..instances import redirect_uri  # instances imports this module
            try:
                callback = self.sent_redirect_uri("") if self.redirect_uri_template else redirect_uri(
                    self.module, self.name)
            except ConfigurationError:
                needed = "the setting auth.redirect_uri names" if self.redirect_uri_template else "base_url"
                return CheckResult.unverified(PENDING, f"{needed} in kirak.json is needed: the check sends the "
                                              "redirect_uri registered with the provider", layer=LIVE)
            form = {"grant_type": "authorization_code", "code": CHECK_CODE, "redirect_uri": callback}
        body = dict(form)
        auth = self.client_proof(body, url)
        kwargs = {"json": body} if self.token_format == "json" else {"data": body}
        response = await http_request("POST", url, timeout=timeout, headers={"Accept": "application/json"},
                                      auth=auth, **kwargs)
        error = provider_error_code(response)
        if error in CLIENT_REJECTED or response.status_code == 401:
            return CheckResult.failed(CREDENTIALS_INVALID, "The provider refused the client id or secret",
                                      layer=LIVE)
        if probe == CHECK_CLIENT_CREDENTIALS:
            # The grant authenticates the client first: any other answer (a token, a refused scope or
            # policy) comes after the credentials were accepted.
            return CheckResult.ok("The provider accepted the client credentials", layer=LIVE)
        if error in CODE_REJECTED:
            return CheckResult.ok("The provider accepted the client credentials", layer=LIVE)
        if error in REDIRECT_REJECTED:
            return CheckResult.warning(REDIRECT_URI_MISMATCH, f"The provider accepted the client but not the "
                                       f"callback URL {form['redirect_uri']}: register it with the provider", layer=LIVE)
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"The token endpoint answered HTTP {response.status_code}",
                                      layer=LIVE)
