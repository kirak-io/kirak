# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Auth module (always enabled) and the settings of its social login providers."""
from kirak.catalog.types import (
    ARRAY,
    DESTRUCTIVE,
    INTEGER,
    OBJECT,
    STRING,
    FERNET,
    KEYRING,
    WRITE,
    EnvVarSpec,
    ErrorCodeSpec,
    HookEventSpec,
    ModuleSpec,
    OperationSpec,
    ParamSpec,
)

# Social login settings that are not secrets, per provider (kirak.json auth.social.<provider>).
# The client secret (and Apple's private key) stay in the environment:
# SOCIAL_AUTH_<BACKEND>_SECRET. Any other social-core provider (discord,
# linkedin-oauth2, ...) may set GENERIC_SOCIAL_FIELDS.
GENERIC_SOCIAL_FIELDS = ("client_id", "redirect_uri", "scope", "allow_no_email", "require_verified_email")
# Only providers whose kirak.json blocks accept fields beyond GENERIC_SOCIAL_FIELDS.
# Apple is listed because its KEY/CLIENT/TEAM settings use non-standard field names
# (key_id, client_id, team_id) handled via _MANIFEST_MAP in settings.py.
# Google has Kirak-specific mobile sign-in fields (audience, nonce) not in social-core.
# GitHub is the one provider that says whether the user's email is public.
SOCIAL_PROVIDER_FIELDS = {
    "google-oauth2": GENERIC_SOCIAL_FIELDS + ("audience", "nonce"),
    "apple-id": ("client_id", "key_id", "team_id", "redirect_uri", "scope", "allow_no_email",
                 "require_verified_email", "audience", "nonce"),
    "github": GENERIC_SOCIAL_FIELDS + ("require_public_email",),
}

# OpenID Connect backends can also sign in on the mobile route with an ID token, so they take
# the same ID token settings as google (audience, nonce).
ID_TOKEN_FIELDS = ("audience", "nonce")
OPENID_CONNECT_PROTOCOL = "openid_connect"


def social_settings(block: str, protocol: str = "") -> tuple:
    """The fixed kirak.json keys of an auth.social block (besides its backend's own settings)."""
    fields = SOCIAL_PROVIDER_FIELDS.get(block, GENERIC_SOCIAL_FIELDS)
    if protocol == OPENID_CONNECT_PROTOCOL:
        fields += tuple(f for f in ID_TOKEN_FIELDS if f not in fields)
    return fields


# Besides those, auth.social.<provider> accepts every other setting its social-core backend
# reads, as a lowercase key (auth0: domain, saml: org_info, ...). These backend settings are
# secrets instead: they are read from the environment as SOCIAL_AUTH_<BACKEND>_<SETTING>
# and rejected in kirak.json.
SOCIAL_SECRET_SETTINGS = ("SECRET", "CLIENT_ASSERTION", "SP_PRIVATE_KEY", "BOT_TOKEN", "API_KEY")

_EMAIL = ParamSpec("email", STRING, "The account's email address.", required=True)
_NEW_PASSWORD = ParamSpec("new_password", STRING, "The new password; must meet the password rules.",
                          required=True)
_CONFIRM_PASSWORD = ParamSpec("confirm_password", STRING, "The new password again.", required=True)
_DEVICE_TOKEN = ParamSpec("device_token", STRING, "Push notification token of the device, stored with the user.")
_IP_ADDRESS = ParamSpec("ip_address", STRING, "Client IP recorded on the session. The HTTP routes set it from the request (honoring trusted_proxy_ips).")
_USER_AGENT = ParamSpec("user_agent", STRING, "Client user agent recorded on the session. The HTTP routes set it from the User-Agent header.")
_SOCIAL_PROVIDER = ParamSpec("provider", STRING, "Social provider name enabled in kirak.json, e.g. google.",
                             required=True)
_MFA_CODE = ParamSpec("code", STRING, "A code from the authenticator app, or a backup code.", required=True)
_PHONE_NUMBER = ParamSpec("phone_number", STRING, "Phone number in international (E.164) format, e.g. "
                          "+14155552671; spaces, dashes, dots and brackets are dropped.", required=True)
_OTP = ParamSpec("otp", STRING, "The code that was texted or emailed.", required=True)
_SIGN_IN_PHONE = ParamSpec("phone_number", STRING, "Phone number in international (E.164) format, e.g. "
                           "+14155552671, to sign in by SMS; spaces, dashes, dots and brackets are dropped. "
                           "Send this or email.")
_SIGN_IN_EMAIL = ParamSpec("email", STRING, "Email address to sign in by email, when auth.code_sign_in lists "
                           "email. Send this or phone_number.")

# What each operation answers with: the JSON Schema of the success envelope's `data` (OperationSpec.result).
# openapi.json publishes it as the route's 200 answer and MCP checks a tool's result against it, so a field is
# listed here only when the operation's code sets it. `examples` give API docs and Studio their sample values.
_NULLABLE_STRING = ["string", "null"]
_ID = {"type": ["integer", "string"], "description": "The user's id.", "examples": [42]}
_TIME = {"type": _NULLABLE_STRING, "format": "date-time", "examples": ["2026-08-27T10:11:12+00:00"]}


