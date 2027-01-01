# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
import asyncio
import json
import logging
import re
import sys
from logging.handlers import RotatingFileHandler
import os
import inspect
from fastapi import APIRouter
from collections import defaultdict
from typing import Any, Dict, List, Callable, Optional
from fastapi import Request
from .context import get_request_context, set_request_context, set_user_context, get_user_context, reset_user_context, with_added_claims
from .exceptions import KirakException, TransactionHookWriteError
from .tenants import forget_memberships
from .utils.db_conn import outside_transaction

MAX_LOG_SIZE_BYTES = 5 * 1024 * 1024  # 5MB
LOG_BACKUP_COUNT = 1

# Both come from kirak.json (hook_timeout_seconds, log_path), applied by Kirak at startup.
# No environment variable overrides them.
DEFAULT_HOOK_TIMEOUT_SECONDS = 5.0
_hook_timeout_seconds: float = DEFAULT_HOOK_TIMEOUT_SECONDS
# Hooks of this kind can refuse their operation: an error or timeout in one is never skipped.
_GATEKEEPER_HOOK_PREFIX = "before_"
_HOOK_TIMEOUT_CODE = "HOOK_TIMEOUT"
_log_dir: Optional[str] = None  # None means "logs" under the working directory
LOG_OUTPUT_FILE = "file"
LOG_OUTPUT_STDOUT = "stdout"
LOG_OUTPUT_BOTH = "both"
_LOG_OUTPUTS = (LOG_OUTPUT_FILE, LOG_OUTPUT_STDOUT, LOG_OUTPUT_BOTH)
_log_output: str = LOG_OUTPUT_FILE  # where the app's log lines go; log_output in kirak.json
_log_format_json: bool = False  # True: JSON lines on stdout; False: text (DEFAULT_LOG_FORMAT)
_log_level: int = logging.DEBUG  # level of every module logger; log_level in kirak.json
# Updated format to include request_id and user_id for correlation
# A stable contract: log tools parse this exact shape with a regex.
# See tests/test_core/test_log_format.py.
DEFAULT_LOG_FORMAT = "%(asctime)s - [%(request_id)s] - %(name)s - %(levelname)s - [user:%(user_id)s] - %(message)s"
DEFAULT_LOG_FILENAME = "kirak.log"
# Kirak's HTTP client logs every request at INFO; at WARNING the app's own lines, not the client's,
# decide the log volume (and a log platform's bill). An app that set a level on one keeps it.
QUIET_LIBRARY_LOGGERS = ("httpx", "httpcore")


class SafeFormatter(logging.Formatter):
    """Custom formatter that provides default values for missing fields

    This prevents KeyError/ValueError when logging outside of request context
    where request_id and user_id might not be available.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Format the log record, adding default values for missing fields

        Args:
            record: The log record to format

        Returns:
            Formatted log string
        """
        # Add default values for fields that might be missing
        if not hasattr(record, 'request_id'):
            record.request_id = '-'
        if not hasattr(record, 'user_id'):
            record.user_id = '-'

        return super().format(record)


