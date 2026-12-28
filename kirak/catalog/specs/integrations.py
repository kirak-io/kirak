# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Integrations module: users connect their own accounts (OAuth 2) or save API keys.

Each named instance in kirak.json is one provider of type "oauth2" or "api_key". Secrets come from
KIRAK_INTEGRATION_<INSTANCE>_<FIELD>. The connect flow's operations are listed below; the client, keys and webhooks are added with their phases."""
from kirak.catalog.types import (
    ARRAY,
    BOOLEAN,
    DESTRUCTIVE,
    KEYRING,
    NUMBER,
    OBJECT,
    READ,
    STRING,
    WRITE,
    EnvVarSpec,
    ErrorCodeSpec,
    HookEventSpec,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
    ProviderKindSpec,
    ProviderSpec,
    SecretSpec,
    SettingSpec,
)

_INTEGRATION = ParamSpec("integration", STRING, "The instance name from kirak.json, for example github.", required=True,
                         instances="integrations")

_CALL_PARAMS = (
    _INTEGRATION,
    ParamSpec("path", STRING, "The path on the provider's API, starting with /, for example /user/repos.",
              required=True),
    ParamSpec("query", OBJECT, "Query parameters for the call."),
    ParamSpec("body", OBJECT, "The JSON body, for post, put and patch."),
)

# What each operation answers with: the JSON Schema of the success envelope's `data` (OperationSpec.result).
# openapi.json publishes it as the route's 200 answer and MCP checks a tool's result against it. The connect
# steps the browser takes (open_connect, finish_connect) and the webhook answer the browser or the service,
# so they have none. `examples` give API docs and Studio their sample values.
_NULLABLE_STRING = ["string", "null"]
_TIME = {"type": _NULLABLE_STRING, "format": "date-time", "examples": ["2026-08-27T10:11:12+00:00"]}
_CONNECTION_ID = {"type": "string", "format": "uuid", "description": "The connection's id, for the other operations.",
                  "examples": ["0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f8a9b"]}
_NAME = {"type": "string", "description": "The instance name from kirak.json.", "examples": ["github"]}


