# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from urllib.parse import parse_qs

from fastapi import APIRouter, Request, Body, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from .utils.router_helpers import build_social_login_params, build_social_callback_params, build_social_mobile_params
from .social import redirect
from kirak.core.oauth import OAUTH_STATE_COOKIE, STATE_TTL_MINUTES, verify_and_decode_oauth_state
from .utils.jwt import access_token_expire_seconds
from .utils.sign_up import refuse_if_closed
from .utils.otp import CHANNEL_SMS, sign_in_destination
from .utils.validation import text_param
from ..core.context import set_request_context
from ..core import access_levels
from ..core.route_operation import route_operation
from .operations.get_current_user import require_access, resolve_caller
from kirak.core.exceptions import (
    KirakException,
    ValidationError,
    AuthenticationError,
)

# Auth-specific rate limits -- security controls, not CRUD throughput.
# These do not read from rate_limit.default_max_requests so changing the CRUD
# default cannot accidentally loosen auth limits.
# The global rate_limit.enabled flag still applies.
_AUTH_RATE_LIMITS = {
    "login:ip:":           (5,  60),
    "login:email:":        (3,  60),
    # Failed passwords per (email, IP): a lock, so a correct password is refused while it holds.
    "login:pair:":         (5,  900),
    "register:ip:":        (5,  60),
    "pwd:reset:email:":    (3,  3600),
    "verify-email:ip:":    (5,  60),
    "social:callback:ip:": (20, 60),
    "social:mobile:ip:":   (20, 60),
    "social:exchange:ip:": (20, 60),
    "otp:req:phone:":      (3,  3600),
    "otp:verify:phone:":   (5,  3600),
    "otp:req:email:":      (3,  3600),
    "otp:verify:email:":   (5,  3600),
    "phone:req:user:":     (3,  3600),
    "phone:verify:user:":  (5,  3600),
    "email:req:user:":     (3,  3600),
    "verify-code:req:user:": (3, 3600),
    "verify-code:user:":   (5,  3600),
    "email-change:ip:":    (5,  60),
    "setup-mfa:ip:":       (5,  60),
    "verify-mfa:ip:":      (5,  60),
    "disable-mfa:ip:":     (5,  60),
    "mfa-methods:ip:":     (5,  60),
    "mfa-challenge:ip:":   (10, 60),
    "close:user:":         (3,  3600),
    "reopen:ip:":          (10, 60),
}
_AUTH_RATE_LIMIT_FALLBACK = (5, 60)
_SECONDS_PER_DAY = 86400
# access_denied is the OAuth standard code for a refusal; providers add their own wording
# (Apple and LinkedIn: user_cancelled_authorize, LinkedIn: user_cancelled_login), so a code that
# names a cancel or a denial counts.
_CANCEL_WORDS = ("cancel", "denied")
_FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