def _result(properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


# The account as the sign-in, sign-up and profile answers show it; each answer sets the fields its code reads
_USER_RESULT = _result({
    "user_id": _ID,
    "email": {"type": _NULLABLE_STRING, "examples": ["alice@example.com"]},
    "first_name": {"type": _NULLABLE_STRING, "examples": ["Alice"]},
    "last_name": {"type": _NULLABLE_STRING, "examples": ["Smith"]},
    "phone_number": {"type": _NULLABLE_STRING, "examples": [None]},
    "role": {"type": "string", "examples": ["user"]},
    "is_verified": {"type": ["boolean", "null"], "examples": [True]},
    "is_active": {"type": ["boolean", "null"], "examples": [True]},
    "created_at": _TIME,
    "last_login_at": _TIME,
}, required=("user_id",))
_ACCESS_TOKEN = {"type": "string", "description": "The access token (JWT): send it as the Bearer token.",
                 "examples": ["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."]}
_REFRESH_TOKEN = {"type": "string", "description": "Trade it for new tokens at refresh-token. Absent with "
                  "auth.refresh_cookie_name: it is then only in that cookie.",
                  "examples": ["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."]}
_EXPIRES_IN = {"type": "integer", "description": "Seconds until the access token expires.", "examples": [3600]}
# A started session: login, a social or phone sign-in, an MFA challenge answered, an account reopened
_SESSION_RESULT = _result({
    "user": _USER_RESULT,
    "accessToken": _ACCESS_TOKEN,
    "refreshToken": _REFRESH_TOKEN,
    "expiresIn": _EXPIRES_IN,
    "flow": {"type": "string", "description": "The social sign-in's flow (signup or login), when it had one."},
    "platform": {"type": "string", "description": "The social sign-in's platform (ios, android, web), when it had one."},
}, required=("user", "accessToken", "expiresIn"))
_EMPTY_RESULT = _result({})
_TOKENS_RESULT = _result({"accessToken": _ACCESS_TOKEN, "refreshToken": _REFRESH_TOKEN, "expiresIn": _EXPIRES_IN},
                         required=("accessToken", "expiresIn"))
_API_KEY_FIELDS = {
    "id": {"type": ["integer", "string"], "examples": [7]},
    "name": {"type": _NULLABLE_STRING, "examples": ["CI deploys"]},
    "key_prefix": {"type": _NULLABLE_STRING, "examples": ["kirak_ab12"]},
    "scopes": {"type": ["array", "null"], "items": {"type": "string"},
               "description": "The MCP servers the key is limited to; null for every route."},
    "expires_at": _TIME,
    "created_at": _TIME,
}
_MFA_ON_RESULT = _result({"enabled": {"type": "boolean"}, "method_id": {"type": ["integer", "string"]}})
_BACKUP_CODES = {"type": "array", "items": {"type": "string"}, "description": "Single-use backup codes, shown once.",
                 "examples": [["3f9k-2m7q", "8d1x-5w4z"]]}

OPERATIONS = (
    OperationSpec(
        "login", "Sign in with email and password; returns access and refresh tokens.", effect=WRITE, tool_safe=False,
        params=(
            _EMAIL,
            ParamSpec("password", STRING, "The account's password.", required=True),
            ParamSpec("mfa_code", STRING, "Authenticator or backup code; required when the account has MFA."),
            _DEVICE_TOKEN, _IP_ADDRESS, _USER_AGENT,
        ),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "register", "Create an account with email and password. The role is always user.", effect=WRITE, tool_safe=False,
        params=(
            _EMAIL,
            ParamSpec("password", STRING, "Password; must meet the password rules.", required=True),
            ParamSpec("first_name", STRING, "First name."),
            ParamSpec("last_name", STRING, "Last name."),
            ParamSpec("method", STRING, "How the account is created; always password here. Kirak sets it, so the "
                      "before_register and after_register hooks can tell a password, phone or social sign-up apart.",
                      enum=("password",)),
        ),
        result=_result({
            "user": _USER_RESULT,
            "method": {"type": "string", "description": "How the account was made: password.", "examples": ["password"]},
            "verification_email_sent": {"type": "boolean"},
        }, required=("user", "method")),
    ),
    OperationSpec(
        "logout", "Sign out: delete a session's refresh tokens. An access token already issued works until it expires.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("token", STRING, "The refresh token of the session to sign out. With auth.refresh_cookie_name the route reads it from that cookie when the body has none.", required=True),
            ParamSpec("logout_type", STRING, "single: this session; all: every session; others: every other one.",
                      enum=("single", "all", "others"), default="single"),
        ),
        result=_result({
            "deleted_tokens": {"type": "integer", "description": "Refresh tokens deleted.", "examples": [1]},
            "logout_type": {"type": "string", "examples": ["current"]},
        }),
    ),
    OperationSpec(
        "change_password", "Change the signed-in user's password; signs out every session, this one included.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("current_password", STRING, "The current password.", required=True),
            _NEW_PASSWORD, _CONFIRM_PASSWORD,
        ),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "request_reset_password", "Email a password reset link. Answers the same whether or not the "
        "address has an account.", effect=WRITE,
        params=(_EMAIL,),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "reset_password", "Set a new password with the token from a reset link.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("token", STRING, "The token from the reset link.", required=True),
            _NEW_PASSWORD, _CONFIRM_PASSWORD,
        ),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "get_current_user", "The user the request's credential belongs to.", tool_safe=False,
        result=_USER_RESULT,
    ),
    OperationSpec(
        "generate_verification_link", "Admin or system only: an email verification or password reset "
        "link for a user, returned as data.secure_link.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("user_id", STRING, "The user's id.", format="uuid", required=True),
            _EMAIL,
            ParamSpec("type", STRING, "Which link to make.", required=True,
                      enum=("email_verification", "password_reset")),
        ),
        result=_result({
            "secure_link": {"type": "string", "examples": ["https://api.example.com/auth/verify-email?token=..."]},
            "type": {"type": "string", "examples": ["email_verification"]},
        }),
    ),
    OperationSpec(
        "request_email_verification_code", "Email a code that verifies the signed-in user's address, for apps "
        "where the verification link is awkward (a mobile app).", effect=WRITE, tool_safe=False,
        params=(),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "verify_email_code", "Mark the signed-in user's address verified with the code "
        "request_email_verification_code sent.", effect=WRITE, tool_safe=False,
        params=(ParamSpec("code", STRING, "The emailed code.", required=True),),
        result=_result({
            "user_id": _ID, "email": {"type": "string", "examples": ["alice@example.com"]},
            "is_verified": {"type": "boolean", "examples": [True]},
        }),
    ),
    OperationSpec(
        "verify_email", "Mark an address verified with the token of the link in the verification email. "
        "The link opens a page (verify_email_page, or auth.verify_email_page_url) that sends it here.",
        effect=WRITE, tool_safe=False,
        params=(ParamSpec("token", STRING, "The token from the verification link.", required=True),),
        result=_result({
            "user_id": _ID, "email": {"type": "string", "examples": ["alice@example.com"]},
            "is_verified": {"type": "boolean", "examples": [True]},
        }),
    ),
    OperationSpec(
        "verify_email_page", "HTML page the verification email links to when auth.verify_email_page_url is "
        "not set: a button that sends the link's token to verify_email. Opening it changes nothing.",
        tool_safe=False,
    ),
    OperationSpec(
        "social_login", "Start a browser social sign-in: returns the provider's authorization URL.",
        tool_safe=False,
        params=(
            _SOCIAL_PROVIDER,
            ParamSpec("platform", STRING, "Client platform.", enum=("ios", "android", "web")),
            ParamSpec("flow", STRING, "Whether the user is signing up or signing in.", enum=("signup", "login")),
            _DEVICE_TOKEN,
            ParamSpec("redirect_to", STRING, "Where the callback sends the browser with a one-time code instead of "
                      "answering with JSON: one of auth.redirect_urls (an app URL scheme or a web page)."),
            ParamSpec("code_challenge", STRING, "Required with redirect_to: base64url(SHA-256(code_verifier)) without "
                      "padding (PKCE). The code_verifier is sent to social_exchange_code."),
            ParamSpec("code_challenge_method", STRING, "PKCE method.", enum=("S256",), default="S256"),
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_result({
            "authorization_url": {"type": "string", "description": "Send the browser here.",
                                  "examples": ["https://accounts.google.com/o/oauth2/auth?client_id=..."]},
            "state": {"type": "string"},
            "provider": {"type": "string", "examples": ["google"]},
        }),
    ),
    OperationSpec(
        "social_callback", "The provider's redirect back after a browser social sign-in: exchanges the "
        "code and signs the user in. A sign-in started with redirect_to answers with data.redirect_url, "
        "redirect_to with a one-time code, instead of tokens.", effect=WRITE, tool_safe=False,
        params=(
            _SOCIAL_PROVIDER,
            ParamSpec("code", STRING, "Authorization code from the provider.", required=True),
            ParamSpec("state", STRING, "The state returned by social_login; it signs in once."),
            ParamSpec("state_cookie", STRING, "Required for a sign-in started without redirect_to: the state the "
                      "browser's kirak_oauth_state cookie holds. The HTTP route sets it from the cookie /login set."),
            ParamSpec("post_data", OBJECT, "Form POST callbacks (Apple): every field the provider sent "
                      "(code, state, and user, which carries the name on the first authorization)."),
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_result({
            **_SESSION_RESULT["properties"],
            "redirect_url": {"type": "string", "description": "With redirect_to: the app's address with the "
                             "one-time code that exchange_code trades for tokens (no tokens in this answer)."},
        }, required=("user",)),
    ),
    OperationSpec(
        "social_mobile_auth", "Sign in with what a mobile social SDK returned (an ID token, an authorization "
        "code, or Facebook's access token); the account is the one the provider vouches for, created on "
        "first sign-in.", effect=WRITE, tool_safe=False,
        params=(
            _SOCIAL_PROVIDER,
            ParamSpec("id_token", STRING, "OpenID Connect providers, Apple and Google: the ID token from the SDK; its "
                      "audience must be one of the provider's client ids (auth.social.<provider>.audience, default "
                      "client_id)."),
            ParamSpec("code", STRING, "Any OAuth 2 provider: the authorization code the SDK returned; Kirak exchanges "
                      "it with the client secret."),
            ParamSpec("code_verifier", STRING, "With code: the PKCE verifier, when the SDK used PKCE."),
            ParamSpec("redirect_uri", STRING, "With code: the redirect URI the SDK used, when it used one."),
            ParamSpec("access_token", STRING, "Facebook only: the access token from the SDK (checked with "
                      "appsecret_proof). Other providers' access tokens are refused."),
            ParamSpec("nonce", STRING, "With id_token: the raw nonce whose SHA-256 (hex) the app gave the SDK; each "
                      "nonce signs in once. Required when the token has a nonce or auth.social.<provider>.nonce is "
                      "required."),
            ParamSpec("first_name", STRING, "First name; used by Apple, which sends the name only to the app."),
            ParamSpec("last_name", STRING, "Last name; used by Apple, which sends the name only to the app."),
            _DEVICE_TOKEN, _IP_ADDRESS, _USER_AGENT,
        ),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "social_exchange_code", "Trade the one-time code a social sign-in redirected to the app with for "
        "access and refresh tokens; returns the same data as social_mobile_auth.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("code", STRING, "The code from the redirect; it works once, for 60 seconds.", required=True),
            ParamSpec("code_verifier", STRING, "The PKCE verifier behind the login's code_challenge.", required=True),
            ParamSpec("redirect_to", STRING, "The redirect_to the sign-in was started with.", required=True),
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "request_otp", "Send a one-time sign-in code by SMS to a phone number, or by email to an address "
        "(auth.code_sign_in lists the channels allowed). The answer is the same whether or not an account has it.",
        effect=WRITE,
        params=(_SIGN_IN_PHONE, _SIGN_IN_EMAIL),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "verify_otp", "Sign in with the code request_otp sent; returns the same data as login. The first "
        "sign-in of a phone or address creates its account; an emailed code marks the address verified.",
        effect=WRITE, tool_safe=False,
        params=(_SIGN_IN_PHONE, _SIGN_IN_EMAIL, _OTP, _IP_ADDRESS, _USER_AGENT),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "request_phone_link", "Text a code that adds a phone number to the signed-in user's account.",
        effect=WRITE, params=(_PHONE_NUMBER,),
        result=_EMPTY_RESULT,
    ),
    OperationSpec(
        "verify_phone_link", "Store the phone number on the signed-in user's account with the code from "
        "request_phone_link; the user can then sign in with it by OTP.", effect=WRITE, tool_safe=False,
        params=(_PHONE_NUMBER, _OTP),
        result=_result({"user_id": _ID, "phone_number": {"type": "string", "examples": ["+14155552671"]}}),
    ),
    OperationSpec(
        "request_email_change", "Email a link to a new address; the signed-in user's email changes only "
        "when the link is opened (it works for one hour).", effect=WRITE, tool_safe=False,
        params=(ParamSpec("new_email", STRING, "The new email address.", required=True),),
        result=_result({"new_email": {"type": "string", "examples": ["alice@new.example.com"]}}),
    ),
    OperationSpec(
        "verify_email_change", "Store the new email from the link request_email_change sent and tell the "
        "old address; answers with an HTML page.", effect=WRITE, tool_safe=False,
        params=(ParamSpec("token", STRING, "The token from the email change link.", required=True),),
    ),
    OperationSpec(
        "refresh_token", "New access and refresh tokens for a refresh token; the old refresh token stops "
        "working.", effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("refreshToken", STRING, "The refresh token. With auth.refresh_cookie_name the route reads it from that cookie when the body has none.", required=True),
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_TOKENS_RESULT,
    ),
    OperationSpec(
        "forgot_password", "HTML page with the password reset form, opened from the reset email.",
        tool_safe=False,
    ),
    OperationSpec(
        "setup_mfa", "Add an authenticator app for the signed-in user (up to 5): returns its method_id and a "
        "provisioning URI, plus backup codes when MFA was off. It signs in once verify_mfa activates it.",
        effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("name", STRING, "A label for it, such as the phone it is on. Default: Authenticator."),
            ParamSpec("code", STRING, "Required when MFA is already on: a code from one of the user's "
                      "authenticators, or a backup code."),
        ),
        result=_result({
            "method_id": {"type": ["integer", "string"], "examples": [3]},
            "provisioning_uri": {"type": "string", "description": "Show it as a QR code to the authenticator app.",
                                 "examples": ["otpauth://totp/Example:alice%40example.com?secret=...&issuer=Example"]},
            "backup_codes": {**_BACKUP_CODES, "description": "With the account's first authenticator only."},
        }, required=("method_id", "provisioning_uri")),
    ),
    OperationSpec(
        "verify_mfa", "Confirm an MFA code: activate an authenticator after setup_mfa (only a code from that "
        "app), or step up a signed-in session (any authenticator or a backup code).", effect=WRITE, tool_safe=False,
        params=(
            _MFA_CODE,
            ParamSpec("action", STRING, "activate after setup_mfa, or login.", enum=("activate", "login"),
                      default="activate"),
            ParamSpec("method_id", STRING, "activate: the authenticator to confirm. Default: the one waiting.",
                      format="uuid"),
        ),
        result=_result({
            "enabled": {"type": "boolean", "description": "Activating an authenticator: true."},
            "method_id": {"type": ["integer", "string"], "description": "Activating an authenticator: the one activated."},
            "backup_code_used": {"type": "boolean", "description": "Checking a code: whether it was a backup code."},
            "backup_codes_remaining": {"type": ["integer", "null"], "description": "After a backup code: how many are left."},
        }),
    ),
    OperationSpec(
        "disable_mfa", "Turn MFA off for the signed-in user: removes every authenticator and the backup codes.",
        effect=DESTRUCTIVE, tool_safe=False,
        params=(_MFA_CODE,),
        result=_result({"enabled": {"type": "boolean", "examples": [False]}}),
    ),
    OperationSpec(
        "list_mfa_methods", "The signed-in user's confirmed authenticators (id, name, dates; never the secret) "
        "and how many backup codes are left.",
        result=_result({
            "enabled": {"type": "boolean"},
            "methods": {"type": "array", "items": _result({
                "id": {"type": ["integer", "string"]}, "name": {"type": _NULLABLE_STRING, "examples": ["Phone"]},
                "created_at": _TIME, "confirmed_at": _TIME, "last_used_at": _TIME,
            })},
            "backup_codes_remaining": {"type": "integer", "examples": [8]},
        }),
    ),
    OperationSpec(
        "remove_mfa_method", "Remove one of the signed-in user's authenticators. A confirmed one needs a code "
        "(from any authenticator, or a backup code); removing the last turns MFA off.",
        effect=DESTRUCTIVE, tool_safe=False,
        params=(
            ParamSpec("method_id", STRING, "The authenticator, from list_mfa_methods.", format="uuid", required=True),
            ParamSpec("code", STRING, "A code from any authenticator, or a backup code."),
        ),
        result=_MFA_ON_RESULT,
    ),
    OperationSpec(
        "mfa_challenge", "Finish a sign-in that answered MFA_REQUIRED (password, social, mobile, code exchange or "
        "phone code): its details.mfa_token and an MFA code give the session, as login does.",
        effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("mfa_token", STRING, "details.mfa_token from the MFA_REQUIRED answer; valid 5 minutes.",
                      required=True),
            _MFA_CODE,
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "regenerate_backup_codes", "Replace the signed-in user's backup codes; the new ones are returned once "
        "and the old ones stop working.", effect=WRITE, tool_safe=False,
        params=(_MFA_CODE,),
        result=_result({"backup_codes": _BACKUP_CODES}),
    ),
    OperationSpec(
        "create_api_key", "Create an API key for the signed-in user; the key is returned only once.",
        effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("name", STRING, "A label for the key."),
            ParamSpec("expires_at", STRING, "Expiry. Default: 365 days from now.", format="date-time"),
            ParamSpec("user_id", STRING, "Admin or system only: create the key for this user.", format="uuid"),
            ParamSpec("scopes", ARRAY, "Limit the key to these MCP servers, as \"mcp:<server name>\" values; "
                      "it is then refused everywhere else, REST included. Default: no limit. "
                      "\"admin:models\" scopes are refused here: only server-side code running as system "
                      "creates them.", items=STRING),
        ),
        result=_result({
            **_API_KEY_FIELDS,
            "api_key": {"type": "string", "description": "The key itself, shown this once.",
                        "examples": ["kirak_ab12cd34..."]},
        }, required=("id", "api_key")),
    ),
    OperationSpec(
        "revoke_api_key", "Revoke one of the signed-in user's API keys. Give id or key_prefix.",
        effect=DESTRUCTIVE,
        params=(
            ParamSpec("id", STRING, "The key's id, from list_api_keys.", format="uuid"),
            ParamSpec("key_prefix", STRING, "The key's visible prefix."),
        ),
        result=_result({"id": {"type": ["integer", "string"], "examples": [7]}}),
    ),
    OperationSpec(
        "list_api_keys", "The signed-in user's API keys, without the secret part.",
        params=(ParamSpec("user_id", STRING, "Admin or system only: list this user's keys.", format="uuid"),),
        result={"type": "array", "items": _result({**_API_KEY_FIELDS, "last_used_at": _TIME})},
    ),
    OperationSpec(
        "list_connected_apps", "The apps the signed-in user let connect to the app's MCP servers with OAuth "
        "(kirak.json mcp.oauth).",
        result={"type": "array", "items": _result({
            "id": _ID,
            "client_name": {"type": "string", "description": "The name the app gave itself."},
            "client_uri": {"type": ["string", "null"], "description": "The app's website, as it gave it."},
            "client_id": {"type": "string"},
            "server": {"type": "string", "description": "The MCP server it may use.", "examples": ["support"]},
            "scope": {"type": "string", "examples": ["mcp:support"]},
            "created_at": _TIME,
            "last_used_at": {**_TIME, "description": "When it last got new tokens."},
        })},
    ),
    OperationSpec(
        "revoke_connected_app", "Disconnect an app the signed-in user connected: its tokens stop working at once.",
        effect=DESTRUCTIVE,
        params=(ParamSpec("id", STRING, "The connection's id, from list_connected_apps.", required=True,
                          format="uuid"),),
        result=_result({"id": _ID}),
    ),
    OperationSpec(
        "close_account", "Close the signed-in user's account: it cannot sign in, its sessions and API keys "
        "end, its integration connections are revoked, and its data is deleted when auth.account_close_window "
        "is over. The user signs in again to close: password, or an access token under 5 minutes old when "
        "the account has none, and mfa_code when MFA is on. Refused while a subscription can still bill or "
        "the user has a merchant account.", effect=DESTRUCTIVE, tool_safe=False,
        params=(
            ParamSpec("password", STRING, "The account's password; required when the account has one."),
            ParamSpec("mfa_code", STRING, "Authenticator or backup code; required when the account has MFA."),
            ParamSpec("user_id", STRING, "Admin or system only: close this user's account.", format="uuid"),
            ParamSpec("window", STRING, "Admin or system only: overrides auth.account_close_window.",
                      enum=("immediate", "24h", "30d")),
        ),
        result=_result({
            "user_id": _ID, "closed_at": _TIME, "purge_at": {**_TIME, "description": "When the account is deleted for good."},
            "purged": {"type": "boolean", "description": "True when it was deleted at once."},
        }),
    ),
    OperationSpec(
        "restore_account", "Admin or system only: reopen an account closed less than its window ago. "
        "Sessions, API keys and integration connections ended at the close stay ended.",
        effect=WRITE, tool_safe=False,
        params=(ParamSpec("user_id", STRING, "The closed account's user id.", format="uuid", required=True),),
        result=_result({"user_id": _ID}),
    ),
    OperationSpec(
        "reopen_account", "Reopen an account its user closed, before its data is deleted, and sign in: the "
        "reopen_token a sign-in answered with (403 ACCOUNT_CLOSED, details.reopen_token, when "
        "auth.account_reopen is on). Answers like login. Sessions, API keys and integration connections ended "
        "at the close stay ended.",
        effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("reopen_token", STRING, "details.reopen_token of the ACCOUNT_CLOSED answer; valid 10 minutes, once.",
                      required=True),
            _IP_ADDRESS, _USER_AGENT,
        ),
        result=_SESSION_RESULT,
    ),
    OperationSpec(
        "rotate_keys", "Admin or system only: re-encrypt every stored secret (social sign-in data, MFA secrets, "
        "integration credentials) with the first key of KIRAK_AUTH_ENCRYPTION_KEYS, in the background, so the "
        "old keys can be removed. It stops by itself and logs which keys no row uses any more. A value that no "
        "longer decrypts with its key is cleared (the integration connection needs reauthorization); rows "
        "sealed with a key missing from the keyring are left as they are.",
        effect=WRITE, tool_safe=False,
        params=(
            ParamSpec("batch_size", INTEGER, "Rows per table per batch, 1 to 1000. Default: 100."),
            ParamSpec("pause_seconds", INTEGER, "Wait between batches, 0 to 3600. Default: 0."),
        ),
        result=_result({
            "started": {"type": "boolean", "description": "False when the keyring has one key: nothing to rotate."},
            "runs_on": {"type": "string", "description": "Where the rotation runs: scheduler or process.",
                        "examples": ["scheduler"]},
            "old_key_ids": {"type": "array", "items": {"type": "string"}},
        }),
    ),
)