# Credentials in a URL query or an Authorization header. A failed provider call puts the whole URL in
# the exception message (some APIs take the token in the query), and Kirak logs that message.
# Only the `?name=` / `&name=` form is matched, so Kirak's own `code=INTERNAL_ERROR` stays readable.
_SECRET_QUERY = re.compile(
    r"([?&](?:access_token|refresh_token|id_token|token|code|client_secret|api_key|appsecret_proof)=)[^&\s'\"]+",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_REDACTED = "[REDACTED]"


def _redact(text: str) -> str:
    text = _SECRET_QUERY.sub(rf"\g<1>{_REDACTED}", text)
    return _BEARER.sub(rf"\g<1>{_REDACTED}", text)


def _payload_shape(payload: Any) -> str:
    """What the hook log says about a payload: its keys, never its values. A payload can hold an OAuth code, a
    state cookie or a connect ticket, names the redaction above does not know."""
    if isinstance(payload, dict):
        return f"keys={sorted(str(key) for key in payload)}"
    if isinstance(payload, (list, tuple)):
        return f"{type(payload).__name__} of {len(payload)}"
    return type(payload).__name__


class _RedactingFilter(logging.Filter):
    """Clean a record's message and traceback before any handler (file, monitoring) sees it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _redact(record.exc_text)
        return True


# Shared across every BaseModule instance so all modules log to one file.
# One RotatingFileHandler instance, not one per module pointed at the same
# path -- independent handlers rotating the same file at different moments
# can race and corrupt it.
_shared_file_handler: Optional[RotatingFileHandler] = None


def configure_log_rotation(max_bytes: int, backup_count: int) -> None:
    """Override log rotation settings before the shared handler is created.

    Must be called before any BaseModule instance is initialized (i.e., before
    connect()). Has no effect if the shared handler was already created.
    """
    global MAX_LOG_SIZE_BYTES, LOG_BACKUP_COUNT, _shared_file_handler
    MAX_LOG_SIZE_BYTES = max_bytes
    LOG_BACKUP_COUNT = backup_count
    _shared_file_handler = None  # force recreation with new settings


def configure_hook_timeout(seconds: float) -> None:
    """Set how long an async hook may run before it is cancelled (hook_timeout_seconds)."""
    global _hook_timeout_seconds
    _hook_timeout_seconds = float(seconds)


def configure_log_path(path: str) -> None:
    """Set the directory of the shared log file (log_path).

    Like configure_log_rotation, this must run before any BaseModule is initialized and
    has no effect on a shared handler that already exists.
    """
    global _log_dir, _shared_file_handler
    _log_dir = path
    _shared_file_handler = None  # force recreation in the new directory


def configure_log_output(output: str) -> None:
    """Set where the app's log lines go: kirak.log ("file"), stdout ("stdout") or both.

    Like configure_log_path, this must run before any BaseModule is initialized.
    """
    global _log_output
    if output not in _LOG_OUTPUTS:
        raise ValueError(f"log_output must be one of {', '.join(_LOG_OUTPUTS)}, not {output!r}")
    _log_output = output


def configure_log_json(enabled: bool) -> None:
    """Switch stdout log lines to JSON (True) or text (False, the default).

    When True, each line is a JSON object with severity, message, logger, request_id and
    user_id -- readable by Cloud Logging and similar structured-log collectors. Has no
    effect on the file handler (kirak.log always uses the text format).

    Like configure_log_output, this must run before any BaseModule is initialized.
    """
    global _log_format_json
    _log_format_json = bool(enabled)


def app_logs_to_stdout() -> bool:
    return _log_output in (LOG_OUTPUT_STDOUT, LOG_OUTPUT_BOTH)


def configure_log_level(name: str) -> None:
    """Set the level every module logger starts at (log_level in kirak.json).

    Like configure_log_path, this must run before any BaseModule is initialized.
    """
    global _log_level
    level = logging.getLevelName(name)
    if not isinstance(level, int):
        raise ValueError(f"log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL, not {name!r}")
    _log_level = level


def _get_shared_file_handler(log_dir: str) -> RotatingFileHandler:
    global _shared_file_handler
    if _shared_file_handler is None:
        path = os.path.join(log_dir, DEFAULT_LOG_FILENAME)
        _shared_file_handler = RotatingFileHandler(
            path, maxBytes=MAX_LOG_SIZE_BYTES, backupCount=LOG_BACKUP_COUNT
        )
        _shared_file_handler.setFormatter(SafeFormatter(DEFAULT_LOG_FORMAT))
        _shared_file_handler.addFilter(_RedactingFilter())
    return _shared_file_handler


class JsonLogFormatter(logging.Formatter):
    """One JSON object per record for structured-log collectors (Cloud Logging, Loki, etc.)."""

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "request_id"):
            record.request_id = "-"
        if not hasattr(record, "user_id"):
            record.user_id = "-"
        message = record.getMessage()
        if record.exc_text:
            message = message + "\n" + record.exc_text
        return json.dumps({
            "severity": record.levelname,
            "message": message,
            "logger": record.name,
            "request_id": record.request_id,
            "user_id": record.user_id,
        })


class StdoutLogHandler(logging.StreamHandler):
    """The app's log lines on stdout: text (DEFAULT_LOG_FORMAT) or JSON per _log_format_json."""

    def __init__(self) -> None:
        super().__init__(sys.stdout)
        if _log_format_json:
            self.setFormatter(JsonLogFormatter())
        else:
            self.setFormatter(SafeFormatter(DEFAULT_LOG_FORMAT))
        self.addFilter(_RedactingFilter())


# Second, independent hook on the same loggers -- 5a's shared file handler
# covers "one file to tail"; this covers "queryable by request_id in
# SQLite." A no-op until kirak.monitoring registers a sink, so it's safe to
# ship unconditionally for users who never enable the module.
_log_sink: Optional[Callable[[logging.LogRecord], None]] = None


def set_log_sink(sink: Optional[Callable[[logging.LogRecord], None]]) -> None:
    global _log_sink
    _log_sink = sink


class _SinkHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.addFilter(_RedactingFilter())

    def emit(self, record: logging.LogRecord) -> None:
        if _log_sink is not None:
            try:
                _log_sink(record)
            except Exception:
                pass  # log capture must never break the app


def _log_handlers() -> List[logging.Handler]:
    """The handlers log_output asks for, plus the monitoring capture."""
    handlers: List[logging.Handler] = []
    # Without the file, no log directory is created: a read-only root filesystem
    # (Kubernetes readOnlyRootFilesystem) must not stop startup.
    if _log_output in (LOG_OUTPUT_FILE, LOG_OUTPUT_BOTH):
        log_dir = _log_dir or os.path.join(os.getcwd(), "logs")
        os.makedirs(log_dir, exist_ok=True)
        handlers.append(_get_shared_file_handler(log_dir))
    if app_logs_to_stdout():
        handlers.append(StdoutLogHandler())
    handlers.append(_SinkHandler())
    return handlers


class _AppLogHandler(logging.Handler):
    """One of Kirak's handlers on the root logger. A module logger adds the request context and
    redaction as logger filters, which never see another logger's records, so here the handler does."""

    def __init__(self, target: logging.Handler) -> None:
        super().__init__()
        self._target = target
        from ..middleware.logging_filter import RedactionFilter, RequestContextFilter
        self.addFilter(RequestContextFilter())
        self.addFilter(RedactionFilter())

    def emit(self, record: logging.LogRecord) -> None:
        self._target.handle(record)


def configure_app_logger() -> None:
    """Send the app's own loggers to where Kirak's modules log (log_output, log_format, log_level).

    They reach the root logger, which has no handler under uvicorn. A root logger the developer set
    up themselves is left as it is. Run after the other configure_* calls; calling it again replaces
    the handlers it added.
    """
    root = logging.getLogger()
    for handler in [h for h in root.handlers if isinstance(h, _AppLogHandler)]:
        root.removeHandler(handler)
    if root.handlers:
        return
    root.setLevel(_log_level)
    for target in _log_handlers():
        root.addHandler(_AppLogHandler(target))
    for name in QUIET_LIBRARY_LOGGERS:
        library = logging.getLogger(name)
        if library.level == logging.NOTSET:
            library.setLevel(logging.WARNING)


class HookBuilder:
    """Builder for fluent hook registration.

    Enables elegant syntax like:
        @kirak.on("users").hook("after_create")
        @kirak.auth.on().hook("after_login")
    """

    def __init__(self, module: 'BaseModule', model_name: str):
        """Initialize hook builder.

        Args:
            module: The parent BaseModule instance
            model_name: The model name for hook registration
        """
        self.module = module
        self.model_name = model_name

    def hook(self, hook_type: str):
        """Complete the fluent chain and register the hook.

        Args:
            hook_type: Hook type (e.g., "after_create", "before_login")

        Returns:
            Decorator function. Use it with `@` syntax, or call it directly
            (`kirak.on("users").hook("after_create")(handler)`) for programmatic
            registration -- both append to the same hook list.

        Example:
            @kirak.on("users").hook("after_create")
            async def my_hook(result):
                return result
        """
        def decorator(func: Callable) -> Callable:
            self.module.hooks[self.model_name][hook_type].append(func)
            self.module.logger.debug(
                f"Hook registered via builder: model={self.model_name}, "
                f"hook_type={hook_type}, func={func.__name__}"
            )
            return func
        return decorator

class BaseModule:
    # The Kirak instance's membership lookup (core/tenants.py), set when the module is linked to
    # it; None for a module built on its own, which then gives no caller any tenant.
    tenant_lookup: Optional[Any] = None

    def __init__(self, db_pool=None, models=None, auth=None, slug: str = "base", log_level: Optional[int] = None, auth_dependency: Optional[Callable] = None):
        self.operations = {}
        self.models = models
        self.db = db_pool
        self.auth = auth
        self.slug = slug.strip("/")
        self._auth_dependency = auth_dependency or self._default_auth_dependency
        self.hooks: Dict[str, Dict[str, List[Callable]]] = defaultdict(lambda: defaultdict(list))
        self._hook_classes: List[type] = []
        self._default_model: Optional[str] = None  # Set by single-purpose modules (Auth, Payments, etc.)

        # Call _setup_module FIRST so subclasses can set self.slug before the logger is created.
        # This makes _setup_module the single place a module declares its identity -- no need to
        # pass slug to super().__init__() as well.
        self._setup_module()

        # Create the logger using the final self.slug (possibly updated by _setup_module).
        self._logger = logging.getLogger(self.slug)
        self._logger.setLevel(_log_level if log_level is None else log_level)
        # Prevent log propagation to the root logger
        self._logger.propagate = False
        # Clear existing handlers to avoid duplicates
        self._logger.handlers.clear()

        # Import RequestContextFilter for correlation ID support
        try:
            from ..middleware.logging_filter import RequestContextFilter, RedactionFilter
            self._logger.addFilter(RequestContextFilter())
            self._logger.addFilter(RedactionFilter())
        except ImportError:
            # If middleware not available, continue without filter
            pass

        for handler in _log_handlers():
            self._logger.addHandler(handler)
        self._logger.debug("Module '%s' initialized", self.slug)

    def _setup_module(self):
        """Override in subclasses for module-specific initialization"""
        pass

    def after_mount(self, app) -> None:
        """Called after this module's router is included in app. Override for side effects."""
        pass

    def body_size_limits(self) -> Dict[str, int]:
        """Request body limits in bytes for this module's routes that take more than the
        default 10 MB, keyed by path within the module ("/upload/file"). Override for uploads."""
        return {}

    def provider_sets(self) -> list:
        """ProviderSets to validate at startup. Override in modules with swappable providers."""
        return []

    def validate_startup(self) -> None:
        """Called at startup, outside the router-mount error handling, so a raised
        ConfigurationError stops the app. Override to reject an invalid setup."""
        return None

    # Account close (auth.close_account) calls these on every enabled module, as the system.

    async def check_account_close(self, user_id: Any) -> None:
        """Raise a KirakException when the account cannot be closed yet; nothing has changed
        then. Override in a module whose data blocks a close."""
        return None

    async def account_closed(self, user_id: Any) -> None:
        """The account was just closed. Override to end what must not outlive the close."""
        return None

    async def purge_account(self, user_id: Any) -> None:
        """Delete the user's data in this module. Runs again when a run fails, so it must be
        safe to repeat."""
        return None

    @staticmethod
    async def _default_auth_dependency(model_name: str, request) -> Dict:
        """Default auth dependency that returns a guest user

        This is used when no auth_dependency is provided during initialization.
        It allows modules to work without authentication, returning a guest role.

        Args:
            model_name: The model being accessed
            request: The request object

        Returns:
            Dict with guest user context
        """
        return {
            "role": "guest",
            "token": None,
            "status_code": 200,
            "data": {"user_id": None}
        }

    @property
    def log_level(self) -> int:
        return self._logger.level

    @log_level.setter
    def log_level(self, level: int) -> None:
        self._logger.setLevel(level)
        self._logger.info("Log level changed to %s", logging.getLevelName(level))

    @property
    def logger(self) -> logging.Logger:
        return self._logger


    def on(self, model_name: Optional[str] = None) -> HookBuilder:
        """Start fluent chain for hook registration.

        For multi-model modules (CRUD):
            @kirak.on("users").hook("after_create")

        For single-purpose modules (Auth, Payments, etc.):
            @kirak.auth.on().hook("after_login")
            # OR use shorthand:
            @kirak.auth.hook("after_login")

        Args:
            model_name: Model name to register hooks on. If None, uses _default_model.

        Returns:
            HookBuilder for method chaining

        Raises:
            ValueError: If model_name is None and module has no default model
        """
        if model_name is None:
            if self._default_model is None:
                raise ValueError(
                    f"Module '{self.slug}' requires explicit model name. "
                    f"Use: @kirak.on('model_name').hook('hook_type')"
                )
            model_name = self._default_model

        return HookBuilder(self, model_name)

    def hook(self, hook_type: str):
        """Convenience method for single-purpose modules with default model.

        This delegates to .on().hook() using the module's default model.
        Only works for single-purpose modules (Auth, Payments, AI, etc.)
        that have set _default_model.

        For multi-model modules (CRUD), use explicit syntax:
            @kirak.on("users").hook("after_create")

        For single-purpose modules, both work:
            @kirak.auth.hook("after_login")          # Shorthand
            @kirak.auth.on().hook("after_login")     # Explicit

        Args:
            hook_type: Hook type (e.g., "after_login", "after_create")

        Returns:
            Decorator function

        Raises:
            ValueError: If called on multi-model module without explicit model_name
        """
        if self._default_model is None:
            raise ValueError(
                f"Module '{self.slug}' is multi-model and requires explicit model name.\n"
                f"Use: @kirak.on('model_name').hook('{hook_type}')\n"
                f"Example: @kirak.on('users').hook('{hook_type}')"
            )

        return self.on(self._default_model).hook(hook_type)

    def register_hook_class(self, hook_class: type) -> None:
        if not hasattr(hook_class, 'register'):
            raise ValueError(f"Hook class {hook_class.__name__} must have a 'register' method")
        
        self._hook_classes.append(hook_class)
        hook_class.register(self)
        self.logger.debug(f"Hook class registered: {hook_class.__name__}")


    def register_hook_classes(self, *hook_classes: type) -> None:
        for hook_class in hook_classes:
            self.register_hook_class(hook_class)


    async def run_hooks(self, model_name: str, hook_type: str, payload: Any, current_user: Any, propagate_errors: bool = False) -> Any:
        """Run all registered hooks for a given model and hook type.

        Mutation contract:
        - Each hook receives the current payload and may return a modified copy.
        - If a hook returns a non-None value it replaces payload for subsequent hooks.
        - If a hook returns None the payload is passed through unchanged.
        - before_* hooks are gatekeepers, as is any hook run with propagate_errors=True:
          an async one that raises stops the chain, and one that times out raises
          504 HOOK_TIMEOUT. Other async hooks are logged and skipped on either.
        - Sync hooks are blocking: an exception propagates immediately and stops
          the entire hook chain.
        """
        propagate_errors = propagate_errors or hook_type.startswith(_GATEKEEPER_HOOK_PREFIX)
        hooks = self.hooks.get(model_name, {}).get(hook_type, [])
        if not hooks:
            self.logger.debug(f"No hooks found for model={model_name}, hook_type={hook_type}")
            return payload

        self.logger.debug(f"Running {len(hooks)} hooks for model={model_name}, hook_type={hook_type}")

        for hook in hooks:
            self.logger.debug(f"Executing hook={hook.__name__} with payload {_payload_shape(payload)}")
            with outside_transaction(hook.__name__):
                payload = await self._run_hook(hook, payload, propagate_errors)

        return payload

    async def _run_hook(self, hook: Callable, payload: Any, propagate_errors: bool) -> Any:
        """One hook of run_hooks: the payload it returns, or the one it was given."""
        if inspect.iscoroutinefunction(hook):
            try:
                _timeout = _hook_timeout_seconds
                result = await asyncio.wait_for(hook(payload), timeout=_timeout)
                if result is not None:
                    self.logger.debug(f"Hook {hook.__name__} returned new payload {_payload_shape(result)}")
                    return result
                self.logger.debug(f"Hook {hook.__name__} did not modify payload")
            except asyncio.TimeoutError:
                outcome = "refusing the operation" if propagate_errors else "skipping"
                self.logger.error(
                    f"Hook {hook.__name__} timed out after {_timeout}s -- {outcome}. "
                    f"Increase hook_timeout_seconds in kirak.json."
                )
                if propagate_errors:
                    # A gatekeeper that could not decide fails closed.
                    raise KirakException(
                        f"Hook '{hook.__name__}' timed out after {_timeout}s",
                        code=_HOOK_TIMEOUT_CODE, status_code=504, details={"hook": hook.__name__},
                    ) from None
            except TransactionHookWriteError:
                # A mistake in the app's code, not a failed side effect: always surface it.
                raise
            except Exception as e:
                if propagate_errors:
                    raise
                self.logger.error(f"Unexpected error in async hook {hook.__name__}: {e.__class__.__name__}")
            return payload
        result = hook(payload)
        if result is not None:
            self.logger.debug(f"Hook {hook.__name__} returned new payload {_payload_shape(result)}")
            return result
        self.logger.debug(f"Hook {hook.__name__} did not modify payload")
        return payload

    async def process_request(self, request: Any) -> Dict:
        """Process request query parameters with robust type coercion

        Safely converts string query parameters to appropriate Python types:
        - "true"/"false" -> bool
        - "123" -> int
        - "3.14" -> float
        - Everything else -> str

        Args:
            request: The FastAPI Request object

        Returns:
            Dictionary of processed query parameters with coerced types
        """
        processed_params = {}

        if not isinstance(request, Request):
            return processed_params

        for key, value in request.query_params.items():
            processed_params[key] = self._coerce_query_param(value)

        return processed_params

    def _coerce_query_param(self, value: Any) -> Any:
        """Safely coerce a single query parameter to appropriate type

        Args:
            value: Query parameter value (typically string)

        Returns:
            Coerced value (bool, int, float, or str)
        """
        # Handle non-string values (e.g., from parsed JSON)
        if not isinstance(value, str):
            return value

        # Empty string
        if not value:
            return value

        # Boolean - match common boolean representations
        value_lower = value.lower()
        if value_lower in ('true', '1', 'yes', 'on'):
            return True
        if value_lower in ('false', '0', 'no', 'off', ''):
            return False

        # Integer - use try/except for proper validation
        try:
            # This handles negative numbers correctly
            return int(value)
        except ValueError:
            pass

        # Float - use try/except for proper validation
        try:
            # This rejects invalid inputs like "3.14.15"
            return float(value)
        except ValueError:
            pass

        # String (default)
        return value
    
    async def execute_query(self, query: str, params: Optional[tuple] = None, fetch: str = "all") -> Any:
        """Execute a raw SQL query using this module's database connection.

        Args:
            query: SQL query string (use dialect placeholders)
            params: Query parameters as tuple
            fetch: "all", "one", "many", or None (for INSERT/UPDATE/DELETE)

        Returns:
            Query results based on fetch mode, or None for non-SELECT queries
        """
        if self.db is None:
            raise RuntimeError("Database not connected")

        async with self.db.acquire() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute(query, params or ())

                if fetch == "all":
                    return await cursor.fetchall()
                elif fetch == "one":
                    return await cursor.fetchone()
                elif fetch == "many":
                    return await cursor.fetchmany()
                else:
                    return None

    def _check_params(self, operation: str, payload: Any) -> None:
        """The caller's params against the operation's catalog spec (OPS-VAL), before any hook:
        a hook may still add keys of its own."""
        from kirak.catalog.assemble import find_operation
        from kirak.core.param_check import check_params

        module = getattr(self, "slug", None)
        spec = find_operation(f"{module}.{operation}") if module else None
        if spec is not None:
            check_params(module, spec, payload)

    async def _request_caller(self, auth_dependency: Callable, model_name: Any, request: Any, payload: Any) -> Dict[str, Any]:
        """Who a call made during a request runs as, and what its hooks see: the request's caller."""
        return await auth_dependency(model_name, request)

    async def dispatch(self, model_name=None, operation=None, payload: Any = None) -> Any:
        from kirak.auth.operations.get_current_user import get_auth_dependency

        auth_dependency = get_auth_dependency(self.auth)
        request = get_request_context()

        # Script mode: system user bypasses auth dependency regardless of request context.
        # Also triggers when there's no HTTP request and a user context was pre-set.
        # "system" is not a JWT-derivable role, so it is safe to trust unconditionally.
        preset = get_user_context()
        if preset is not None and (request is None or preset.get("role") == "system"):
            current_user = await self._with_memberships(preset, model_name)
            payload = await self.process_request(payload) if isinstance(payload, Request) else payload
            self._check_params(operation, payload)
            # A caller's identity stays visible to hooks, as over HTTP; system never leaks into them.
            hook_user = None if current_user.get("role") == "system" else current_user
            ctx_token = set_user_context(hook_user)
            try:
                payload = await self._run_operation(model_name, operation, payload, current_user)
                await self._forget_memberships_after(model_name, operation)
                result = await self.run_hooks(model_name, "after_"+operation, payload, current_user)
            finally:
                reset_user_context(ctx_token)
            return result

        current_user = await self._request_caller(auth_dependency, model_name, request, payload)

        if 'data' in current_user:
            current_user = current_user['data']
        # Claims the code added for this same caller (user_context({**caller, "team_id": ...})).
        current_user = with_added_claims(current_user, preset)
        # After the claims: only the lookup decides a caller's tenants.
        current_user = await self._with_memberships(current_user, model_name)

        set_user_context(current_user)

        payload = await self.process_request(payload) if isinstance(payload, Request) else payload
        self._check_params(operation, payload)

        payload = await self._run_operation(model_name, operation, payload, current_user)
        await self._forget_memberships_after(model_name, operation)
        result = await self.run_hooks(model_name, "after_"+operation, payload, current_user)
        return result

    async def _with_memberships(self, caller: Dict[str, Any], model_name: Any) -> Dict[str, Any]:
        """The caller with its tenant memberships, in an app with tenant models. Any list code put
        on the caller (user_context) is replaced, and a caller without a user_id has none: code
        cannot widen anyone's tenants; as_system() stays the one override."""
        lookup = self.tenant_lookup
        if lookup is None or not lookup.enabled or caller.get("role") == "system":
            return caller
        if not lookup.applies_to(caller):
            return {key: value for key, value in caller.items() if key != "tenant_memberships"}
        return {**caller, "tenant_memberships": await lookup.memberships(caller, model_name)}

    async def _forget_memberships_after(self, model_name: Any, operation: str) -> None:
        """A write that can change someone's memberships clears the request's cached lists."""
        lookup = self.tenant_lookup
        if lookup is not None and lookup.watches(model_name, operation):
            await forget_memberships()

    async def _run_operation(self, model_name, operation: str, payload: Any, current_user: Any) -> Any:
        """The before-hooks, then the operation. For a write, the fields the hooks set pass the
        caller's write rules (kirak.core.hook_fields); they are still validated like any field."""
        from kirak.core.hook_fields import WRITE_OPERATIONS, hook_written, snapshot, with_data, written_fields

        if operation in WRITE_OPERATIONS:
            payload = with_data(payload)
        before = snapshot(payload) if operation in WRITE_OPERATIONS else None
        payload = await self.run_hooks(model_name, "before_"+operation, payload, current_user)
        with hook_written(written_fields(before, payload) if before is not None else frozenset()):
            return await self.operations["_" + operation](self, model_name, payload, current_user)