def _result(properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


# A connection as list_connections and set_site describe it; never a token
_CONNECTION = _result({
    "id": _CONNECTION_ID,
    "integration": _NAME,
    "account_label": {"type": _NULLABLE_STRING, "description": "The account, as the user knows it.",
                      "examples": ["octocat"]},
    "status": {"type": _NULLABLE_STRING, "description": "active, or needs_reauth when its tokens have expired.",
               "examples": ["active"]},
    "scopes": {"type": "array", "items": {"type": "string"}, "examples": [["repo", "read:user"]]},
    "expires_at": {**_TIME, "description": "When the access token expires; null when it does not."},
    "refresh_expires_at": {**_TIME, "description": "When the refresh token expires; null when it does not."},
    "site": {"type": _NULLABLE_STRING, "description": "The active site's id, for an instance with sites."},
    "sites": {"type": "array", "items": _result({"id": {"type": _NULLABLE_STRING},
                                                 "label": {"type": _NULLABLE_STRING}})},
    "created_at": _TIME,
}, required=("id", "integration", "status"))
# A call to the provider's API: get, post, put, patch, delete
_CALL_RESULT = _result({
    "status": {"type": "integer", "description": "The provider's HTTP status.", "examples": [200]},
    "body": {"description": "The provider's answer: its JSON, its text, or null when empty.",
             "examples": [{"id": 1296269, "full_name": "octocat/Hello-World"}]},
    "provider_error": {"type": _NULLABLE_STRING, "description": "The profile's name for the provider's error "
                       "(token_invalid, scope_missing, rate_limited, ...); null on success."},
    "elapsed_ms": {"type": "integer", "examples": [182]},
}, required=("status", "body", "provider_error"))

OPERATIONS = (
    OperationSpec("list_integrations", "The configured integrations, and whether the signed-in user has a "
                  "connection to each. Signed-in callers.", effect=READ,
                  result=_result({"integrations": {"type": "array", "items": _result({
                      "name": _NAME,
                      "type": {"type": "string", "description": "oauth2 or api_key.", "examples": ["oauth2"]},
                      "profile": {"type": _NULLABLE_STRING, "description": "The integration profile it uses.",
                                  "examples": ["github"]},
                      "connected": {"type": "boolean"},
                      "max_connections": {"type": "integer", "description": "With auth.max_connections: how many "
                                          "connections a user may have."},
                      "limit_reached": {"type": "boolean", "description": "With max_connections: whether this "
                                        "user's next connection would be refused."},
                  }, required=("name", "type", "connected"))}}, required=("integrations",))),
    OperationSpec("list_connections", "The signed-in user's connections: integration, account label, status, "
                  "scopes and expiry. Never a token.", effect=READ,
                  result=_result({"connections": {"type": "array", "items": _CONNECTION}}, required=("connections",))),
    OperationSpec("start_connect", "Start a connection for the signed-in user. Returns connect_url, a link the "
                  "browser opens once, within 60 seconds. return_to must be one of auth.redirect_urls.",
                  effect=WRITE, tool_safe=False,
                  params=(
                      _INTEGRATION,
                      ParamSpec("return_to", STRING, "Where the browser goes after the connect. One of "
                                "auth.redirect_urls.", required=True),
                      ParamSpec("connect", OBJECT, "The profile's connect values, such as a shop name; each declared "
                                "value is required and must match its pattern."),
                  ),
                  result=_result({
                      "connect_url": {"type": "string", "description": "Open it in the user's browser, once.",
                                      "examples": ["https://api.example.com/integrations/github/connect?ticket=..."]},
                      "expires_in": {"type": "integer", "description": "Seconds the link works for.", "examples": [60]},
                  }, required=("connect_url", "expires_in"))),
    OperationSpec("open_connect", "The browser's step after start_connect: spends the ticket and answers the "
                  "provider's authorize URL and the state cookie. Called by the GET connect route.",
                  effect=WRITE, tool_safe=False,
                  params=(
                      _INTEGRATION,
                      ParamSpec("ticket", STRING, "The one-time ticket from connect_url.", required=True),
                  )),
    OperationSpec("finish_connect", "The provider's redirect back to Kirak: checks the state and the browser "
                  "cookie, exchanges the code, and saves the connection. Called by the callback route.",
                  effect=WRITE, tool_safe=False,
                  params=(
                      _INTEGRATION,
                      ParamSpec("state", STRING, "The state the provider returned.", required=True),
                      ParamSpec("code", STRING, "The authorization code, when the provider sent one."),
                      ParamSpec("error", STRING, "The provider's error, when the user refused."),
                      ParamSpec("cookie", STRING, "The state cookie the browser sent."),
                      ParamSpec("callback", OBJECT, "The callback's query parameters, for connection values."),
                  )),
    OperationSpec("disconnect", "Revoke the connection at the provider when it can, then delete it. Only the "
                  "owner can disconnect.", effect=DESTRUCTIVE,
                  params=(
                      _INTEGRATION,
                      ParamSpec("connection_id", STRING, "The connection's id from list_connections.",
                                format="uuid", required=True),
                  ),
                  result=_result({"integration": _NAME, "connection_id": _CONNECTION_ID,
                                  "deleted": {"type": "boolean", "examples": [True]}},
                                 required=("integration", "connection_id", "deleted"))),
    OperationSpec("save_key", "Save the signed-in user's own API key for an api_key instance with key_owner user. The "
                  "key is checked with the profile's verify request first, then sealed; no response carries it. "
                  "Replaces the user's key of that instance.", effect=WRITE, tool_safe=False,
                  params=(
                      _INTEGRATION,
                      ParamSpec("api_key", STRING, "The provider's API key.", required=True),
                      ParamSpec("label", STRING, "A label to show in the UI. Default: the key's last four characters."),
                  ),
                  result=_result({
                      "integration": _NAME, "connection_id": _CONNECTION_ID,
                      "account_label": {"type": _NULLABLE_STRING, "examples": ["...a1b2"]},
                      "status": {"type": "string", "description": "saved, or replaced for the user's earlier key.",
                                 "examples": ["saved"]},
                  }, required=("integration", "connection_id", "status"))),
    OperationSpec("handle_webhook", "A provider's signed webhook delivery. Checked with the profile's signature scheme, "
                  "recorded once per delivery id; the registered handlers run before the answer, up to a time budget, and "
                  "one still running then finishes in the background. The "
                  "route takes no user token: the signature is the authentication.", effect=WRITE, tool_safe=False,
                  params=(
                      _INTEGRATION,
                      ParamSpec("body", STRING, "The raw body, as text.", required=True),
                      ParamSpec("headers", OBJECT, "The request headers.", required=True),
                      ParamSpec("method", STRING, "The HTTP method the provider used.", required=True),
                      ParamSpec("url", STRING, "The full URL the provider posted to, as the signature covers it.",
                                required=True),
                  )),
    OperationSpec("set_site", "Make another of a connection's sites the active one (Atlassian sites, Xero "
                  "organisations): the calls then go to it. The connection lists its sites and the active one. Only "
                  "the owner can change it.", effect=WRITE,
                  params=(
                      _INTEGRATION,
                      ParamSpec("connection_id", STRING, "The connection's id from list_connections.",
                                format="uuid", required=True),
                      ParamSpec("site", STRING, "The id of one of the connection's sites.", required=True),
                  ),
                  result=_CONNECTION),
    OperationSpec("check_connection", "Check one of the signed-in user's connections: the profile's verify request "
                  "(its status), and the scopes the provider did not grant (missing_scopes).",
                  effect=READ,
                  params=(
                      _INTEGRATION,
                      ParamSpec("connection_id", STRING, "The connection's id from list_connections.",
                                format="uuid", required=True),
                  ),
                  result=_result({
                      "integration": _NAME, "connection_id": _CONNECTION_ID,
                      "status": {"type": _NULLABLE_STRING, "description": "The connection's status.",
                                 "examples": ["active"]},
                      "missing_scopes": {"type": "array", "items": {"type": "string"}, "examples": [[]]},
                      "code": {"type": _NULLABLE_STRING, "description": "INTEGRATION_SCOPE_MISSING when a scope is "
                               "missing; else null."},
                      "verified": {"type": ["boolean", "null"], "description": "Whether the profile's verify request "
                                   "succeeded; null when the profile has none.", "examples": [True]},
                      "provider_error": {"type": _NULLABLE_STRING},
                      "http_status": {"type": "integer", "description": "The verify request's HTTP status.",
                                      "examples": [200]},
                      "elapsed_ms": {"type": "integer", "examples": [182]},
                  }, required=("integration", "connection_id", "missing_scopes", "verified"))),
    *(OperationSpec(name, description, effect=effect, params=_CALL_PARAMS, result=_CALL_RESULT)
      for name, description, effect in (
          ("get", "GET the provider's API as the signed-in user. path is relative to the instance's base_url.", READ),
          ("post", "POST to the provider's API as the signed-in user; body is sent as JSON.", WRITE),
          ("put", "PUT to the provider's API as the signed-in user; body is sent as JSON.", WRITE),
          ("patch", "PATCH the provider's API as the signed-in user; body is sent as JSON.", WRITE),
          ("delete", "DELETE at the provider's API as the signed-in user.", DESTRUCTIVE),
      )),
)

ERROR_CODES = (
    ErrorCodeSpec("INTEGRATION_UNKNOWN", 404, "No integration with this name is configured in kirak.json."),
    ErrorCodeSpec("INTEGRATION_NOT_OAUTH", 400, "The integration is an api_key one, which has no connect flow."),
    ErrorCodeSpec("INTEGRATION_STATE_INVALID", 400, "The connect link or the provider's state is invalid, expired, "
                  "already used, or does not belong to this browser. Start the connection again."),
    ErrorCodeSpec("INTEGRATION_CANCELLED", 400, "The user refused at the provider, or the provider sent no code. "
                  "Sent as the error parameter of the return_to redirect."),
    ErrorCodeSpec("INTEGRATION_CONNECT_INVALID", 400, "A connect value is missing, not declared by the profile, or "
                  "does not match its pattern."),
    ErrorCodeSpec("INTEGRATION_CONNECTION_LIMIT", 409, "The app's limit on connections to this service is reached."),
    ErrorCodeSpec("INTEGRATION_CONNECTION_NOT_FOUND", 404, "No connection with this id belongs to the user."),
    ErrorCodeSpec("INTEGRATION_PROVIDER_ERROR", 400, "The provider refused the request, or its answer lacked a value "
                  "Kirak needs."),
    ErrorCodeSpec("INTEGRATION_PROVIDER_UNAVAILABLE", 502, "The provider did not answer in time, answered with an error, "
                  "or its answer cannot be read. The outcome is unknown; try again."),
    ErrorCodeSpec("INTEGRATION_RATE_LIMITED", 429, "Too many requests for this operation. Wait a minute."),
    ErrorCodeSpec("INTEGRATION_NOT_CONNECTED", 409, "The user has no connection to this integration. Start a connect."),
    ErrorCodeSpec("INTEGRATION_NEEDS_REAUTH", 409, "The connection must be made again: the provider no longer accepts "
                  "its grant. Start a new connect."),
    ErrorCodeSpec("INTEGRATION_CONNECTION_REQUIRED", 400, "The user has several connections to this integration; pass "
                  "the connection_id."),
    ErrorCodeSpec("INTEGRATION_USER_REQUIRED", 400, "The call needs a user: pass user_id, or call as a signed-in user."),
    ErrorCodeSpec("INTEGRATION_PATH_INVALID", 400, "The path is not a path on the integration's API (it must start with "
                  "/ and must not hold a scheme, a host or '..')."),
    ErrorCodeSpec("INTEGRATION_RESPONSE_TOO_LARGE", 413, "The provider's response is larger than 64 KB."),
    ErrorCodeSpec("INTEGRATION_WEBHOOKS_NOT_SUPPORTED", 404, "The integration's profile declares no webhooks."),
    ErrorCodeSpec("INTEGRATION_WEBHOOK_BODY_INVALID", 400, "The webhook body is not JSON."),
    ErrorCodeSpec("INTEGRATION_WEBHOOK_HANDLER_FAILED", 500, "A webhook handler raised; the provider may send the "
                  "event again."),
    ErrorCodeSpec("INTEGRATION_SITE_NOT_FOUND", 404, "The site is not one of the connection's sites."),
    ErrorCodeSpec("INTEGRATION_CONNECTION_BUSY", 409, "The connection changed while it was being updated (a refresh). "
                  "Try again."),
    ErrorCodeSpec("INTEGRATION_APP_GRANT", 400, "The integration uses the client_credentials grant: users do not "
                  "connect to it."),
    ErrorCodeSpec("INTEGRATION_APP_TOKEN_REFUSED", 502, "The provider refused the app's client credentials grant."),
    ErrorCodeSpec("INTEGRATION_KEY_INVALID", 422, "The provider does not accept the key, or the key or its label is "
                  "not in the form Kirak takes."),
    ErrorCodeSpec("INTEGRATION_NOT_USER_KEY", 400, "Users do not save a key for this instance: it is an oauth2 integration (connect it instead), or an api_key one whose key belongs to the app."),
    ErrorCodeSpec("INTEGRATION_PROXY_NOT_ALLOWED", 403, "The instance uses the app's own key (key_owner app), which "
                  "the proxy routes do not expose. Call it with client() in a route of the app's own."),
    ErrorCodeSpec("INTEGRATION_HOST_NOT_ALLOWED", 500, "A call would go to a host that is not the instance's base_url or "
                  "allowed_hosts. Refused before anything is sent."),
)

CLIENT_SECRET = SecretSpec("client_secret", "The OAuth client secret.", required=True)
PRIVATE_KEY = SecretSpec("private_key", "The PEM private key that signs the client's JWT, for a profile with token_auth "
                         "private_key_jwt.", required=False)
PRIVATE_KEY_REQUIRED = SecretSpec("private_key", PRIVATE_KEY.description, required=True)
WEBHOOK_SECRET = SecretSpec("webhook_secret", "Checks webhook signatures, when the profile signs them with it.",
                            required=False)
ANY_OWNER_KEY = SecretSpec("api_key", "The app's key, when key_owner is app. Users save their own keys in the app.",
                           required=False)
APP_KEY = SecretSpec("api_key", "The app's key; every call sends it.", required=True)

OAUTH2 = ProviderSpec(
    type="oauth2",
    summary="An OAuth 2 provider. Each user connects their own account.",
    class_path="kirak.integrations.providers.oauth2:OAuth2Integration",
    verifies="the token endpoint with the client credentials, once a profile or token_url is known",
    settings=(
        SettingSpec("base_url", STRING, "API base URL, https. Required unless the profile gives one. Relative "
                    "paths in client() resolve against it."),
        SettingSpec("settings", OBJECT, "Values the profile asks for, such as a tenant (Microsoft) or a shop (Shopify)."),
        SettingSpec("client_id", STRING, "The app's OAuth client id.", required=True),
        SettingSpec("profile", STRING, "A profile name (bundled or in integrations/) that fills the URLs, "
                    "default scopes, PKCE and the account lookup."),
        SettingSpec("authorize_url", STRING, "Authorize endpoint, https. Needed without a profile."),
        SettingSpec("token_url", STRING, "Token endpoint, https. Needed without a profile."),
        SettingSpec("refresh_url", STRING, "Refresh endpoint, https. Defaults to token_url."),
        SettingSpec("revoke_url", STRING, "Revoke endpoint, https. Used on disconnect when it is set."),
        SettingSpec("scope", ARRAY, "Scopes to ask for. Replaces the profile's default scopes; its offline scope "
                    "is still added. A list, or a space or comma separated string."),
        SettingSpec("authorize_params", OBJECT, "Extra query parameters on the authorize URL."),
        SettingSpec("pkce", BOOLEAN, "S256 PKCE. Default from the profile, else true."),
        SettingSpec("grant", STRING, "authorization_code (default): each user connects their account. "
                    "client_credentials: one app-level token for the instance, no user; the profile must list it in "
                    "auth.grants."),
        SettingSpec("token_auth", STRING, "How the client proves itself at the token endpoint: basic (default) or "
                    "body send the id and secret; private_key_jwt sends a signed JWT; none is a public client that "
                    "sends only its id, with PKCE, and has no secret. Default from the profile."),
        SettingSpec("allowed_hosts", ARRAY, "Extra hosts the client may call. The base_url host is always allowed."),
        SettingSpec("multiple_accounts", BOOLEAN, "Allow more than one connection per user. Default false."),
        SettingSpec("timeout", NUMBER, "Request timeout in seconds. Default 30."),
        SettingSpec("audit_requests", BOOLEAN, "Record each outgoing call (method, host, path, status, duration, "
                    "size) in integration_calls, when monitoring is on. Default false."),
        SettingSpec("audit_sample_rate", NUMBER, "The share of calls recorded when audit_requests is on, from 0 to 1. "
                    "Default 1."),
    ),
    secrets=(CLIENT_SECRET, WEBHOOK_SECRET, PRIVATE_KEY),
    instance_secrets="kirak.integrations.profile_files:oauth2_secrets",
)

API_KEY = ProviderSpec(
    type="api_key",
    summary="An API key. The app's own key from the environment, or one key each user saves.",
    class_path="kirak.integrations.providers.api_key:ApiKeyIntegration",
    verifies="the profile's verify request with the key, once a profile or verify is set",
    settings=(
        SettingSpec("base_url", STRING, "API base URL, https. Required unless the profile gives one. Relative "
                    "paths in client() resolve against it."),
        SettingSpec("settings", OBJECT, "Values the profile asks for, such as a tenant or a shop."),
        SettingSpec("key_owner", STRING, "app: one key from the environment. user: each user saves their own. "
                    "Required.", required=True),
        SettingSpec("auth", OBJECT, "Where the key goes: in (header, query or basic), name (header or query), an "
                    "optional prefix (header), and a fixed password (basic: the key is the user name)."),
        SettingSpec("profile", STRING, "A profile name (bundled or in integrations/) that fills the verify request "
                    "and the auth placement."),
        SettingSpec("verify", OBJECT, "One request that proves the key works: method and path."),
        SettingSpec("allowed_hosts", ARRAY, "Extra hosts the client may call. The base_url host is always allowed."),
        SettingSpec("multiple_accounts", BOOLEAN, "Allow more than one saved key per user (key_owner user). "
                    "Default false."),
        SettingSpec("timeout", NUMBER, "Request timeout in seconds. Default 30."),
        SettingSpec("audit_requests", BOOLEAN, "Record each outgoing call (method, host, path, status, duration, "
                    "size) in integration_calls, when monitoring is on. Default false."),
        SettingSpec("audit_sample_rate", NUMBER, "The share of calls recorded when audit_requests is on, from 0 to 1. "
                    "Default 1."),
    ),
    secrets=(ANY_OWNER_KEY, WEBHOOK_SECRET),
    instance_secrets="kirak.integrations.profile_files:api_key_secrets",
)

PROVIDERS = (OAUTH2, API_KEY)

MODULE = ModuleSpec(
    name="integrations",
    summary="Users connect their own accounts (OAuth 2) or save API keys. App code calls the provider's API "
            "with an authenticated httpx client; Kirak holds and refreshes the tokens.",
    pip_extra="integrations",
    manifest_section="integrations",
    models_file="integrations/integrations_models.json",
    hook_model="integration_connections",
    operations=OPERATIONS,
    error_codes=ERROR_CODES,
    # Declared by auth as optional (auth falls back to a key derived from the JWT secret); this module has no
    # fallback, so with it enabled the variable is required.
    env_vars=(
        EnvVarSpec("KIRAK_AUTH_ENCRYPTION_KEYS",
                   "Comma-separated base64 keys (32 bytes each) encrypting the integrations' stored tokens and "
                   "keys. The integrations module refuses to start without it.",
                   required=True, format=KEYRING),
    ),
    extra_hook_events=(
        HookEventSpec("after_reauth_needed", "when a refresh is refused for good, or a 401 leaves no refresh token",
                      "the connection's integration, id, user id and reason, never a token"),
    ),
    provider_kinds=(
        ProviderKindSpec(
            name="",
            registry_kind="integrations",
            manifest_path="integrations",
            env_prefix="KIRAK_INTEGRATION",
            providers=PROVIDERS,
            has_default=False,   # every call names its integration
        ),
    ),
    api_notes=(
        "Each instance in kirak.json is one provider: `oauth2` (a user connects an account) or `api_key` "
        "(the app's key, or each user's own key).",
        "Tokens and keys are encrypted with the keyring in KIRAK_AUTH_ENCRYPTION_KEYS. The module refuses to "
        "start without it; there is no fallback to the JWT secret.",
        "A connection belongs to one user. Tokens are never returned by any route, logged, or put in a hook payload.",
    ),
)