async def _form_fields(request: Request) -> dict:
    """The fields of a urlencoded POST body. Read with the standard library so a plain install
    (no python-multipart) works."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != _FORM_CONTENT_TYPE:
        raise ValidationError(f"The callback body must be {_FORM_CONTENT_TYPE}.")
    body = (await request.body()).decode("utf-8", errors="replace")
    return {key: values[0] for key, values in parse_qs(body, keep_blank_values=True).items()}


def get_router(auth):
    router = APIRouter()  # prefix (routes.auth_prefix) added by kirak_instance.py mount_routers()

    def _extract_ip(request: Request) -> str:
        """Extract real client IP, honoring trusted proxies from kirak.json."""
        from kirak.core.utils.crud_rate_limit import app_client_ip
        return app_client_ip(request, getattr(auth, "kirak", None))

    def _client_info(request: Request) -> dict:
        """IP (honoring trusted proxies) and User-Agent recorded on sessions and audit events.
        Applied over the body, so a client cannot choose what gets recorded."""
        return {"ip_address": _extract_ip(request), "user_agent": request.headers.get("user-agent")}

    def _access_cookie() -> dict:
        return {"key": auth.config.cookie_name, "domain": auth.config.cookie_domain, "path": "/",
                "httponly": True, "secure": True, "samesite": "lax"}

    def _refresh_cookie() -> dict:
        """Sent only to the auth routes, and never from another site's page: a refresh or a
        sign-out cannot be started from elsewhere (the Origin check refuses those too)."""
        return {"key": auth.config.refresh_cookie_name, "domain": auth.config.cookie_domain,
                "path": auth.mount_path or "/", "httponly": True, "secure": True, "samesite": "strict"}

    def _session_response(result: dict) -> JSONResponse:
        """The response of a route that may start or renew a session. With auth.cookie_name the
        access token is also a cookie; with auth.refresh_cookie_name the refresh token is only a
        cookie, left out of the body, so no page script can read it."""
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        refresh_token = data.get("refreshToken") if auth.config.refresh_cookie_name else None
        if refresh_token:
            result = {**result, "data": {k: v for k, v in data.items() if k != "refreshToken"}}
        response = JSONResponse(content=result)
        if data.get("accessToken") and auth.config.cookie_name:
            response.set_cookie(**_access_cookie(), value=data["accessToken"],
                                max_age=access_token_expire_seconds(auth.config))
        if refresh_token:
            response.set_cookie(**_refresh_cookie(), value=refresh_token,
                                max_age=auth.config.refresh_token_expire_days * _SECONDS_PER_DAY)
        return response

    def _end_session_cookies(response: JSONResponse) -> None:
        """Delete the session cookies, with the attributes they were set with: browsers may
        ignore a deletion that does not match."""
        if auth.config.cookie_name:
            response.delete_cookie(**_access_cookie())
        if auth.config.refresh_cookie_name:
            response.delete_cookie(**_refresh_cookie())

    def _refresh_token_of(request: Request, payload: dict, key: str) -> dict:
        """payload with the refresh token from the body, else from the refresh cookie."""
        if payload.get(key) or not auth.config.refresh_cookie_name:
            return payload
        cookie = request.cookies.get(auth.config.refresh_cookie_name)
        return {**payload, key: cookie} if cookie else payload

    async def _rate_limit(key: str, record: bool = True):
        try:
            if not auth.kirak.manifest.rate_limit.enabled:
                return None, {}
        except Exception:
            pass
        max_requests, window_seconds = _AUTH_RATE_LIMIT_FALLBACK
        for prefix, (mr, ws) in _AUTH_RATE_LIMITS.items():
            if key.startswith(prefix):
                max_requests, window_seconds = mr, ws
                break
        from kirak.core.utils.crud_rate_limit import enforce_rate_limit
        db = auth.kirak.db if (hasattr(auth, "kirak") and auth.kirak is not None) else None
        return await enforce_rate_limit(key, max_requests, window_seconds, db=db, logger=auth.logger,
                                        fail_closed=True, record=record)

    @router.post("/login", openapi_extra=route_operation("auth.login", "ip_address", "user_agent"), tags=["auth: session"],
                 summary="Sign in with email and password; see Session flow")
    async def login_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        ip = _extract_ip(request)
        email = text_param(payload, "email").lower()
        rlt, rl_hdrs = await _rate_limit(f"login:ip:{ip}")
        if rlt:
            return rlt
        pair_key = f"login:pair:{email}:{ip}"
        if email:
            # The response keeps the IP counter's X-RateLimit-* headers
            rlt, _ = await _rate_limit(f"login:email:{email}")
            if rlt:
                return rlt
            # Only checked here: a failed password is counted below, after the password check
            rlt, _ = await _rate_limit(pair_key, record=False)
            if rlt:
                return rlt
        try:
            result = await auth.login({**payload, **_client_info(request)})
        except AuthenticationError as exc:
            if email and exc.code == "INVALID_CREDENTIALS":
                refused, _ = await _rate_limit(pair_key)
                if refused:
                    return refused
            raise
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v

        return response

    @router.post("/register", openapi_extra=route_operation("auth.register", "method"), tags=["auth: session"],
                 summary="Create an account with email and password; see Session flow")
    async def register_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"register:ip:{ip}")
        if rlt:
            return rlt
        refuse_if_closed(auth)
        result = await auth.register(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/logout", openapi_extra=route_operation("auth.logout"), tags=["auth: session"],
                 summary="Sign out; see Session flow")
    async def logout_route(params: Request, payload: dict = Body(default={})):
        set_request_context(params)
        result = await auth.logout(_refresh_token_of(params, payload, "token"))
        response = JSONResponse(content=result)
        _end_session_cookies(response)
        return response

    @router.post("/change-password", openapi_extra=route_operation("auth.change_password"), tags=["auth: password"],
                 summary="Change the signed-in user's password")
    async def change_password_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        result = await auth.change_password(payload)
        return JSONResponse(content=result)

    @router.post("/request-reset-password", openapi_extra=route_operation("auth.request_reset_password"), tags=["auth: password"],
                 summary="Email a password reset link")
    async def request_reset_password(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        email = text_param(payload, "email").lower()
        rl_hdrs: dict = {}
        if email:
            rlt, rl_hdrs = await _rate_limit(f"pwd:reset:email:{email}")
            if rlt:
                return rlt
        result = await auth.request_reset_password(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/reset-password", openapi_extra=route_operation("auth.reset_password"), tags=["auth: password"],
                 summary="Set a new password from a reset link")
    async def reset_password_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        result = await auth.reset_password(payload)
        return JSONResponse(content=result)
    
    @router.get("/forgot-password", openapi_extra=route_operation("auth.forgot_password"), response_class=HTMLResponse, tags=["auth: password"],
                summary="HTML page with the password reset form, opened from the reset email")
    async def forgot_password_route(request: Request):
        return await auth.forgot_password({"request": request})

    @router.get("/verify-email", openapi_extra=route_operation("auth.verify_email_page"), response_class=HTMLResponse,
                tags=["auth: email verification"],
                summary="HTML page the verification email links to; its button calls POST verify-email")
    async def verify_email_page_route(request: Request):
        return await auth.verify_email_page({"request": request})

    @router.post("/verify-email", openapi_extra=route_operation("auth.verify_email"), tags=["auth: email verification"],
                 summary="Mark an address verified with the `token` of a verification link")
    async def verify_email_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        rlt, rl_hdrs = await _rate_limit(f"verify-email:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        response = JSONResponse(content=await auth.verify_email(payload))
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.get("/me", openapi_extra=route_operation("auth.get_current_user"), tags=["auth: session"],
                summary="The signed-in user")
    async def get_me(request: Request):
        set_request_context(request)
        result = await auth.get_current_user({"request": request})
        return JSONResponse(content=result)

    @router.post("/get-current-user", openapi_extra=route_operation("auth.get_current_user"), tags=["auth: session"],
                 summary="The signed-in user; same as the `me` route")
    async def get_current_user(request: Request, payload: dict = Body(default={})):
        set_request_context(request)
        result = await auth.get_current_user({"request": request, **payload})
        return JSONResponse(content=result)

    @router.post("/generate-verification-link", openapi_extra=route_operation("auth.generate_verification_link"), tags=["auth: email verification"],
                 summary="Admin or system only: a verification or reset link for a user -> `data.secure_link`")
    async def generate_verification_link(request: Request, payload: dict = Body(...)):
        require_access(access_levels.ADMIN, await resolve_caller(auth, request))
        result = await auth.generate_verification_link(payload)
        return JSONResponse(content=result)
    
    # ==================== Token Management ====================
    
    @router.post("/refresh-token", openapi_extra=route_operation("auth.refresh_token", "ip_address", "user_agent"), tags=["auth: session"],
                 summary="New access and refresh tokens for a refresh token; see Session flow")
    async def refresh_token_route(request: Request, payload: dict = Body(default={})):
        payload = _refresh_token_of(request, payload, "refreshToken")
        return _session_response(await auth.refresh_token({**payload, **_client_info(request)}))

    # ==================== Social Auth (OAuth) ====================
    
    @router.get("/{provider}/login", openapi_extra=route_operation("auth.social_login", "ip_address", "user_agent"), tags=["auth: social sign-in"],
                response_class=RedirectResponse, status_code=307,
                summary="Start a social sign-in: redirects the browser to the provider")
    async def social_login_route(
        provider: str,
        request: Request,
        platform: str = Query(None, description="Client platform: ios, android, web"),
        flow: str = Query(None, description="Auth flow: signup, login"),
        role: str = Query(None, description="User role: user, influencer, etc."),
        device_token: str = Query(None, description="Device token for push notifications"),
        redirect_to: str = Query(None, description="Return to this URL (one of auth.redirect_urls) with a one-time code"),
        code_challenge: str = Query(None, description="PKCE S256 challenge; required with redirect_to"),
        code_challenge_method: str = Query(None, description="PKCE method: S256"),
    ):
        params = build_social_login_params(provider, request)
        # Add optional extended parameters
        if platform:
            params["platform"] = platform
        if flow:
            params["flow"] = flow
        if role:
            params["role"] = role
        if device_token:
            params["device_token"] = device_token
        if redirect_to:
            params["redirect_to"] = redirect_to
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = code_challenge_method
        result = await auth.social_login(params)
        response = RedirectResponse(url=result["data"]["authorization_url"])
        if not redirect_to:
            # Ties the sign-in to this browser (the callback checks it). SameSite=None: Apple's
            # callback is a cross-site form POST, which does not carry a Lax cookie.
            response.set_cookie(key=OAUTH_STATE_COOKIE, value=result["data"]["state"], path=auth.mount_path or "/",
                                max_age=STATE_TTL_MINUTES * 60, httponly=True, secure=True, samesite="none")
        return response

    def _state_redirect(state: str):
        """The redirect_to of a valid state. An invalid state's redirect_to cannot be trusted:
        None, and the error is answered as JSON."""
        try:
            return verify_and_decode_oauth_state(state or "", auth.config.jwt_secret_key).redirect_to
        except ValueError:
            return None

    def _redirect_with_error(redirect_to: str, code: str, message: str) -> RedirectResponse:
        return RedirectResponse(url=redirect.with_query(redirect_to, {"error": code, "error_description": message}),
                                status_code=303)

    def _provider_error(error: str) -> KirakException:
        """The provider sent the user back without a code (cancelled or refused)."""
        if any(word in error.lower() for word in _CANCEL_WORDS):
            return AuthenticationError("The sign-in was cancelled.", code="SOCIAL_AUTH_CANCELLED")
        return AuthenticationError("The provider did not complete the sign-in.", code="SOCIAL_AUTH_FAILED")
    
    async def social_callback_route(provider: str, request: Request, code: str = Query(None),
                                    state: str = Query(None), error: str = Query(None)):
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"social:callback:ip:{ip}")
        if rlt:
            return rlt
        post_data = None
        if request.method == "POST":
            # Apple returns its result as a form POST. social-core reads every field (the name
            # arrives in `user`, on the first authorization only); the query string is ignored.
            post_data = await _form_fields(request)
            code, state, error = post_data.get("code"), post_data.get("state"), post_data.get("error")
        redirect_to = _state_redirect(state)
        if error or not code:
            failure = _provider_error(error or "")
            if redirect_to:
                return _redirect_with_error(redirect_to, failure.code, failure.message)
            raise failure
        params = {**build_social_callback_params(provider, code, state, request), **_client_info(request),
                  "state_cookie": request.cookies.get(OAUTH_STATE_COOKIE)}
        if post_data:
            params["post_data"] = post_data
        try:
            result = await auth.social_callback(params)
        except KirakException as exc:
            if redirect_to:
                return _redirect_with_error(redirect_to, exc.code, exc.message)
            raise
        if redirect_to:
            return RedirectResponse(url=result["data"]["redirect_url"], status_code=303)
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        response.delete_cookie(OAUTH_STATE_COOKIE, path=auth.mount_path or "/", httponly=True, secure=True,
                               samesite="none")


        return response

    # One route per method: a route with methods=["GET", "POST"] gives both the same OpenAPI
    # operationId, which makes openapi.json invalid.
    for _method in ("GET", "POST"):
        router.add_api_route("/{provider}/callback", social_callback_route, methods=[_method],
                             openapi_extra=route_operation("auth.social_callback", "ip_address", "user_agent"), tags=["auth: social sign-in"],
                             summary="The provider's redirect target; not called by app code")

    @router.post("/{provider}/mobile", openapi_extra=route_operation("auth.social_mobile_auth", "ip_address", "user_agent"), tags=["auth: social sign-in"],
                 summary="Sign in from a mobile app with a social provider")
    async def social_mobile_auth_route(provider: str, request: Request, payload: dict = Body(...)):
        # Handle social authentication from mobile apps
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"social:mobile:ip:{ip}")
        if rlt:
            return rlt
        params = {**build_social_mobile_params(provider, request, payload), **_client_info(request)}
        result = await auth.social_mobile_auth(params)
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v


        return response

    @router.post("/token/exchange", openapi_extra=route_operation("auth.social_exchange_code", "ip_address", "user_agent"),
                 tags=["auth: social sign-in"],
                 summary="Trade the one-time code from a social sign-in redirect for tokens")
    async def social_exchange_code_route(request: Request, payload: dict = Body(...)):
        rlt, rl_hdrs = await _rate_limit(f"social:exchange:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        params = {
            "code": payload.get("code"),
            "code_verifier": payload.get("code_verifier"),
            "redirect_to": payload.get("redirect_to"),
            **_client_info(request),
        }
        result = await auth.social_exchange_code(params)
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v

        return response

    # ==================== OTP Auth ====================

    def _otp_limit_key(kind: str, payload: dict) -> str:
        # A phone keeps its "phone" key; an email address is limited on its own.
        channel, destination = sign_in_destination(payload)
        return f"otp:{kind}:{'phone' if channel == CHANNEL_SMS else 'email'}:{destination}"

    @router.post("/request-otp", openapi_extra=route_operation("auth.request_otp"), tags=["auth: one-time codes"],
                 summary="Send a one-time sign-in code by SMS or email")
    async def request_otp(payload: dict = Body(...)):
        rlt, rl_hdrs = await _rate_limit(_otp_limit_key("req", payload))
        if rlt:
            return rlt
        result = await auth.request_otp(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/verify-otp", openapi_extra=route_operation("auth.verify_otp", "ip_address", "user_agent"), tags=["auth: one-time codes"],
                 summary="Sign in with that code -> the same data as login")
    async def verify_otp(request: Request, payload: dict = Body(...)):
        rlt, rl_hdrs = await _rate_limit(_otp_limit_key("verify", payload))
        if rlt:
            return rlt
        result = await auth.verify_otp({**payload, **_client_info(request)})
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v


        return response

    @router.post("/phone/request", openapi_extra=route_operation("auth.request_phone_link"), tags=["auth: one-time codes"],
                 summary="Text a code that adds a phone number to the signed-in user's account")
    async def request_phone_link(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        rlt, rl_hdrs = await _rate_limit(f"phone:req:user:{payload['_kirak_caller'].get('user_id')}")
        if rlt:
            return rlt
        result = await auth.request_phone_link(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/phone/verify", openapi_extra=route_operation("auth.verify_phone_link"), tags=["auth: one-time codes"],
                 summary="Store that phone number on the account with the texted code")
    async def verify_phone_link(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        rlt, rl_hdrs = await _rate_limit(f"phone:verify:user:{payload['_kirak_caller'].get('user_id')}")
        if rlt:
            return rlt
        result = await auth.verify_phone_link(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/email/change", openapi_extra=route_operation("auth.request_email_change"),
                 tags=["auth: email verification"],
                 summary="Email a link to the new address; the signed-in user's email changes when it is opened")
    async def request_email_change(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        rlt, rl_hdrs = await _rate_limit(f"email:req:user:{payload['_kirak_caller'].get('user_id')}")
        if rlt:
            return rlt
        result = await auth.request_email_change(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/verify-email/request-code", openapi_extra=route_operation("auth.request_email_verification_code"),
                 tags=["auth: email verification"],
                 summary="Email a code that verifies the signed-in user's address")
    async def request_email_verification_code(request: Request, payload: dict = Body(default={})):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        rlt, rl_hdrs = await _rate_limit(f"verify-code:req:user:{payload['_kirak_caller'].get('user_id')}")
        if rlt:
            return rlt
        result = await auth.request_email_verification_code(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/verify-email/code", openapi_extra=route_operation("auth.verify_email_code"),
                 tags=["auth: email verification"],
                 summary="Mark the signed-in user's address verified with that code")
    async def verify_email_code(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        rlt, rl_hdrs = await _rate_limit(f"verify-code:user:{payload['_kirak_caller'].get('user_id')}")
        if rlt:
            return rlt
        result = await auth.verify_email_code(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.get("/email/verify-change", openapi_extra=route_operation("auth.verify_email_change"),
                tags=["auth: email verification"],
                summary="HTML page that stores the new email (`token` query), opened from the email change link")
    async def verify_email_change(request: Request):
        rlt, _ = await _rate_limit(f"email-change:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        return await auth.verify_email_change({
            "request": request,
            "token": request.query_params.get("token", ""),
        })

    # ==================== API Key Management ====================

    async def _require_jwt_caller(request: Request):
        """Resolve caller from JWT. A missing/invalid credential raises, rendered by the
        app handler as a canonical 401."""
        caller = await auth.get_current_user({"request": request})
        return caller.get("data") or {}, None

    @router.post("/api-keys/create", openapi_extra=route_operation("auth.create_api_key"), tags=["auth: API keys"],
                 summary=("Create an API key for the signed-in user -> `data.api_key`, shown only once. "
                          "Access token only, not an API key"))
    async def create_api_key_route(request: Request, payload: dict = Body(default={})):
        # Create an API key for the authenticated user (JWT required).
        set_request_context(request)
        caller_data, _ = await _require_jwt_caller(request)
        payload["_kirak_caller"] = caller_data
        result = await auth.create_api_key(payload)
        return JSONResponse(content=result)

    @router.get("/api-keys/list", openapi_extra=route_operation("auth.list_api_keys"), tags=["auth: API keys"],
                summary="The signed-in user's API keys. Access token only, not an API key")
    async def list_api_keys_route(request: Request):
        # List API keys for the authenticated user (JWT required).
        set_request_context(request)
        caller_data, _ = await _require_jwt_caller(request)
        result = await auth.list_api_keys({"_kirak_caller": caller_data, "user_id": caller_data.get("user_id")})
        return JSONResponse(content=result)

    @router.delete("/api-keys/revoke", openapi_extra=route_operation("auth.revoke_api_key"), tags=["auth: API keys"],
                   summary="Revoke one of them by `id` or `key_prefix`. Access token only, not an API key")
    async def revoke_api_key_route(request: Request, payload: dict = Body(...)):
        # Revoke an API key by id or key_prefix (JWT required).
        set_request_context(request)
        caller_data, _ = await _require_jwt_caller(request)
        payload["_kirak_caller"] = caller_data
        result = await auth.revoke_api_key(payload)
        return JSONResponse(content=result)

    # ==================== Connected apps (OAuth) ====================

    @router.get("/connected-apps", openapi_extra=route_operation("auth.list_connected_apps"),
                tags=["auth: connected apps"],
                summary="The apps the signed-in user let connect to the MCP servers. Access token only, not an API key")
    async def list_connected_apps_route(request: Request):
        set_request_context(request)
        caller_data, _ = await _require_jwt_caller(request)
        return JSONResponse(content=await auth.list_connected_apps({"_kirak_caller": caller_data}))

    @router.delete("/connected-apps/{app_id}",
                   openapi_extra=route_operation("auth.revoke_connected_app", path={"app_id": "id"}),
                   tags=["auth: connected apps"],
                   summary="Disconnect one of them: its tokens stop working at once. Access token only, not an API key")
    async def revoke_connected_app_route(app_id: str, request: Request):
        set_request_context(request)
        caller_data, _ = await _require_jwt_caller(request)
        return JSONResponse(content=await auth.revoke_connected_app({"_kirak_caller": caller_data, "id": app_id}))

    # ==================== Account close ====================

    @router.post("/close-account", openapi_extra=route_operation("auth.close_account"), tags=["auth: account"],
                 summary=("Close the signed-in user's account (admin: `user_id` for another one). Access "
                          "token only, not an API key"))
    async def close_account_route(request: Request, payload: dict = Body(default={})):
        set_request_context(request)
        caller = await resolve_caller(auth, request)
        if not caller.get("user_id"):
            raise AuthenticationError("Authentication required", code="MISSING_TOKEN")
        if not caller.get("token"):
            raise AuthenticationError("Closing an account needs an access token, not an API key",
                                      code="INVALID_TOKEN")
        rlt, rl_hdrs = await _rate_limit(f"close:user:{caller['user_id']}")
        if rlt:
            return rlt
        result = await auth.close_account({**payload, "_kirak_caller": caller})
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        if str(result["data"]["user_id"]) == str(caller["user_id"]):
            _end_session_cookies(response)
        return response

    @router.post("/reopen-account", openapi_extra=route_operation("auth.reopen_account", "ip_address", "user_agent"),
                 tags=["auth: account"],
                 summary="Reopen an account its user closed: `reopen_token` from ACCOUNT_CLOSED -> the same data as login")
    async def reopen_account_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        rlt, rl_hdrs = await _rate_limit(f"reopen:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        response = _session_response(await auth.reopen_account({**payload, **_client_info(request)}))
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    # ==================== Encryption keys ====================

    @router.post("/keys/rotate", openapi_extra=route_operation("auth.rotate_keys"), tags=["auth: account"],
                 summary=("Admin or system: re-encrypt every stored secret with the first key of "
                          "KIRAK_AUTH_ENCRYPTION_KEYS, in the background (202)"))
    async def rotate_keys_route(request: Request, payload: dict = Body(default={})):
        set_request_context(request)
        caller = await resolve_caller(auth, request)
        require_access(access_levels.ADMIN, caller)
        result = await auth.rotate_keys({**payload, "_kirak_caller": caller})
        return JSONResponse(content=result, status_code=result["statusCode"])

    # ==================== MFA ====================

    @router.post("/setup-mfa", openapi_extra=route_operation("auth.setup_mfa"), tags=["auth: MFA"],
                 summary=("Start MFA for the signed-in user -> `data.provisioning_uri` (for an "
                          "authenticator app), `data.backup_codes`"))
    async def setup_mfa_route(request: Request, payload: dict = Body(default={})):
        set_request_context(request)
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"setup-mfa:ip:{ip}")
        if rlt:
            return rlt
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        result = await auth.setup_mfa(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/verify-mfa", openapi_extra=route_operation("auth.verify_mfa"), tags=["auth: MFA"],
                 summary="Confirm a code: `action` `activate` after setup (the default), or `login`")
    async def verify_mfa_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"verify-mfa:ip:{ip}")
        if rlt:
            return rlt
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        result = await auth.verify_mfa(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/disable-mfa", openapi_extra=route_operation("auth.disable_mfa"), tags=["auth: MFA"],
                 summary="Turn MFA off")
    async def disable_mfa_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        ip = _extract_ip(request)
        rlt, rl_hdrs = await _rate_limit(f"disable-mfa:ip:{ip}")
        if rlt:
            return rlt
        payload["_kirak_caller"], _ = await _require_jwt_caller(request)
        result = await auth.disable_mfa(payload)
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/mfa/challenge", openapi_extra=route_operation("auth.mfa_challenge", "ip_address", "user_agent"),
                 tags=["auth: MFA"],
                 summary="Finish a sign-in that answered MFA_REQUIRED: `mfa_token` and a `code` -> the same data as login")
    async def mfa_challenge_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        rlt, rl_hdrs = await _rate_limit(f"mfa-challenge:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        result = await auth.mfa_challenge({**payload, **_client_info(request)})
        response = _session_response(result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.get("/mfa/methods", openapi_extra=route_operation("auth.list_mfa_methods"), tags=["auth: MFA"],
                summary="The signed-in user's authenticators (name and dates) and how many backup codes are left")
    async def list_mfa_methods_route(request: Request):
        set_request_context(request)
        caller, _ = await _require_jwt_caller(request)
        return JSONResponse(content=await auth.list_mfa_methods({"_kirak_caller": caller}))

    @router.delete("/mfa/methods/{method_id}", openapi_extra=route_operation("auth.remove_mfa_method", "method_id"),
                   tags=["auth: MFA"], summary="Remove one authenticator; removing the last turns MFA off")
    async def remove_mfa_method_route(request: Request, method_id: str, payload: dict = Body(default={})):
        set_request_context(request)
        rlt, rl_hdrs = await _rate_limit(f"mfa-methods:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        caller, _ = await _require_jwt_caller(request)
        result = await auth.remove_mfa_method({**payload, "method_id": method_id, "_kirak_caller": caller})
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    @router.post("/mfa/backup-codes", openapi_extra=route_operation("auth.regenerate_backup_codes"),
                 tags=["auth: MFA"], summary="Replace the backup codes -> `data.backup_codes`, shown only once")
    async def regenerate_backup_codes_route(request: Request, payload: dict = Body(...)):
        set_request_context(request)
        rlt, rl_hdrs = await _rate_limit(f"mfa-methods:ip:{_extract_ip(request)}")
        if rlt:
            return rlt
        caller, _ = await _require_jwt_caller(request)
        result = await auth.regenerate_backup_codes({**payload, "_kirak_caller": caller})
        response = JSONResponse(content=result)
        for k, v in rl_hdrs.items():
            response.headers[k] = v
        return response

    return router