MODULE = ModuleSpec(
    name="auth",
    summary="Registration, login (password, OTP, social, MFA), JWT and API keys, email verification "
            "and password reset. Always enabled.",
    always_enabled=True,
    manifest_section="auth",
    models_file="auth/auth_models.json",
    hook_model="auth",
    operations=OPERATIONS,
    extra_hook_events=(
        HookEventSpec("purge_account", fires="when a closed account's data is deleted, before the modules'",
                      receives="{\"user_id\"}; raising stops the purge, which is retried"),
    ),
    env_vars=(
        EnvVarSpec("KIRAK_AUTH_JWT_SECRET_KEY",
                   "Signs access tokens (at least 32 bytes). Also the fallback of the other auth secrets.",
                   required=True),
        EnvVarSpec("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY",
                   "Signs refresh tokens. Default: KIRAK_AUTH_JWT_SECRET_KEY; set a separate one in production."),
        EnvVarSpec("KIRAK_AUTH_JWT_OLD_SECRET_KEY",
                   "Previous access-token key, during a key rotation, so tokens it signed stay valid until they expire."),
        EnvVarSpec("KIRAK_AUTH_JWT_REFRESH_OLD_SECRET_KEY",
                   "Previous refresh-token key, during a key rotation. Default: KIRAK_AUTH_JWT_OLD_SECRET_KEY."),
        EnvVarSpec("KIRAK_AUTH_VERIFICATION_KEY",
                   "Fernet key signing email verification and password reset links, and encrypting "
                   "social sign-in and OAuth codes.",
                   required=True, format=FERNET),
        EnvVarSpec("KIRAK_AUTH_EMAIL_RELAY_TOKEN",
                   "Bearer token sent to the email relay (auth.email_relay_url), which delivers auth "
                   "emails when the app has no email provider. Set by a hosting platform."),
        EnvVarSpec("KIRAK_AUTH_ENCRYPTION_KEYS",
                   "Comma-separated base64 keys (32 bytes each; startup refuses any other entry) encrypting "
                   "social login data, MFA secrets and integration credentials. The first key encrypts; every listed key decrypts, so a new key goes first "
                   "when rotating. Default: derived from KIRAK_AUTH_JWT_SECRET_KEY, with a warning; set it "
                   "in production. Required when the integrations module is enabled: it has no default.",
                   format=KEYRING),
        EnvVarSpec("KIRAK_AUTH_API_KEY_SECRET",
                   "Keys the stored hash of API keys, so rotating KIRAK_AUTH_JWT_SECRET_KEY does not "
                   "invalidate them. Default: KIRAK_AUTH_JWT_SECRET_KEY; set it in production. Setting "
                   "or changing it invalidates every existing API key."),
    ),
    api_notes=(
        "Send the access token, or an API key (`kirak_...`, server-to-server), as "
        "`Authorization: Bearer <credential>`.",
        "No credential means the guest role. A credential that is present but invalid or "
        "expired is rejected with 401; it never falls back to guest.",
        "Access tokens expire: on 401 `TOKEN_EXPIRED`, get a new one from the refresh-token "
        "endpoint with the refresh token and retry. When refreshing fails too (401), sign in again.",
    ),
    error_codes=(
        ErrorCodeSpec("MISSING_TOKEN", 401, "The route needs a credential and none was sent."),
        ErrorCodeSpec("INVALID_TOKEN", 401, "The access or refresh token is malformed or not valid."),
        ErrorCodeSpec("TOKEN_EXPIRED", 401, "The token has expired: refresh an access token, sign in again for a refresh token."),
        ErrorCodeSpec("TOKEN_REVOKED", 401, "The refresh token was revoked (logout, password change or reset, or a reused rotated token ended its session); sign in again. With Redis, an access token issued before a logout of all sessions, a password change or reset, a role change or a deactivation is refused with this code too (`auth.access_token_expire_minutes` bounds the window without it)."),
ErrorCodeSpec("AUTH_UNAVAILABLE", 503, "A used one-time sign-in code or nonce could not be recorded, an MFA code or a one-time code send could not be counted, an access token's revocation could not be checked or recorded (database or Redis unreachable), an auth route's rate limit could not be counted (database and Redis both unreachable), or the provider's signing keys could not be fetched, so the request was not accepted; retry."),
        ErrorCodeSpec("INVALID_API_KEY", 401, "The API key is unknown, revoked or expired."),
        ErrorCodeSpec("ENCRYPTION_KEY_UNKNOWN", 500, "A stored secret (MFA or social sign-in data) cannot be decrypted, usually because the encryption key changed; the operator must restore the key."),
        ErrorCodeSpec("INVALID_CREDENTIALS", 401, "Wrong email or password, or a wrong current password on change-password."),
        ErrorCodeSpec("INVALID_OTP", 401, "The one-time code is wrong, expired, already used, or was tried too many times."),
        ErrorCodeSpec("OTP_TOO_MANY_CODES", 429, "Too many one-time codes were sent to this phone or address in the last hour."),
        ErrorCodeSpec("CODE_SIGN_IN_DISABLED", 403, "Signing in with a code by this channel (sms or email) is not listed in auth.code_sign_in."),
        ErrorCodeSpec("INVALID_MFA_CODE", 401, "The MFA or backup code is wrong, or was already used."),
        ErrorCodeSpec("MFA_LOCKED", 401, "5 MFA codes without a correct one for this user in 15 minutes; the code was not checked; retry after 15 minutes."),
        ErrorCodeSpec("SOCIAL_AUTH_FAILED", 401, "The social provider sign-in did not complete."),
        ErrorCodeSpec("MOBILE_SIGN_IN_NOT_SUPPORTED", 400, "The provider's native sign-in gives nothing Kirak can check was issued to this app (OAuth 1, SAML, ...), or an access token was sent to a provider other than facebook, or a code_verifier was sent for a provider that does not do PKCE; use the web flow with redirect_to, or send id_token / code."),
        ErrorCodeSpec("NONCE_REQUIRED", 401, "auth.social.<provider>.nonce is required and the mobile sign-in sent no nonce."),
        ErrorCodeSpec("NONCE_MISMATCH", 401, "The nonce does not match the ID token's nonce claim, or the token has a nonce and none was sent."),
        ErrorCodeSpec("NONCE_REUSED", 401, "This ID token and nonce already signed in once; sign in again."),
        ErrorCodeSpec("INVALID_REDIRECT", 400, "redirect_to is not in auth.redirect_urls, or the PKCE code_challenge is missing, malformed or not S256."),
        ErrorCodeSpec("INVALID_GRANT", 400, "The sign-in code is unknown, expired, already used, or the code_verifier or redirect_to does not match; sign in again."),
        ErrorCodeSpec("SOCIAL_PROVIDER_ERROR", 502, "A social sign-in failed because the provider could not be reached or failed on its side: at /login (OAuth 1 and OpenID 2 providers call the provider there) or when the code is exchanged at the callback or the mobile route."),
        ErrorCodeSpec("SOCIAL_AUTH_CANCELLED", 401, "The user cancelled at the provider; sent to redirect_to as error=SOCIAL_AUTH_CANCELLED."),
        ErrorCodeSpec("SOCIAL_EMAIL_MISSING", 401, "The provider sent no email address (the user did not allow access to it, or the provider has none), so the sign-in cannot find or create an account. For a provider that has no email to send, auth.social.<provider>.allow_no_email creates the account without one."),
        ErrorCodeSpec("SOCIAL_EMAIL_NOT_VERIFIED", 409, "An account has the email of this social sign-in but its own email is not verified, so the sign-in is not linked to it."),
        ErrorCodeSpec("SOCIAL_EMAIL_PRIVATE", 403, "A first GitHub sign-in whose email is private, and auth.social.github.require_public_email is on. The message tells the user to make the email public on GitHub and sign in again."),
        ErrorCodeSpec("MFA_REQUIRED", 403, "The account has MFA and no tokens were issued: send `details.mfa_token` with an MFA code to mfa_challenge (a password login may instead repeat with `mfa_code`). From setup_mfa: send `code` to add another authenticator."),
        ErrorCodeSpec("INVALID_MFA_TOKEN", 401, "mfa_challenge: the mfa_token is invalid, expired (5 minutes) or already used; sign in again."),
        ErrorCodeSpec("MFA_METHOD_LIMIT", 409, "setup_mfa: the user has 5 authenticators already; remove one first."),
        ErrorCodeSpec("ACCOUNT_INACTIVE", 403, "The account is deactivated."),
        ErrorCodeSpec("ACCOUNT_CLOSED", 403, "The account was closed; it cannot sign in. Its data is deleted when auth.account_close_window is over. When its user closed it and auth.account_reopen is on, a sign-in that passed every check carries details.reopen_token, closed_at and purge_at: send the token to reopen_account."),
        ErrorCodeSpec("INVALID_REOPEN_TOKEN", 401, "reopen_account: the reopen token is invalid, expired or used, or the account can no longer be reopened; sign in again."),
        ErrorCodeSpec("ACCOUNT_ALREADY_CLOSED", 409, "close_account: the account is closed already."),
        ErrorCodeSpec("ACCOUNT_NOT_CLOSED", 409, "restore_account: the account is not closed."),
        ErrorCodeSpec("ACCOUNT_PURGE_STARTED", 409, "restore_account: the account's window is over and its data is being deleted."),
        ErrorCodeSpec("REAUTH_REQUIRED", 401, "close_account for an account without a password: sign in again and close within 5 minutes."),
        ErrorCodeSpec("ACTIVE_SUBSCRIPTION", 409, "close_account: a subscription can still bill the user; cancel it first (details.subscription_ids)."),
        ErrorCodeSpec("ACTIVE_MERCHANT_ACCOUNT", 409, "close_account: the user has a merchant account; settle and remove it first."),
        ErrorCodeSpec("EMAIL_NOT_VERIFIED", 403, "The email address must be verified before signing in. Also a first social sign-in whose email the provider did not confirm as verified, when auth.social.<provider>.require_verified_email is on."),
        ErrorCodeSpec("WEAK_PASSWORD", 400, "The new password does not meet the password rules; `message` says which."),
        ErrorCodeSpec("INVALID_RESET_TOKEN", 400, "The password reset link is invalid or already used."),
        ErrorCodeSpec("INVALID_VERIFICATION_TOKEN", 400, "The email verification link is invalid or expired, or its account or address no longer exists."),
        ErrorCodeSpec("EMAIL_ALREADY_VERIFIED", 409, "The email address of the verification link, or of the signed-in user, is already verified."),
        ErrorCodeSpec("EMAIL_ALREADY_EXISTS", 409, "An account with this email exists."),
        ErrorCodeSpec("REGISTRATION_CLOSED", 403, "auth.registration is closed: register, a first code sign-in (phone or email) and a first social sign-in create no account."),
        ErrorCodeSpec("PHONE_IN_USE", 409, "Another account has this phone number, so it cannot be added to this one."),
        ErrorCodeSpec("KEY_ROTATION_UNAVAILABLE", 409, "rotate_keys: this process runs only per request and the scheduler module is off, so a rotation cannot run in the background; enable the scheduler."),
        ErrorCodeSpec("USER_DATA_ERROR", 500, "The signed-in user's record could not be read."),
        ErrorCodeSpec("EMAIL_NOT_CONFIGURED", 503, "An auth email cannot be sent: no email provider (notifications module) and no email relay."),
        ErrorCodeSpec("RELAY_LIMIT_REACHED", 429, "The email relay refused the auth email: its sending limit is reached."),
        ErrorCodeSpec("RELAY_SEND_FAILED", 502, "The email relay refused the auth email; details.relay_code says why."),
        ErrorCodeSpec("RELAY_UNAVAILABLE", 502, "The email relay could not be reached."),
    ),
)

