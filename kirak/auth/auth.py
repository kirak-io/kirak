# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Auth module initialization
"""
from ..core.base_module import BaseModule
from typing import Any, Dict, List, Callable

from .router import get_router
from .operations.login import _login
from .operations.register import _register
from .operations.logout import _logout
from .operations.change_password import _change_password
from .operations.reset_password import _reset_password
from .operations.verify_email import _verify_email, _verify_email_page
from .operations.get_current_user import _get_current_user
from .operations.generate_verification_link import _generate_verification_link
from .operations.request_reset_password import _request_reset_password
from .operations.request_otp import _request_otp
from .operations.verify_otp import _verify_otp
from .operations.phone_link import _request_phone_link, _verify_phone_link
from .operations.email_change import _request_email_change, _verify_email_change
from .operations.email_code import _request_email_verification_code, _verify_email_code
from .utils.otp import consume_code as _consume_code, issue_code as _issue_code
from .operations.refresh_token import _refresh_token
from .operations.forgot_password import _forgot_password
from .operations.setup_mfa import _setup_mfa
from .operations.verify_mfa import _verify_mfa
from .operations.disable_mfa import _disable_mfa
from .operations.mfa_methods import _list_mfa_methods, _regenerate_backup_codes, _remove_mfa_method
from .operations.mfa_challenge import _mfa_challenge
from .operations.create_api_key import _create_api_key
from .operations.revoke_api_key import _revoke_api_key
from .operations.list_api_keys import _list_api_keys
from .operations.connected_apps import _list_connected_apps, _revoke_connected_app
from .operations.close_account import _close_account, _reopen_account, _restore_account
from .operations.rotate_keys import _rotate_keys


def _social_operation(name: str) -> Callable:
    """A social sign-in operation that imports social_login on its first call: social-core and
    requests cost every app startup memory, and most apps name no social provider."""
    async def run(*args: Any, **kwargs: Any) -> Any:
        from .operations import social_login
        return await getattr(social_login, name)(*args, **kwargs)
    run.__name__ = name
    return run

class Auth(BaseModule):
    def __init__(self, kirak=None):
        self.kirak = kirak
        self.notifications = None
        self._config = None  # Lazy-loaded config
        self._purge_task = None  # the account purge loop, when the scheduler is not enabled
        self._rotation_task = None  # a key rotation run, when the scheduler is not enabled
        # Kirak's own pages a social sign-in may return to, besides auth.redirect_urls
        self.own_redirect_urls: List[str] = []
        super().__init__()

    async def _request_caller(self, auth_dependency: Callable, model_name: Any, request: Any, payload: Any) -> Dict[str, Any]:
        """The caller the auth route validated (`_kirak_caller`), else a guest (login, register,
        refresh). The header token is not checked again here: a refresh sent with an expired access
        token must not become a 401."""
        from .operations.get_current_user import GUEST_CALLER
        caller = payload.get("_kirak_caller") if isinstance(payload, dict) else None
        return dict(caller) if isinstance(caller, dict) else dict(GUEST_CALLER)

    @property
    def config(self):
        """Lazy-load configuration on first access: non-secrets from manifest, secrets from env."""
        if self._config is None:
            from .config import AuthConfig
            from kirak.core.merged_config import MergedConfig
            from kirak.core.manifest import AuthManifest
            manifest_auth = (
                self.kirak.manifest.auth
                if self.kirak and hasattr(self.kirak, "manifest")
                else AuthManifest()
            )
            self._config = MergedConfig(manifest_auth, AuthConfig())
        return self._config

    def _setup_module(self):
        """Setup auth module with operations and configuration"""
        # The auth model doesn't use models.json, so it uses a default model name
        self.model_name = "auth"
        self.slug = "auth"
        # URL path of the routes; mount_routers() replaces it with routes.auth_prefix from
        # kirak.json when one is set. Links Kirak builds itself (emails, OAuth callbacks) use it.
        self.mount_path = f"/{self.slug}"
        self._default_model = "auth"  # Enable shorthand hook syntax: @kirak.auth.hook("after_login")

        # Validate JWT secret key at startup -- fail fast before any request is served.
        # Read directly from AuthConfig (env) rather than self.config to avoid caching
        # the merged config before self.kirak is wired to the full Kirak facade.
        from .config import AuthConfig as _AuthConfig
        secret = _AuthConfig().jwt_secret_key
        if not secret:
            raise ValueError(
                "KIRAK_AUTH_JWT_SECRET_KEY is not set. "
                "Generate a secure key: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        if len(secret.encode("utf-8")) < 32:
            raise ValueError(
                f"KIRAK_AUTH_JWT_SECRET_KEY must be at least 32 bytes (256 bits); "
                f"current key is {len(secret.encode('utf-8'))} bytes. "
                "Generate a secure key: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        from .utils.api_key import warn_if_secret_unset
        warn_if_secret_unset()
        from kirak.core.crypto import check_keys
        check_keys()

        # Load and validate enabled social providers from manifest.
        # Fails fast at startup if a name is unknown, its package is missing, or its credentials are.
        import os
        from ..core.manifest import find_social_settings
        from .social.credentials import credentials_problem
        from .social.discovery import find_backend, no_redirect_problem
        self._enabled_providers: Dict[str, str] = {}
        manifest_providers: List[str] = []
        if self.kirak and hasattr(self.kirak, "manifest"):
            manifest_providers = getattr(self.kirak.manifest.auth, "social_providers", []) or []
        for name in manifest_providers:
            name = name.strip().lower()
            # Case-insensitive: one social-core backend's name is not lowercase ("matWerk").
            backend = find_backend(name)
            if backend is None:
                raise ValueError(
                    f"Unknown social provider '{name}'. "
                    f"Run `kirak catalog --json` (social_providers) for the names this install accepts."
                )
            backend_path = backend.class_path
            if backend.missing_packages:
                # Some backends import cleanly and fail only at login (google-onetap).
                raise ValueError(
                    f"Social provider '{name}' needs {', '.join(backend.missing_packages)}. "
                    f"{backend.install_hint}"
                )
            try:
                module_path, class_name = backend_path.rsplit(".", 1)
                import importlib as _importlib
                mod = _importlib.import_module(module_path)
                getattr(mod, class_name)
            except ImportError as exc:
                hint = backend.install_hint or "Ensure the required package is installed."
                raise ValueError(
                    f"Social provider '{name}' backend could not be imported: {exc}. {hint}"
                ) from exc
            problem = no_redirect_problem(backend) or credentials_problem(
                backend, find_social_settings(self.kirak.manifest.auth.social, name), os.environ
            )
            if problem:
                raise ValueError(problem)
            self._enabled_providers[name] = backend_path

        self.operations = {
            "_login": _login,
            "_register": _register,
            "_logout": _logout,
            "_change_password": _change_password,
            "_request_reset_password": _request_reset_password,
            "_reset_password": _reset_password,
            "_get_current_user": _get_current_user,
            "_generate_verification_link": _generate_verification_link,
            "_verify_email": _verify_email,
            "_verify_email_page": _verify_email_page,
            "_social_login": _social_operation("_social_login"),
            "_social_callback": _social_operation("_social_callback"),
            "_social_mobile_auth": _social_operation("_social_mobile_auth"),
            "_social_exchange_code": _social_operation("_social_exchange_code"),
            "_request_otp": _request_otp,
            "_verify_otp": _verify_otp,
            "_request_phone_link": _request_phone_link,
            "_verify_phone_link": _verify_phone_link,
            "_request_email_change": _request_email_change,
            "_verify_email_change": _verify_email_change,
            "_request_email_verification_code": _request_email_verification_code,
            "_verify_email_code": _verify_email_code,
            "_refresh_token": _refresh_token,
            "_forgot_password": _forgot_password,
            "_setup_mfa": _setup_mfa,
            "_verify_mfa": _verify_mfa,
            "_disable_mfa": _disable_mfa,
            "_list_mfa_methods": _list_mfa_methods,
            "_remove_mfa_method": _remove_mfa_method,
            "_regenerate_backup_codes": _regenerate_backup_codes,
            "_mfa_challenge": _mfa_challenge,
            "_create_api_key": _create_api_key,
            "_revoke_api_key": _revoke_api_key,
            "_list_api_keys": _list_api_keys,
            "_list_connected_apps": _list_connected_apps,
            "_revoke_connected_app": _revoke_connected_app,
            "_close_account": _close_account,
            "_restore_account": _restore_account,
            "_reopen_account": _reopen_account,
            "_rotate_keys": _rotate_keys,
        }

    async def login(self, params: dict = None):
        """Authenticate user and generate access token"""
        return await self.dispatch(self.model_name, "login", params)

    async def register(self, params: dict = None):
        """Register new user account. Not refused by auth.registration "closed": the route is."""
        from .utils.sign_up import METHOD_PASSWORD
        return await self.dispatch(self.model_name, "register", {**(params or {}), "method": METHOD_PASSWORD})

    async def logout(self, params: dict = None):
        """Logout user and invalidate token"""
        return await self.dispatch(self.model_name, "logout", params)

    async def change_password(self, params: dict = None):
        return await self.dispatch(self.model_name, "change_password", params)

    async def request_reset_password(self, params: dict = None):
        return await self.dispatch(self.model_name, "request_reset_password", params)
    
    async def reset_password(self, params: dict = None):
        return await self.dispatch(self.model_name, "reset_password", params)

    async def verify_email(self, params: dict = None):
        """Mark an address verified with the token of a verification link (before_verify_email /
        after_verify_email hooks fire)."""
        return await self.dispatch(self.model_name, "verify_email", params)

    async def verify_email_page(self, params: dict = None):
        # Bypasses dispatch: the page is an HTML TemplateResponse and changes nothing.
        return await _verify_email_page(self, self.model_name, params)

    async def get_current_user(self, params: dict = None):
        return await self.dispatch(self.model_name, "get_current_user", params)

    async def generate_verification_link(self, params: dict = None):
        return await self.dispatch(self.model_name, "generate_verification_link", params)
    
    async def social_login(self, params: dict = None):
        """Initiate social login flow"""
        return await self.dispatch(self.model_name, "social_login", params)
    
    async def social_callback(self, params: dict = None):
        """Handle social login callback"""
        return await self.dispatch(self.model_name, "social_callback", params)

    async def social_mobile_auth(self, params: dict = None):
        """Handle social login from mobile app"""
        return await self.dispatch(self.model_name, "social_mobile_auth", params)

    async def social_exchange_code(self, params: dict = None):
        """Trade the one-time code from a social sign-in redirect for tokens"""
        return await self.dispatch(self.model_name, "social_exchange_code", params)

    async def request_email_verification_code(self, params: dict = None):
        """Email a code that verifies the signed-in user's address (before_ / after_ hooks fire)."""
        return await self.dispatch(self.model_name, "request_email_verification_code", params)

    async def verify_email_code(self, params: dict = None):
        """Mark the signed-in user's address verified with that code (before_ / after_ hooks fire)."""
        return await self.dispatch(self.model_name, "verify_email_code", params)

    async def issue_code(self, channel: str, destination: str, purpose: str, user_id=None,
                         label: str = None) -> None:
        """Send a one-time code for app code to check with consume_code, such as a step-up before a
        sensitive action. channel: sms or email. purpose: step_up or the app's own app:<name>; a
        code is kept for its destination, purpose and user together. label says what the code
        approves; take it from a fixed table, never from a request. kirak/auth/utils/otp.py."""
        await _issue_code(self, channel, destination, purpose, user_id=user_id, label=label)

    async def consume_code(self, channel: str, destination: str, code: str, purpose: str,
                           user_id=None) -> bool:
        """True once for the right code from issue_code; a wrong code counts against it."""
        return await _consume_code(self, channel, destination, code, purpose, user_id=user_id)

    async def request_otp(self, params: dict = None):
        return await self.dispatch(self.model_name, "request_otp", params)

    async def verify_otp(self, params: dict = None):
        return await self.dispatch(self.model_name, "verify_otp", params)

    async def request_phone_link(self, params: dict = None):
        """Text a code that adds a phone number to the signed-in user's account."""
        return await self.dispatch(self.model_name, "request_phone_link", params)

    async def verify_phone_link(self, params: dict = None):
        """Check that code and store the phone number on the account."""
        return await self.dispatch(self.model_name, "verify_phone_link", params)

    async def request_email_change(self, params: dict = None):
        """Email a link to the new address that changes the signed-in user's email when opened."""
        return await self.dispatch(self.model_name, "request_email_change", params)

    async def verify_email_change(self, params: dict = None):
        # Bypasses dispatch: _verify_email_change returns an HTML Response, as verify_email does.
        return await _verify_email_change(self, self.model_name, params)

    async def refresh_token(self, params: dict = None):
        """Generate new access token using refresh token"""
        return await self.dispatch(self.model_name, "refresh_token", params)

    async def forgot_password(self, params: dict = None):
        # Bypasses dispatch: _forgot_password returns an HTML TemplateResponse, not a dict.
        # Hooks registered under "auth"/"forgot_password" would receive a Response object.
        return await _forgot_password(self, self.model_name, params)

    async def setup_mfa(self, params: dict = None):
        """Generate TOTP secret and backup codes for the current user."""
        return await self.dispatch(self.model_name, "setup_mfa", params)

    async def verify_mfa(self, params: dict = None):
        """Verify a TOTP or backup code (setup confirmation or login step-up)."""
        return await self.dispatch(self.model_name, "verify_mfa", params)

    async def disable_mfa(self, params: dict = None):
        """Disable MFA for the current user (requires valid TOTP or backup code)."""
        return await self.dispatch(self.model_name, "disable_mfa", params)

    async def list_mfa_methods(self, params: dict = None):
        """The current user's confirmed authenticators."""
        return await self.dispatch(self.model_name, "list_mfa_methods", params)

    async def remove_mfa_method(self, params: dict = None):
        """Remove one authenticator (a code is required when it is confirmed)."""
        return await self.dispatch(self.model_name, "remove_mfa_method", params)

    async def regenerate_backup_codes(self, params: dict = None):
        """Replace the current user's backup codes (requires a code)."""
        return await self.dispatch(self.model_name, "regenerate_backup_codes", params)

    async def mfa_challenge(self, params: dict = None):
        """Finish a sign-in that answered MFA_REQUIRED: its mfa_token and an MFA code -> the session."""
        return await self.dispatch(self.model_name, "mfa_challenge", params)

    async def create_api_key(self, params: dict = None):
        """Create an API key for the authenticated user."""
        return await self.dispatch(self.model_name, "create_api_key", params)

    async def revoke_api_key(self, params: dict = None):
        """Revoke an API key by id or key_prefix."""
        return await self.dispatch(self.model_name, "revoke_api_key", params)

    async def list_api_keys(self, params: dict = None):
        """List all API keys for the authenticated user."""
        return await self.dispatch(self.model_name, "list_api_keys", params)

    async def list_connected_apps(self, params: dict = None):
        """The apps the user let connect to the MCP servers with OAuth."""
        return await self.dispatch(self.model_name, "list_connected_apps", params)

    async def revoke_connected_app(self, params: dict = None):
        """End one app's connection: its tokens stop working at once."""
        return await self.dispatch(self.model_name, "revoke_connected_app", params)

    async def close_account(self, params: dict = None):
        """Close an account: no sign-in, every credential ended, data deleted after the window."""
        return await self.dispatch(self.model_name, "close_account", params)

    async def restore_account(self, params: dict = None):
        """Admin or system: reopen an account closed less than its window ago."""
        return await self.dispatch(self.model_name, "restore_account", params)

    async def reopen_account(self, params: dict = None):
        """Reopen an account its user closed, with the reopen_token a sign-in answered with."""
        return await self.dispatch(self.model_name, "reopen_account", params)

    def start_account_purge(self, modules: List[str]) -> None:
        """Start deleting closed accounts whose window is over (nightly)."""
        from .utils.account_purge import start_account_purge
        start_account_purge(self, modules)

    async def stop_account_purge(self) -> None:
        from .utils.account_purge import stop_account_purge
        await stop_account_purge(self)

    async def rotate_keys(self, params: dict = None):
        """Admin or system: re-encrypt every stored secret with the first encryption key."""
        return await self.dispatch(self.model_name, "rotate_keys", params)

    def register_key_rotation(self, modules: List[str]) -> None:
        """Register the rotation's scheduler task (it runs only when rotate_keys is called)."""
        from .utils.key_rotation import register_task
        register_task(self, modules)

    async def stop_key_rotation(self) -> None:
        from .utils.key_rotation import stop
        await stop(self)

    def requires(self, level: str):
        """A FastAPI dependency for your own routes: 401 / 403 unless the caller has `level`
        (Guest, User, Admin or System), else the caller dict.
        Use: caller: dict = Depends(kirak.auth.requires("User"))"""
        from .caller import requires
        return requires(level)

    def register_social_provider(self, name: str, backend_path: str) -> None:
        """Enable a custom social provider not in the built-in catalog.

        name         -- social-core backend name (e.g. "myapp-oauth2")
        backend_path -- dotted import path to the backend class
        """
        name = name.strip().lower()
        if not name:
            raise ValueError("provider name must not be empty")
        if not backend_path or "." not in backend_path:
            raise ValueError(f"backend_path must be a dotted import path, got: {backend_path!r}")
        existing = self._enabled_providers.get(name)
        if existing and existing != backend_path:
            raise ValueError(
                f"Provider '{name}' is already enabled with a different backend "
                f"({existing!r}). Disable it first."
            )
        self._enabled_providers[name] = backend_path

    def router(self) -> Any:
        return get_router(self)