# Readable names of common social login providers. social-core has none; every other
# backend gets one derived from its name (e.g. "yammer" -> "Yammer"). A test fails when a
# name here is no longer a backend of the installed social-core.
SOCIAL_DISPLAY_NAMES = {
    "google-oauth2": "Google",
    "google-openidconnect": "Google (OpenID Connect)",
    "google-onetap": "Google One Tap",
    "google-oauth": "Google (legacy OAuth 1)",
    "github": "GitHub",
    "github-app": "GitHub App",
    "github-enterprise": "GitHub Enterprise",
    "github-org": "GitHub (organization members)",
    "github-team": "GitHub (team members)",
    "apple-id": "Apple",
    "facebook": "Facebook",
    "facebook-app": "Facebook (canvas app)",
    "facebook-limited-login": "Facebook Limited Login",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "twitter": "X (Twitter, OAuth 1)",
    "twitter-oauth2": "X (Twitter)",
    "linkedin-oauth2": "LinkedIn",
    "linkedin-openidconnect": "LinkedIn (OpenID Connect)",
    "microsoft-graph": "Microsoft account",
    "azuread-oauth2": "Microsoft Entra ID",
    "azuread-oauth2-v2": "Microsoft Entra ID (v2 endpoint)",
    "azuread-tenant-oauth2": "Microsoft Entra ID (single tenant)",
    "azuread-v2-tenant-oauth2": "Microsoft Entra ID (single tenant, v2 endpoint)",
    "azuread-b2c-oauth2": "Azure AD B2C",
    "discord": "Discord",
    "slack": "Slack",
    "gitlab": "GitLab",
    "bitbucket-oauth2": "Bitbucket",
    "auth0": "Auth0",
    "auth0_openidconnect": "Auth0 (OpenID Connect)",
    "okta-oauth2": "Okta",
    "okta-openidconnect": "Okta (OpenID Connect)",
    "keycloak": "Keycloak",
    "cognito": "Amazon Cognito",
    "amazon": "Login with Amazon",
    "spotify": "Spotify",
    "twitch": "Twitch",
    "reddit": "Reddit",
    "dropbox-oauth2": "Dropbox",
    "salesforce-oauth2": "Salesforce",
    "zoom-oauth2": "Zoom",
    "yahoo-oauth2": "Yahoo",
    "yandex-oauth2": "Yandex",
    "vk-oauth2": "VK",
    "stackoverflow": "Stack Overflow",
    "patreon": "Patreon",
    "shopify": "Shopify",
    "saml": "SAML single sign-on",
    "strava": "Strava",
    "atlassian": "Atlassian",
    "box": "Box",
    "coinbase": "Coinbase",
    "digitalocean": "DigitalOcean",
    "hubspot": "HubSpot",
    "line": "LINE",
    "kakao": "Kakao",
    "naver": "Naver",
    "weixin": "WeChat",
}

# The website of each social login backend, e.g. for a logo. The backends in SOCIAL_NO_VENDOR
# are protocols, Kirak's own sign-in or a service that has shut down (mineid): no site to
# link to. A test fails when an installed backend is in neither.
SOCIAL_NO_VENDOR = ("cas", "email", "mineid", "oidc", "openid", "saml", "username")
_GOOGLE_SITE = "https://www.google.com/"
_GITHUB_SITE = "https://github.com/"
_GITHUB_ENTERPRISE_SITE = "https://github.com/enterprise"
_FACEBOOK_SITE = "https://www.facebook.com/"
_X_SITE = "https://x.com/"
_LINKEDIN_SITE = "https://www.linkedin.com/"
_MICROSOFT_SITE = "https://www.microsoft.com/"
_ENTRA_SITE = "https://www.microsoft.com/security/business/microsoft-entra"
_AUTH0_SITE = "https://auth0.com/"
_OKTA_SITE = "https://www.okta.com/"
_PAYPAL_SITE = "https://www.paypal.com/"
_SALESFORCE_SITE = "https://www.salesforce.com/"
_YANDEX_SITE = "https://yandex.com/"
_VK_SITE = "https://vk.com/"
_WECHAT_SITE = "https://www.wechat.com/"
_MAILRU_SITE = "https://mail.ru/"
_ODNOKLASSNIKI_SITE = "https://ok.ru/"
_EVERNOTE_SITE = "https://evernote.com/"
_FEDORA_SITE = "https://fedoraproject.org/"
_ORCID_SITE = "https://orcid.org/"
_VIMEO_SITE = "https://vimeo.com/"
_CLIO_SITE = "https://www.clio.com/"
_YAMMER_SITE = "https://www.microsoft.com/microsoft-viva/engage"
_DFN_SITE = "https://www.dfn.de/"
SOCIAL_WEBSITES = {
    "google-oauth2": _GOOGLE_SITE,
    "google-openidconnect": _GOOGLE_SITE,
    "google-onetap": _GOOGLE_SITE,
    "google-oauth": _GOOGLE_SITE,
    "github": _GITHUB_SITE,
    "github-app": _GITHUB_SITE,
    "github-org": _GITHUB_SITE,
    "github-team": _GITHUB_SITE,
    "github-enterprise": _GITHUB_ENTERPRISE_SITE,
    "github-enterprise-org": _GITHUB_ENTERPRISE_SITE,
    "github-enterprise-team": _GITHUB_ENTERPRISE_SITE,
    "apple-id": "https://www.apple.com/",
    "facebook": _FACEBOOK_SITE,
    "facebook-app": _FACEBOOK_SITE,
    "facebook-limited-login": _FACEBOOK_SITE,
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/",
    "twitter": _X_SITE,
    "twitter-oauth2": _X_SITE,
    "linkedin-oauth2": _LINKEDIN_SITE,
    "linkedin-openidconnect": _LINKEDIN_SITE,
    "linkedin-mobile-oauth2": _LINKEDIN_SITE,
    "microsoft-graph": _MICROSOFT_SITE,
    "azuread-oauth2": _ENTRA_SITE,
    "azuread-oauth2-v2": _ENTRA_SITE,
    "azuread-tenant-oauth2": _ENTRA_SITE,
    "azuread-v2-tenant-oauth2": _ENTRA_SITE,
    "azuread-b2c-oauth2": "https://azure.microsoft.com/products/active-directory-b2c",
    "discord": "https://discord.com/",
    "slack": "https://slack.com/",
    "gitlab": "https://gitlab.com/",
    "bitbucket-oauth2": "https://bitbucket.org/",
    "bitbucket-datacenter-oauth2": "https://www.atlassian.com/software/bitbucket/enterprise",
    "auth0": _AUTH0_SITE,
    "auth0_openidconnect": _AUTH0_SITE,
    "okta-oauth2": _OKTA_SITE,
    "okta-openidconnect": _OKTA_SITE,
    "keycloak": "https://www.keycloak.org/",
    "cognito": "https://aws.amazon.com/cognito/",
    "amazon": "https://www.amazon.com/",
    "spotify": "https://www.spotify.com/",
    "twitch": "https://www.twitch.tv/",
    "reddit": "https://www.reddit.com/",
    "dropbox-oauth2": "https://www.dropbox.com/",
    "salesforce-oauth2": _SALESFORCE_SITE,
    "salesforce-oauth2-sandbox": _SALESFORCE_SITE,
    "zoom-oauth2": "https://zoom.us/",
    "yahoo-oauth2": "https://www.yahoo.com/",
    "yandex-oauth2": _YANDEX_SITE,
    "yandex-openid": _YANDEX_SITE,
    "yaru": _YANDEX_SITE,
    "vk-oauth2": _VK_SITE,
    "vk-app": _VK_SITE,
    "vk-openapi": _VK_SITE,
    "stackoverflow": "https://stackoverflow.com/",
    "patreon": "https://www.patreon.com/",
    "shopify": "https://www.shopify.com/",
    "strava": "https://www.strava.com/",
    "atlassian": "https://www.atlassian.com/",
    "box": "https://www.box.com/",
    "coinbase": "https://www.coinbase.com/",
    "digitalocean": "https://www.digitalocean.com/",
    "hubspot": "https://www.hubspot.com/",
    "line": "https://line.me/",
    "kakao": "https://www.kakaocorp.com/",
    "naver": "https://www.naver.com/",
    "weixin": _WECHAT_SITE,
    "weixinapp": _WECHAT_SITE,
    "angel": "https://wellfound.com/",
    "arcgis": "https://www.arcgis.com/",
    "asana": "https://asana.com/",
    "battlenet-oauth2": "https://battle.net/",
    "belgiumeid": "https://eid.belgium.be/",
    "bungie": "https://www.bungie.net/",
    "cesid": "https://www.cesnet.cz/",
    "chatwork": "https://go.chatwork.com/",
    "cilogon-oauth2": "https://www.cilogon.org/",
    "classlink": "https://www.classlink.com/",
    "clever": "https://clever.com/",
    "coding": "https://coding.net/",
    "coursera": "https://www.coursera.org/",
    "dailymotion": "https://www.dailymotion.com/",
    "datagouv": "https://www.data.gouv.fr/",
    "deezer": "https://www.deezer.com/",
    "discogs": "https://www.discogs.com/",
    "discourse": "https://www.discourse.org/",
    "disqus": "https://disqus.com/",
    "douban-oauth2": "https://www.douban.com/",
    "dribbble": "https://dribbble.com/",
    "drip": "https://www.drip.com/",
    "e-infra_cz": "https://www.e-infra.cz/",
    "egi-checkin": "https://www.egi.eu/service/check-in/",
    "elixir": "https://elixir-europe.org/",
    "etsy": "https://www.etsy.com/",
    "eventbrite": "https://www.eventbrite.com/",
    "eveonline": "https://www.eveonline.com/",
    "evernote": _EVERNOTE_SITE,
    "fedora": _FEDORA_SITE,
    "fedora-oidc": _FEDORA_SITE,
    "fence": "https://gen3.org/",
    "fitbit": "https://www.fitbit.com/",
    "flat": "https://flat.io/",
    "flickr": "https://www.flickr.com/",
    "foursquare": "https://foursquare.com/",
    "gitea": "https://about.gitea.com/",
    "globus": "https://www.globus.org/",
    "goclio": _CLIO_SITE,
    "goclioeu": _CLIO_SITE,
    "grafana": "https://grafana.com/",
    "justgiving": "https://www.justgiving.com/",
    "kick": "https://kick.com/",
    "lastfm": "https://www.last.fm/",
    "launchpad": "https://launchpad.net/",
    "life_science": "https://lifescience-ri.eu/",
    "life_science_eosc": "https://lifescience-ri.eu/ls-login.html",
    "livejournal": "https://www.livejournal.com/",
    "loginradius": "https://www.loginradius.com/",
    "lyft": "https://www.lyft.com/",
    "mailchimp": "https://mailchimp.com/",
    "mailru": _MAILRU_SITE,
    "mailru-oauth2": _MAILRU_SITE,
    "mapmyfitness": "https://www.mapmyfitness.com/",
    "mediawiki": "https://www.mediawiki.org/",
    "meetup": "https://www.meetup.com/",
    "mendeley-oauth2": "https://www.mendeley.com/",
    "mixcloud": "https://www.mixcloud.com/",
    "monzo": "https://monzo.com/",
    "musicbrainz": "https://musicbrainz.org/",
    "nationbuilder": "https://nationbuilder.com/",
    "odnoklassniki-app": _ODNOKLASSNIKI_SITE,
    "odnoklassniki-oauth2": _ODNOKLASSNIKI_SITE,
    "openinfra": "https://openinfra.org/",
    "openshift": "https://www.redhat.com/en/technologies/cloud-computing/openshift",
    "openstack": "https://www.openstack.org/",
    "openstreetmap-oauth2": "https://www.openstreetmap.org/",
    "opensuse": "https://www.opensuse.org/",
    "orbi": "https://orbi.kr/",
    "orcid": _ORCID_SITE,
    "orcid-sandbox": _ORCID_SITE,
    "osso": "https://github.com/enterprise-oss/osso",
    "paypal-oauth2": _PAYPAL_SITE,
    "paypal-oauth2-sandbox": _PAYPAL_SITE,
    "phabricator": "https://www.phacility.com/phabricator/",
    "ping": "https://www.pingidentity.com/",
    "pinterest": "https://www.pinterest.com/",
    "vk-id": _VK_SITE,
    "weblate": "https://weblate.org/",
    "podio": "https://podio.com/",
    "pushbullet": "https://www.pushbullet.com/",
    "qiita": "https://qiita.com/",
    "qq": "https://im.qq.com/",
    "quizlet": "https://quizlet.com/",
    "scistarter": "https://scistarter.org/",
    "seznam-oauth2": "https://www.seznam.cz/",
    "simplelogin": "https://simplelogin.io/",
    "sketchfab": "https://sketchfab.com/",
    "soundcloud": "https://soundcloud.com/",
    "steam": "https://store.steampowered.com/",
    "stocktwits": "https://stocktwits.com/",
    "stripe": "https://stripe.com/",
    "surveymonkey": "https://www.surveymonkey.com/",
    "taobao": "https://www.taobao.com/",
    "telegram": "https://telegram.org/",
    "trello": "https://trello.com/",
    "tripit": "https://www.tripit.com/",
    "tumblr": "https://www.tumblr.com/",
    "twilio": "https://www.twilio.com/",
    "uber": "https://www.uber.com/",
    "ubuntu": "https://ubuntu.com/",
    "uffd": "https://git.cccv.de/uffd/uffd",
    "universe": "https://www.universe.com/",
    "untappd": "https://untappd.com/",
    "upwork": "https://www.upwork.com/",
    "vault": "https://www.hashicorp.com/products/vault",
    "vend": "https://www.lightspeedhq.com/",
    "vimeo": _VIMEO_SITE,
    "vimeo-oauth2": _VIMEO_SITE,
    "weibo": "https://weibo.com/",
    "wlcg": "https://wlcg.web.cern.ch/",
    "xing": "https://www.xing.com/",
    "yammer": _YAMMER_SITE,
    "yammer-staging": _YAMMER_SITE,
    "zotero": "https://www.zotero.org/",
    "cat": "https://nfdi4cat.org/",
    "chem": "https://www.nfdi4chem.de/",
    "culture": "https://nfdi4culture.de/",
    "daphne": "https://www.daphne4nfdi.de/",
    "datascience": "https://www.nfdi4datascience.de/",
    "eduid": _DFN_SITE,
    "eduid-staging": _DFN_SITE,
    "energy": "https://nfdi4energy.uol.de/",
    "fairmat": "https://www.fairmat-nfdi.eu/",
    "helmholtz": "https://www.helmholtz.de/",
    "immuno": "https://www.nfdi4immuno.de/",
    "infraproxy": "https://doc.nfdi-aai.de/",
    "infraproxy-staging": "https://doc.nfdi-aai.de/",
    "ing": "https://nfdi4ing.de/",
    "mardi": "https://www.mardi4nfdi.de/",
    "matWerk": "https://nfdi-matwerk.de/",
    "objects": "https://www.nfdi4objects.net/",
    "punch": "https://www.punch4nfdi.de/",
    "textplus": "https://www.text-plus.org/",
    "xcs": "https://nfdixcs.org/",
}
