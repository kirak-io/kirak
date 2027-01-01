# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak - Unified facade providing single-point access to all Kirak modules.

This is the main entry point for the Kirak runtime, implementing the Unified
Instance Pattern where one class coordinates all modules.
"""

import functools
import inspect
import json
import logging
import threading
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from contextlib import asynccontextmanager, contextmanager
from fastapi import FastAPI
from .core.utils.route_parameters import build_params
from .core import module_registry

logger = logging.getLogger(__name__)

_MAX_REPORTED_FIELDS = 20
TYPES_PATH = "/types.ts"


def _load_early_manifest() -> Any:
    """kirak.json, read before FastAPI(...) is created: the API's title and version, CORS
    and openapi.enabled are needed at construction. None without a kirak.json (Kirak itself
    then refuses to start)."""
    from .core.manifest import load_manifest as _load_manifest_early
    try:
        return _load_manifest_early()
    except FileNotFoundError:
        return None


def _max_body_bytes(manifest: Any) -> int:
    """BodySizeLimitMiddleware's limit: kirak.json max_body_mb, 10 MB without a kirak.json."""
    from .middleware.body_size import MAX_BODY_MB
    return (manifest.max_body_mb if manifest is not None else MAX_BODY_MB) * 1024 * 1024


def _hsts_enabled(manifest: Any) -> bool:
    """SecurityHeadersMiddleware's HSTS switch: kirak.json hsts, off without a kirak.json."""
    return manifest is not None and manifest.hsts


def _app_identity(manifest: Any) -> Dict[str, Any]:
    """FastAPI's title, description and version, from kirak.json."""
    from .core.manifest import KirakManifest
    m = manifest if manifest is not None else KirakManifest()
    return {"title": m.title, "description": m.description, "version": m.version}


# Settings the app factories take only from kirak.json, with the key that holds each.
_KIRAK_JSON_SETTINGS = {
    "title": "title",
    "description": "description",
    "version": "version",
    "enable_cors": "cors.enabled",
    "cors_origins": "cors.origins",
    "modules": "modules",
    "kirak_prefix": "routes.crud_prefix",
    "auth_prefix": "routes.auth_prefix",
    "module_prefixes": "routes.module_prefixes",
}


def _reject_settings(factory: str, kwargs: Dict[str, Any]) -> None:
    """Extra arguments go to FastAPI(), which would take title= and silently ignore the
    rest, so a setting passed as an argument fails here and names its kirak.json key."""
    passed = [name for name in kwargs if name in _KIRAK_JSON_SETTINGS]
    if not passed:
        return
    keys = ", ".join(f"{name} -> {_KIRAK_JSON_SETTINGS[name]}" for name in passed)
    raise TypeError(f"{factory}() does not take settings; set them in kirak.json ({keys})")


def _doc_urls(manifest: Any) -> Dict[str, Any]:
    """FastAPI's own doc pages are off: GET /docs is Kirak's agent document (kirak/docs), and
    Swagger UI and ReDoc are not served. openapi.json stays unless kirak.json turns it off."""
    urls: Dict[str, Any] = {"docs_url": None, "redoc_url": None}
    if manifest is not None and not manifest.openapi.enabled:
        urls["openapi_url"] = None
    return urls


def _apply_cors(
    app: FastAPI,
    manifest: Any = None,
    manifest_driven: bool = False,
    enable_cors: bool = False,
    cors_origins: Optional[List[str]] = None,
    cors_origin_regex: Optional[str] = None,
) -> None:
    """Apply CORS middleware: from kirak.json when the app has one (manifest_driven), from the
    explicit parameters otherwise."""
    if manifest_driven:
        if manifest is not None:
            _cors_cfg = manifest.cors
            if _cors_cfg.enabled:
                from fastapi.middleware.cors import CORSMiddleware
                _origins = list(_cors_cfg.origins)
                _regex = _cors_cfg.allow_origin_regex
                if not _origins and not _regex:
                    logger.warning(
                        "[CORS] cors.enabled=true in kirak.json but cors.origins is empty "
                        "and no allow_origin_regex is set."
                    )
                app.add_middleware(
                    CORSMiddleware,
                    allow_origins=_origins,
                    allow_origin_regex=_regex,
                    allow_credentials=_cors_cfg.allow_credentials,
                    allow_methods=_cors_cfg.allow_methods,
                    allow_headers=_cors_cfg.allow_headers,
                )
                logger.info("CORS middleware added with origins: %s regex: %s", _origins, _regex)
    elif enable_cors:
        from fastapi.middleware.cors import CORSMiddleware
        _origins = cors_origins or []
        if not _origins and not cors_origin_regex:
            logger.warning(
                "[CORS] No cors_origins configured -- CORS is enabled but no origins are allowed."
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=_origins,
            allow_origin_regex=cors_origin_regex,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        )
        logger.info("CORS middleware added with origins: %s regex: %s", _origins, cors_origin_regex)


def _register_exception_handlers(app: FastAPI) -> None:
    """Render every failure as the canonical Kirak error envelope."""
    from fastapi import Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from .core.exceptions import KirakException
    from .core.error_response import create_error_response

    def _envelope(status_code: int, error: str, message: str) -> dict:
        return {
            "statusCode": status_code,
            "status": "error",
            "error": error,
            "message": message,
            "data": None,
        }

    @app.exception_handler(KirakException)
    async def _kirak(request: Request, exc: KirakException):
        return JSONResponse(status_code=exc.status_code, content=create_error_response(exc))

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        detail = exc.detail
        message = detail if isinstance(detail, str) else (
            detail.get("message") if isinstance(detail, dict) else "HTTP error"
        )
        code = {401: "AUTHENTICATION_ERROR", 403: "PERMISSION_DENIED",
                404: "NOT_FOUND", 400: "VALIDATION_ERROR",
                413: "PAYLOAD_TOO_LARGE", 422: "VALIDATION_ERROR",
                429: "RATE_LIMIT_EXCEEDED"}.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse(status_code=exc.status_code, content=_envelope(exc.status_code, code, message),
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        if any(err["type"] == "json_invalid" for err in errors):
            return JSONResponse(status_code=400,
                                content=_envelope(400, "INVALID_JSON", "Request body must be valid JSON"))
        count = len(errors)
        noun = "field" if count == 1 else "fields"
        body = _envelope(400, "VALIDATION_ERROR", f"Request validation failed: {count} invalid {noun}")
        # Pydantic's `input` and `ctx` are left out: the input can be a password.
        body["details"] = {"fields": [
            {"field": ".".join(str(part) for part in err["loc"][1:]) or "body",
             "code": err["type"], "message": err["msg"]}
            for err in errors[:_MAX_REPORTED_FIELDS]
        ]}
        return JSONResponse(status_code=400, content=body)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logger.error("Unhandled exception", exc_info=True)
        return JSONResponse(status_code=500, content=_envelope(500, "INTERNAL_ERROR", "An internal error occurred"))


def create_app(
    title: str = "Kirak API",
    description: str = "API built with Kirak Runtime",
    version: str = "1.0.0",
    models_path: Optional[str] = None,
    enable_cors: bool = False,
    cors_origins: Optional[List[str]] = None,
    **kwargs
) -> FastAPI:
    """
    Create a FastAPI application pre-configured with Kirak middleware.

    This is the RECOMMENDED way to create a Kirak application. It ensures all
    required middleware is added at the correct time in the application lifecycle.

    Args:
        title: API title (default: "Kirak API")
        description: API description (default: "API built with Kirak Runtime")
        version: API version (default: "1.0.0")
        enable_cors: Enable CORS middleware (default: False)
        cors_origins: List of allowed origins for CORS (default: [] -- no origins allowed)
        **kwargs: Additional FastAPI constructor arguments

    Returns:
        FastAPI application with Kirak middleware pre-configured

    Example:
        from contextlib import asynccontextmanager
        from kirak import create_app, Kirak

        # Global kirak instance
        kirak_instance = None

        @asynccontextmanager
        async def lifespan(app):
            global kirak_instance

            # Startup
            kirak_instance = Kirak(
                app=app,
                models_path="./models/models.json",
                enable_middleware=False  # Already added by create_app
            )
            await kirak_instance.connect()  # Kirak manages pool internally
            kirak_instance.mount_routers()

            yield  # Application runs

            # Shutdown
            await kirak_instance.disconnect()

        # Create app with Kirak middleware built-in
        app = create_app(title="My API", enable_cors=True, lifespan=lifespan)
    """
    from .middleware import (BodySizeLimitMiddleware, OriginValidationMiddleware,
                              RequestContextMiddleware, SecurityHeadersMiddleware)
    from .monitoring.middleware import MonitoringMiddleware

    # Create FastAPI app
    _manifest = _load_early_manifest() if models_path else None
    app = FastAPI(**{"title": title, "description": description, "version": version,
                     **_doc_urls(_manifest), **kwargs})

    # Add Kirak core middleware (required for request tracking).
    # Registration order matters: Starlette's add_middleware() prepends, so
    # the middleware added LAST ends up OUTERMOST. MonitoringMiddleware must
    # be added FIRST (innermost) so RequestContextMiddleware -- which sets
    # request_id before call_next() and clears it in a finally block after --
    # fully wraps it. If MonitoringMiddleware were outermost, its post-
    # call_next() read of get_request_id() would run after
    # RequestContextMiddleware's own cleanup already cleared the context,
    # silently storing every captured record with request_id=None.
    # The body-size limit is added first (innermost of these), so its 413 also gets the
    # security headers and request id.
    # OriginValidationMiddleware is just inside SecurityHeadersMiddleware so its 403s also
    # carry security headers; it sits outside RequestContextMiddleware so rejected requests
    # do not set up a request context.
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=_max_body_bytes(_manifest))
    app.add_middleware(MonitoringMiddleware)  # no-op until 'monitoring' is enabled
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(OriginValidationMiddleware, manifest=_manifest)
    app.add_middleware(SecurityHeadersMiddleware, hsts=_hsts_enabled(_manifest))
    logger.info("RequestContextMiddleware added to application")

    _apply_cors(app, _manifest, bool(models_path), enable_cors=enable_cors, cors_origins=cors_origins)
    _register_exception_handlers(app)
    logger.info(f"Kirak application '{title}' created successfully")
    return app


def enabled_modules(kirak: "Kirak") -> List[str]:
    """The modules kirak.json enables. Raises ValueError when one is unknown or not installed."""
    modules = [m.lower().strip() for m in kirak.manifest.modules]
    module_registry.load_builtin_modules()
    registered = set(Kirak._module_registry.keys())
    invalid = sorted(m for m in set(modules) if m not in registered or not Kirak.module_installed(m))
    if invalid:
        raise ValueError("kirak.json 'modules' lists modules that cannot be enabled:\n"
                         + "\n".join(f"- {Kirak.module_problem(name)}" for name in invalid))
    return modules


def create_kirak_app(
    models_path: str,
    middlewares: Optional[List[tuple]] = None,
    on_startup: Optional[Any] = None,
    on_shutdown: Optional[Any] = None,
    on_kirak_ready: Optional[Any] = None,
    **kwargs
) -> FastAPI:
    """
    All-in-one factory that creates a FastAPI app with Kirak pre-configured.

    This is the SIMPLEST way to create a Kirak application. It handles database
    connection, router mounting, and lifecycle management automatically. Every setting
    (title, version, CORS, modules, URL prefixes, ...) is read from kirak.json in the
    project root: the directory the app is started from, next to main.py.

    Args:
        models_path: Path to models.json configuration file (required)
        middlewares: List of (MiddlewareClass, options_dict) tuples to add
        on_startup: Async callback(app) called BEFORE Kirak initialization.
                    Use for external services (Redis, etc.) that don't need Kirak.
        on_shutdown: Async callback(app) called AFTER Kirak shutdown
        on_kirak_ready: Async callback(kirak) called AFTER Kirak is initialized but
                       BEFORE routers are mounted. Use this to register hooks or
                       any customization that needs to be in place before routers are built.
                       Where Kirak is built when the app is imported (Cloudflare Workers,
                       kirak.core.runtime.build_at_import) it runs then, so it must be a
                       plain function that does no I/O.
        **kwargs: Additional FastAPI constructor arguments

    Returns:
        Fully configured FastAPI app with Kirak initialized

    Example:
        # Minimal usage
        app = create_kirak_app(models_path="./models/models.json")

        # Production setup with custom services
        async def my_startup(app):
            redis = await init_redis()
            app.state.redis = redis

        app = create_kirak_app(
            models_path="./models/models.json",
            on_startup=my_startup,
            middlewares=[(GZipMiddleware, {"minimum_size": 1000})]
        )

        # Access Kirak in routes
        @app.get("/users")
        async def get_users():
            kirak = app.get_kirak()  # Helper method
            return await kirak.fetch("users", {})
    """
    import inspect
    from .middleware import RequestContextMiddleware
    from .monitoring.middleware import MonitoringMiddleware

    _reject_settings("create_kirak_app", kwargs)

    def build(app: FastAPI) -> Tuple["Kirak", List[str]]:
        """Kirak on a database driver that is not connected yet: no I/O, no randomness."""
        logger.info("Initializing Kirak framework...")
        kirak = Kirak(
            app=app,
            models_path=models_path,
            enable_middleware=False  # Already added below
        )
        kirak.prepare()

        modules = enabled_modules(kirak)
        if modules:
            logger.info("Modules from kirak.json: %s", modules)

        # Store Kirak in app.state for access (before on_kirak_ready so it's available)
        app.state.kirak = kirak
        app.state.enabled_modules = modules
        # Also on the Kirak facade: modules without access to `app` (MonitoringModule.start())
        kirak.enabled_modules = modules
        return kirak, modules

    def mount(kirak: "Kirak", modules: List[str]) -> None:
        # URL prefixes from kirak.json "routes"
        kirak.mount_routers(modules=modules)
        enabled_modules = ', '.join(modules) if modules else 'core only'
        logger.info(f"Kirak routers mounted (enabled modules: {enabled_modules})")

    async def start(kirak: "Kirak", modules: List[str]) -> None:
        # Closed accounts are purged nightly: a scheduler cron (registered before the worker
        # starts), or a loop when the scheduler is not enabled
        kirak.auth.start_account_purge(modules)
        kirak.auth.register_key_rotation(modules)

        # Start scheduler worker if enabled (after routers so tasks can be registered in on_kirak_ready)
        if 'scheduler' in modules:
            await kirak.scheduler.start()
            logger.info("Scheduler worker started")

        # Start monitoring module if enabled
        if 'monitoring' in modules:
            await kirak.monitoring.start()
            logger.info("Monitoring module started")

        # Start the MCP servers (a mounted sub-app's own lifespan never runs)
        if 'mcp' in modules:
            await kirak.mcp.start()

        logger.info("Kirak framework ready!")

    async def run_callback(callback: Any, arg: Any) -> None:
        if inspect.iscoroutinefunction(callback):
            await callback(arg)
        else:
            callback(arg)

    # Set at the end of this function when Kirak is built at import: (kirak, modules) and the
    # range of app.router.routes the build added.
    built: Dict[str, Any] = {}

    # Internal lifespan that orchestrates everything
    @asynccontextmanager
    async def internal_lifespan(app: FastAPI):
        # ========== STARTUP ==========

        # 1. Custom startup logic FIRST (if provided)
        if on_startup:
            logger.info("Running custom startup callback...")
            await run_callback(on_startup, app)

        if built:
            # Built at import: the routes main.py added after create_kirak_app() go back in
            # front of Kirak's, where they are when Kirak mounts in the lifespan. Once: a host
            # may run the lifespan again after a failed startup (a Worker does).
            kirak, modules = built["kirak"], built["modules"]
            if "routes" in built:
                _move_routes_after(app, built.pop("routes"))
            try:
                await kirak.connect()
                logger.info("Kirak connected to database")
                await start(kirak, modules)
            except Exception:
                await kirak._close_connection()
                raise
        else:
            # 2. Initialize Kirak, 3. connect, 4. on_kirak_ready, 5. mount the routers
            kirak, modules = build(app)
            await kirak.connect()
            logger.info("Kirak connected to database")
            if on_kirak_ready:
                logger.info("Running on_kirak_ready callback...")
                await run_callback(on_kirak_ready, kirak)
            mount(kirak, modules)
            # 6. Start what runs: the account purge, scheduler, monitoring, MCP
            await start(kirak, modules)

        try:
            yield  # ========== APP RUNS ==========
        finally:  # also when the body raises: a script run inside the lifespan
            # ========== SHUTDOWN ==========

            # 0. Stop scheduler gracefully before disconnecting DB
            if 'scheduler' in modules:
                await kirak.scheduler.stop()
                logger.info("Scheduler worker stopped")

            # 0b. Stop monitoring AFTER scheduler -- so no in-flight retention-cron
            # job (registered on the scheduler) can fire against an already-closed
            # monitoring connection
            if 'monitoring' in modules:
                await kirak.monitoring.stop()
                logger.info("Monitoring module stopped")

            await kirak.auth.stop_account_purge()
            await kirak.auth.stop_key_rotation()

            # 0b2. Stop the MCP servers before the database they call goes away
            if 'mcp' in modules:
                await kirak.mcp.stop()

            # 0c. Close storage clients that hold connections (Azure's aiohttp session)
            if 'storage' in modules:
                await kirak.storage.close()

            # 1. Close Redis auth client if it was opened
            try:
                from .auth.utils.redis_client import close_redis_client
                await close_redis_client()
            except Exception:
                pass

            # 2. Disconnect Kirak
            logger.info("Shutting down Kirak...")
            await kirak.disconnect()

            # 3. Custom shutdown logic LAST (if provided)
            if on_shutdown:
                logger.info("Running custom shutdown callback...")
                if inspect.iscoroutinefunction(on_shutdown):
                    await on_shutdown(app)
                else:
                    on_shutdown(app)

            logger.info("Kirak shutdown complete")

    # Create FastAPI app with internal lifespan
    _manifest = _load_early_manifest()
    app = FastAPI(**{**_app_identity(_manifest), "lifespan": internal_lifespan,
                     **_doc_urls(_manifest), **kwargs})

    # Add core middleware (required for request tracking). Order matters --
    # see the matching comment in create_app(): MonitoringMiddleware must be
    # added first (innermost) so RequestContextMiddleware fully wraps it,
    # or every captured record silently gets request_id=None.
    from .middleware import BodySizeLimitMiddleware, OriginValidationMiddleware, SecurityHeadersMiddleware as _SHM
    # The body-size limit is added first (innermost of these), so its 413 also gets the
    # security headers and request id. The Origin check sits as in create_app().
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=_max_body_bytes(_manifest))
    app.add_middleware(MonitoringMiddleware)  # no-op until 'monitoring' is enabled
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(OriginValidationMiddleware, manifest=_manifest)
    app.add_middleware(_SHM, hsts=_hsts_enabled(_manifest))
    logger.info("RequestContextMiddleware added")

    # Add custom middlewares (in reverse order - they wrap from bottom to top)
    if middlewares:
        for middleware_class, options in reversed(middlewares):
            if options:
                app.add_middleware(middleware_class, **options)
            else:
                app.add_middleware(middleware_class)
            logger.info(f"Custom middleware added: {middleware_class.__name__}")

    _apply_cors(app, _manifest, bool(models_path))

    # Register KirakException -> HTTP response handlers
    _register_exception_handlers(app)

    # Add helper method for accessing Kirak
    def get_kirak() -> "Kirak":
        """Get the Kirak instance from app state"""
        return app.state.kirak

    app.get_kirak = get_kirak

    from .core.runtime import build_at_import
    if build_at_import():
        if inspect.iscoroutinefunction(on_kirak_ready):
            from .core.exceptions import ConfigurationError
            raise ConfigurationError(
                "on_kirak_ready must be a plain function here: this host builds Kirak when the app "
                "is imported, where nothing can be awaited. Register hooks, providers and routes in "
                "it, and do I/O in on_startup.")
        first_route = len(app.router.routes)
        built["kirak"], built["modules"] = build(app)
        if on_kirak_ready:
            logger.info("Running on_kirak_ready callback...")
            on_kirak_ready(built["kirak"])
        mount(built["kirak"], built["modules"])
        if "scheduler" in built["modules"]:
            # The code crons are registered by now, and startup is the first request on this host:
            # a refusal raised there is an opaque 502, not a failed deploy.
            built["kirak"].scheduler.check_tick_settings()
        built["routes"] = (first_route, len(app.router.routes))

    logger.info("Kirak application '%s' created successfully", app.title)
    return app


def _move_routes_after(app: FastAPI, kirak_routes: Tuple[int, int]) -> None:
    """Put the routes added after Kirak's (kirak_routes: their start and end index) in front of
    them. CRUD's "/{model_name}/fetch" would otherwise catch a custom "/reports/fetch"."""
    start, end = kirak_routes
    routes = app.router.routes
    routes[start:] = routes[end:] + routes[start:end]


# Modules a standalone auth service loads when kirak.json lists them (create_auth_app).
_AUTH_SERVICE_MODULES = ("notifications", "scheduler")


def create_auth_app(
    models_path: Optional[str] = None,
    middlewares: Optional[List[tuple]] = None,
    on_startup: Optional[Any] = None,
    on_shutdown: Optional[Any] = None,
    on_auth_ready: Optional[Any] = None,
    **kwargs
) -> FastAPI:
    """
    Create a standalone FastAPI authentication micro-service.

    Initializes Kirak with only the auth router exposed -- CRUD routes are NOT
    mounted. Use this to deploy a shared auth service that multiple downstream
    Kirak services consume via JWT tokens.

    The auth tables (``users``, ``auth_tokens``, ...) are always Kirak's built-in
    models from ``kirak/auth/auth_models.json``. They are loaded after the models in
    ``models_path`` and silently override a model of the same name, so they cannot be
    redefined or extended there. Other models in ``models_path`` are available
    internally but are not exposed via HTTP endpoints.

    Settings (title, version, CORS, routes.auth_prefix, ...) are read from kirak.json in
    the project root, like create_kirak_app().

    Args:
        models_path: Path to a models.json (or directory of *.json files) with the
                     service's own models, in addition to the built-in auth tables.
                     If ``None``, only the built-in auth tables are used.
        middlewares: Extra middleware list (same format as ``create_kirak_app``).
        on_startup: Async callback(app) run before Kirak initializes.
        on_shutdown: Async callback(app) run after Kirak shuts down.
        on_auth_ready: Async or sync callback(auth) called after the auth module
                       is initialized but before routers are mounted. Use to
                       register auth hooks.
        **kwargs: Additional FastAPI constructor arguments.

    Returns:
        Fully configured standalone FastAPI auth application.

    Example -- standalone auth service::

        # auth_service.py
        from kirak import create_auth_app

        app = create_auth_app()

    Example -- Docker deployment::

        # Dockerfile
        FROM python:3.12-slim
        RUN pip install 'kirak'
        COPY auth_service.py kirak.json .
        CMD ["uvicorn", "auth_service:app", "--host", "0.0.0.0", "--port", "8001"]
    """
    import inspect as _inspect

    _reject_settings("create_auth_app", kwargs)

    _BUILTIN_AUTH_MODELS_PATH = str(
        Path(__file__).parent / "auth" / "auth_models.json"
    )
    _resolved_models_path = models_path or _BUILTIN_AUTH_MODELS_PATH

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        # -- Startup ---------------------------------------------------------
        if on_startup:
            if _inspect.iscoroutinefunction(on_startup):
                await on_startup(app)
            else:
                on_startup(app)

        kirak = Kirak(
            app=app,
            models_path=_resolved_models_path,
            enable_middleware=False,
        )
        await kirak.connect()
        logger.info("Kirak Auth Service connected to database")

        app.state.kirak = kirak
        app.state.auth = kirak.auth

        # The modules auth runs on, when kirak.json lists them: notifications for its emails and
        # SMS, the scheduler for the account purge and the key rotation. Others stay off.
        modules = [m.lower().strip() for m in kirak.manifest.modules
                   if m.lower().strip() in _AUTH_SERVICE_MODULES]
        for name in modules:
            if not Kirak.module_installed(name):
                raise ValueError(f"kirak.json 'modules' lists a module that cannot be enabled:\n"
                                 f"- {Kirak.module_problem(name)}")
            getattr(kirak, name)  # loads it; notifications gives auth its sender
        app.state.enabled_modules = modules
        kirak.enabled_modules = modules

        if on_auth_ready:
            logger.info("Running on_auth_ready callback...")
            if _inspect.iscoroutinefunction(on_auth_ready):
                await on_auth_ready(kirak.auth)
            else:
                on_auth_ready(kirak.auth)

        # Mount auth router ONLY -- CRUD routes are not exposed
        kirak.mount_routers(include_crud=False, modules=[])
        kirak.auth.start_account_purge(modules)
        kirak.auth.register_key_rotation(modules)
        if "scheduler" in modules:
            await kirak.scheduler.start()
        logger.info("Kirak Auth Service ready")

        try:
            yield  # -- App runs -------------------------------------------------
        finally:  # also when the body raises: a script run inside the lifespan
            # -- Shutdown ---------------------------------------------------------
            if "scheduler" in modules:
                await kirak.scheduler.stop()
            await kirak.auth.stop_account_purge()
            await kirak.auth.stop_key_rotation()
            try:
                from .auth.utils.redis_client import close_redis_client
                await close_redis_client()
            except Exception:
                pass

            await kirak.disconnect()

            if on_shutdown:
                if _inspect.iscoroutinefunction(on_shutdown):
                    await on_shutdown(app)
                else:
                    on_shutdown(app)

            logger.info("Kirak Auth Service shutdown complete")

    _manifest = _load_early_manifest()
    app = FastAPI(**{**_app_identity(_manifest), "lifespan": _lifespan,
                     **_doc_urls(_manifest), **kwargs})

    from .middleware import (BodySizeLimitMiddleware, OriginValidationMiddleware, RequestContextMiddleware,
                             SecurityHeadersMiddleware as _SHM2)
    # The body-size limit is added first (innermost of these), so its 413 also gets the
    # security headers and request id. The Origin check sits as in create_app().
    app.add_middleware(BodySizeLimitMiddleware, max_body_bytes=_max_body_bytes(_manifest))
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(OriginValidationMiddleware, manifest=_manifest)
    app.add_middleware(_SHM2, hsts=_hsts_enabled(_manifest))

    if middlewares:
        for middleware_class, options in reversed(middlewares):
            if options:
                app.add_middleware(middleware_class, **options)
            else:
                app.add_middleware(middleware_class)

    _apply_cors(app, _manifest, bool(_resolved_models_path))

    _register_exception_handlers(app)

    def get_auth():
        return app.state.auth

    app.get_auth = get_auth  # type: ignore[attr-defined]

    logger.info("Kirak Auth Service '%s' created (auth only -- no CRUD routes)", app.title)
    return app


class Kirak:
    """
    Main framework facade providing unified access to all modules.

    This class:
    1. Initializes all modules in the correct dependency order
    2. Manages cross-module dependencies
    3. Exposes CRUD operations directly (fetch, create, update, etc.)
    4. Provides access to extension modules (auth, payments, notifications, etc.)
    5. Simplifies router mounting

    Module loading:
        Eager (always initialized on connect()):
            - core  -- CrudEngine; provides fetch/create/update/delete/etc.
            - auth  -- JWT authentication, social login, OTP, password reset.

        Lazy (initialized on first attribute access via __getattr__, thread-safe):
            - notifications -- Email, SMS, push, chat and webhooks (SES, SendGrid, Mailgun, Twilio, Vonage, FCM, Expo, ...), in-app inbox.
            - payments      -- Stripe, Razorpay, Square, PayPal, Paddle, Paystack, Flutterwave, Mercado Pago, Xendit, Airwallex, Omise, Telr payment processing.
            - integrations  -- users connect their own accounts (OAuth 2) or save API keys; Kirak holds and refreshes the tokens.
            - ai            -- Prompts and agents (pydantic-ai: OpenAI, Anthropic, Gemini).
            - storage       -- File/image upload to Local, S3, S3-compatible storage, GCS and Azure.
            - scheduler     -- Background job queue (DB, Redis, or RabbitMQ).
            - vector        -- Embeddings and vector search for RAG (Pinecone, S3 Vectors).
            - mcp           -- MCP servers for AI agents, one JSON file each in mcp/.

        Lazy modules self-register via Kirak.register_module() and are only
        instantiated on first access, so unused modules add zero startup cost
        and require no optional SDK installed unless used.

    Usage:
        from kirak import Kirak

        app = FastAPI()
        kirak = Kirak(
            app=app,
            models_path="./models/models.json"
        )

        # Must call connect() before using
        await kirak.connect()  # Kirak manages database pool internally
        kirak.mount_routers()

        # Direct CRUD access
        result = await kirak.fetch("users", {"id": "0193b2e4-6c1a-7f3e-9d2b-4a5c6e7f002a"})

        # Custom queries
        users = await kirak.execute_query("SELECT * FROM users WHERE age > %s", (18,))

        # Extension module access
        payment = await kirak.payments.initiate_payment({...})

        # Cleanup on shutdown
        await kirak.disconnect()
    """

    # Module registry: name -> factory(kirak_instance) -> module_instance. The dicts of
    # kirak.core.module_registry, so a package can register without importing this module.
    _module_registry: Dict[str, Any] = module_registry.FACTORIES
    # Optional modules whose package did not import, with the exception (load_builtin_modules).
    unavailable_modules: Dict[str, BaseException] = module_registry.UNAVAILABLE
    _module_prefixes: Dict[str, Optional[str]] = module_registry.PREFIXES

    @classmethod
    def _register_agent_scope(cls, factory: Any) -> None:
        module_registry.register_agent_scope(factory)

    def agent(self, name: str) -> Any:
        """Return an AgentScope for the named agent. Its tools wait for the agent's first use,
        which builds the agent; startup does not.

        Usage: @kirak.agent("billing-agent").tool
        """
        if module_registry.agent_scope_factory is None:
            raise RuntimeError(
                "AI module not loaded. Enable 'ai' in kirak.json to use @kirak.agent()."
            )
        return module_registry.agent_scope_factory(name, self.ai)

    @classmethod
    def register_module(
        cls,
        name: str,
        factory: Any,
        default_prefix: Optional[str] = None,
    ) -> None:
        """Register a module factory so Kirak can lazy-load it on attribute access."""
        module_registry.register_module(name, factory, default_prefix)

    @staticmethod
    def load_builtin_modules() -> None:
        """Import Kirak's optional packages so they register. Done when an app is created;
        `import kirak` alone does not, so the CLI's facts commands stay light."""
        module_registry.load_builtin_modules()

    @staticmethod
    def is_missing_extra(exc: BaseException) -> bool:
        """A module's import failed because a third-party package is not installed (its extra)."""
        return module_registry.is_missing_extra(exc)

    @staticmethod
    def module_installed(name: str) -> bool:
        """Whether the packages of a registered module's extra are importable too: a module may
        import without them and need them only when it starts (monitoring and aiosqlite)."""
        from .catalog import specs
        from .catalog.assemble import is_installed

        spec = specs.MODULES_BY_NAME.get(name)
        return spec is None or is_installed(spec.pip_extra, spec.install_check, None)

    @classmethod
    def module_problem(cls, name: str) -> str:
        """Why the module `name` from kirak.json 'modules' cannot be enabled, for the startup error."""
        module_registry.load_builtin_modules()
        from .catalog import specs
        from .catalog.assemble import install_hint

        spec = specs.MODULES_BY_NAME.get(name)
        if spec is None or spec.always_enabled:
            known = ", ".join(m.name for m in specs.MODULES if not m.always_enabled)
            return f"'{name}' is not a Kirak module (modules: {known})"
        exc = cls.unavailable_modules.get(name)
        if exc is not None and not cls.is_missing_extra(exc):
            return (f"'{name}' failed to import: {type(exc).__name__}: {exc} "
                    "(a bug in the module; the log has the traceback)")
        hint = install_hint(spec.pip_extra) or 'pip install "kirak[all]"'
        missing = f" ({exc})" if exc is not None else ""
        return f"'{name}' is not installed{missing}: {hint}"

    def __getattr__(self, name: str) -> Any:
        """Lazy-load registered modules on first attribute access (double-checked locking)."""
        module_registry.load_builtin_modules()
        if name not in self.__class__._module_registry:
            raise AttributeError(f"'{type(self).__name__}' has no attribute '{name}'")
        lock_key = f"_lock_{name}"
        if lock_key not in self.__dict__:
            self.__dict__[lock_key] = threading.Lock()
        cache_key = f"_module_{name}"
        if self.__dict__.get(cache_key) is None:
            with self.__dict__[lock_key]:
                if self.__dict__.get(cache_key) is None:
                    factory = self.__class__._module_registry[name]
                    try:
                        instance = factory(self)
                        _give_tenant_lookup(self.__dict__.get("_tenant_lookup"), instance)
                        self.__dict__[cache_key] = instance
                        logger.info("Module '%s' lazy-loaded: %s", name, type(instance).__name__)
                    except ImportError as e:
                        raise ImportError(
                            f"Module '{name}' failed to load. "
                            f"Install with: pip install 'kirak[{name}]'"
                        ) from e
        return self.__dict__[cache_key]

    def __init__(
        self,
        app: FastAPI,
        models_path: str,
        config: Optional[Dict[str, Any]] = None,
        enable_middleware: bool = True,
    ):
        """
        Initialize the Kirak framework.

        Note: Database connection is NOT established in __init__.
        You must call await kirak.connect() before using the framework.

        Args:
            app: FastAPI application instance
            models_path: Path to models.json configuration file
            config: Optional configuration dictionary
            enable_middleware: Whether to add RequestContextMiddleware

        Example:
            kirak = Kirak(app=app, models_path="./models/models.json")
            await kirak.connect()  # Establishes database connection
            kirak.mount_routers()
        """
        module_registry.load_builtin_modules()
        self.app = app
        self.db = None  # Will be set by prepare() or connect()
        self._connected = False
        self.config = config or {}
        self._models_path = models_path
        self._modules_initialized = False
        self.logger = logging.getLogger("kirak")

        # Add middleware first (before any routes)
        if enable_middleware:
            from .middleware import RequestContextMiddleware
            self.app.add_middleware(RequestContextMiddleware)
            logger.info("RequestContextMiddleware added")

        # Load and validate models.json
        self.models = self._load_models(models_path)
        logger.info(f"Loaded {len(self.models)} models from {models_path}")

        # Load kirak.json manifest (required)
        self.manifest = self._load_manifest()
        from .core.utils.redis_keys import set_key_prefix
        set_key_prefix(self.manifest.redis.key_prefix)

        # Framework settings come from kirak.json only; an environment variable does not override them.
        from .core.base_module import (
            configure_app_logger, configure_hook_timeout, configure_log_json, configure_log_level,
            configure_log_output, configure_log_path,
        )
        configure_hook_timeout(self.manifest.hook_timeout_seconds)
        configure_log_path(self.manifest.log_path)
        configure_log_output(self.manifest.log_output)
        configure_log_json(self.manifest.log_format == "json")
        configure_log_level(self.manifest.log_level)
        configure_app_logger()

        _register_exception_handlers(self.app)

        logger.info("Kirak framework pre-initialized (call connect() to establish database)")

    def _load_models(self, models_path: str) -> Dict[str, Any]:
        """
        Load and validate model configuration from a JSON file or a directory of JSON files.

        When models_path points to a directory, each *.json file is one model, named by
        its filename (not a {model_name: config} wrapper) -- keyed by stem, not merged,
        so a model's own top-level keys (e.g. "schema", "soft_delete") are never mistaken
        for sibling model names. A models/models.json next to per-model files is a whole
        models file, not a model, and is ignored in favor of the per-model files.

        Args:
            models_path: Path to a models.json file, or a directory containing *.json files.

        Returns:
            Dictionary of model configurations; empty for an app with no models

        Raises:
            FileNotFoundError: If a models.json file path does not exist
            ValueError: If any JSON file is invalid or fails schema validation
        """
        from .schemas import strip_schema_key

        path = Path(models_path)

        if not path.exists():
            # An empty models/ is in neither git nor a deploy bundle, so the folder is often
            # absent; a missing .json file is a mistyped path.
            if path.suffix == ".json":
                raise FileNotFoundError(f"Models path not found: {models_path}")
            return {}

        if path.is_dir():
            json_files = sorted(p for p in path.glob("*.json") if p.name != "models.json")
            if not json_files:
                return {}

            merged: Dict[str, Any] = {}
            for json_file in json_files:
                try:
                    merged[json_file.stem] = strip_schema_key(json.loads(json_file.read_text(encoding="utf-8-sig")))
                except json.JSONDecodeError as e:
                    raise ValueError(f"Invalid JSON in {json_file.name}: {e}")

            models = merged
            logger.info(f"Loaded {len(models)} models from directory {models_path}")
        else:
            try:
                models = strip_schema_key(json.loads(path.read_text(encoding="utf-8-sig")))
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON in models file: {e}")

        from .core.models_schema import validate_models_config
        is_valid, error_msg = validate_models_config(models)

        if not is_valid:
            raise ValueError(f"Models configuration validation failed: {error_msg}")

        return models

    async def _claim_redis_key_prefix(self) -> None:
        """With KIRAK_REDIS_URL set, claim redis.key_prefix so a second app configured with
        the same prefix on a shared Redis refuses to start (core/utils/redis_keys.py)."""
        import os
        if not os.getenv("KIRAK_REDIS_URL", "").strip():
            return
        from .core.utils import redis_client
        from .core.utils.redis_keys import claim_key_prefix
        try:
            client = await redis_client.get_redis_client()
        except ImportError:
            raise
        except Exception as exc:
            await redis_client.report_startup_failure(os.getenv("KIRAK_REDIS_URL", "").strip(), exc)
            return
        await claim_key_prefix(client, self.manifest.base_url or None)

    def _load_manifest(self):
        """
        Load the required kirak.json from the project root (the directory the app is
        started from).

        Raises FileNotFoundError if kirak.json is not found -- it is required.
        """
        from .core.manifest import load_manifest

        manifest = load_manifest()
        logger.info("Loaded kirak.json from %s", manifest._path)
        from .core import http
        http.set_user_agent(http.user_agent_for(manifest.title, manifest.version, manifest.base_url,
                                                manifest.project_name))
        self._warn_if_exported_schemas_stale(manifest._path.parent)
        return manifest

    @staticmethod
    def _warn_if_exported_schemas_stale(project_root: Path) -> None:
        # Editors and coding agents read .kirak/*.schema.json; after an upgrade they would
        # otherwise check config files against the old version's rules.
        from .__version__ import __version__
        from .schemas import stale_exports

        stale = stale_exports(project_root, __version__)
        if stale:
            logger.warning(
                "The schemas in %s were exported from another Kirak version (installed: %s). "
                "Run `kirak schema` to update them.",
                stale[0].parent, __version__,
            )

    async def connect(self):
        """
        Establish database connection and initialize core modules.

        This method MUST be called after creating a Kirak instance and before
        using any CRUD operations or mounting routers.

        Returns:
            None

        Raises:
            RuntimeError: If already connected

        Example:
            kirak = Kirak(app=app, models_path="./models/models.json")
            await kirak.connect()
            kirak.mount_routers()
        """
        if self._connected:
            raise RuntimeError("Kirak is already connected to database")

        self.prepare()
        await self.db.connect()
        self._connected = True
        logger.info("Database connection pool established")

        await self._claim_redis_key_prefix()
        self._validate_secrets()
        logger.info("Kirak framework fully initialized and ready")

    def prepare(self) -> None:
        """Set up the core modules on a database driver that is not connected yet: everything
        connect() does but the I/O, so an app can be built before it connects
        (kirak.core.runtime.build_at_import). connect() calls it when it has not run."""
        if self._modules_initialized:
            return

        from .core.builtin_models import load_builtin_models
        from .db import create_db
        # Built-in models win on a name collision, as in the CRUD engine and in migrations.
        models = {**self.models, **load_builtin_models(self.manifest.modules or [], self.models)}
        self.db = create_db(self.manifest.database, models=models)
        if self.app is not None:
            self.app.state.db = self.db

        # Enforce strict_access before modules start so misconfigured apps fail at
        # startup rather than silently serving unprotected endpoints.
        if self.manifest.strict_access:
            from .core.access import AccessPolicyEngine
            from .core.exceptions import ConfigurationError
            _sa_valid, _sa_error = AccessPolicyEngine.validate_access_configs(
                self.models, strict_mode=True
            )
            if not _sa_valid:
                raise ConfigurationError(_sa_error)

        # Apply log rotation settings from manifest before modules create their loggers.
        from .core.base_module import configure_log_rotation as _clr
        _clr(
            max_bytes=self.manifest.log_max_size_mb * 1024 * 1024,
            backup_count=self.manifest.log_backup_count,
        )

        # Initialize core modules now that we have db
        self._initialize_modules()

        # Wire up cross-module dependencies
        self._link_modules()

    def _validate_secrets(self) -> None:
        import os as _os
        secret = _os.environ.get("KIRAK_AUTH_JWT_SECRET_KEY", "")
        if not secret:
            logger.error(
                "KIRAK_AUTH_JWT_SECRET_KEY is not set. "
                "JWT authentication will not work."
            )
        elif len(secret) < 32:
            logger.warning(
                "KIRAK_AUTH_JWT_SECRET_KEY is shorter than 32 characters (%d). "
                "Use a longer secret for production.",
                len(secret),
            )
        refresh = _os.environ.get("KIRAK_AUTH_JWT_REFRESH_SECRET_KEY", "")
        if refresh and len(refresh) < 32:
            logger.warning(
                "KIRAK_AUTH_JWT_REFRESH_SECRET_KEY is shorter than 32 characters (%d). "
                "Use a longer secret for production.",
                len(refresh),
            )
        manifest = getattr(self, "manifest", None)
        if manifest is not None:
            from kirak.auth.operations.generate_verification_link import verification_link_problem
            problem = verification_link_problem(manifest.base_url)
            if problem:
                logger.warning(
                    "%s: registration will be refused, since email verification is "
                    "required and no verification link can be built.", problem,
                )

    async def disconnect(self):
        """
        Close database connection and cleanup resources.

        This method should be called during application shutdown.

        Example:
            await kirak.disconnect()
        """
        if self.db is None:
            logger.warning("Kirak is not connected to database")
            return

        from .db import close_db
        if self._connected:
            await close_db(self.db)
        if self.app is not None and hasattr(self.app.state, 'db'):
            self.app.state.db = None
        self.db = None
        self._connected = False
        self._modules_initialized = False
        logger.info("Database connection closed and resources cleaned up")

    async def _close_connection(self) -> None:
        """Close the pool but keep the driver the modules hold, so connect() can open it again
        (a retried startup)."""
        if not self._connected:
            return
        from .db import close_db
        await close_db(self.db)
        self._connected = False

    @asynccontextmanager
    async def get_db_connection(self):
        """
        Get a database connection from the pool (context manager).

        This is a low-level method for advanced users who need direct database access
        outside of Kirak's CRUD operations. For most use cases, use execute_query() instead.

        The connection pool is managed internally by Kirak - users don't need to know
        about pooling details. Just use this context manager to get a connection.

        Yields:
            Database connection from the pool

        Raises:
            RuntimeError: If database is not connected

        Example:
            # Advanced: Direct cursor access
            async with kirak.get_db_connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute("SELECT * FROM custom_table WHERE id = %s", (123,))
                    result = await cursor.fetchone()

            # Advanced: Transaction control
            async with kirak.get_db_connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute("START TRANSACTION")
                    await cursor.execute("UPDATE accounts SET balance = balance - 100 WHERE id = 1")
                    await cursor.execute("UPDATE accounts SET balance = balance + 100 WHERE id = 2")
                    await cursor.execute("COMMIT")
        """
        if self.db is None:
            raise RuntimeError("Database not connected. Call await kirak.connect() first")

        async with self.db.acquire() as conn:
            yield conn

    async def execute_query(
        self,
        query: str,
        params: Optional[tuple] = None,
        fetch: str = "all"
    ) -> Any:
        """
        Execute a SQL query with automatic connection management.

        A low-level method: the SQL runs as written, with no access rules, hooks or
        cache. Prefer the facade (fetch, create, ...) and kirak.graphql() aggregates.
        It handles connection acquisition and release automatically.

        Args:
            query: SQL query string (use %s placeholders for parameters)
            params: Query parameters as tuple (default: None)
            fetch: Result fetch mode - "all", "one", "many", or None (default: "all")
                  - "all": fetchall() - returns all rows
                  - "one": fetchone() - returns single row
                  - "many": fetchmany() - returns limited rows
                  - None: no fetch (for INSERT/UPDATE/DELETE)

        Returns:
            Query results based on fetch mode, or None for non-SELECT queries

        Raises:
            RuntimeError: If database is not connected
            Exception: Database errors propagate to caller

        Example:
            # Fetch all results
            users = await kirak.execute_query(
                "SELECT * FROM users WHERE age > %s",
                (18,),
                fetch="all"
            )

            # Fetch single row
            user = await kirak.execute_query(
                "SELECT * FROM users WHERE id = %s",
                (123,),
                fetch="one"
            )

            # Insert/Update/Delete (no fetch)
            await kirak.execute_query(
                "UPDATE users SET status = %s WHERE id = %s",
                ("active", 123),
                fetch=None
            )
        """
        if self.db is None:
            raise RuntimeError("Database not connected. Call await kirak.connect() first")

        async with self.get_db_connection() as conn:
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

    async def execute_many(
        self,
        query: str,
        params_list: List[tuple]
    ) -> None:
        """
        Execute a SQL query multiple times with different parameters (batch operation).

        This is useful for bulk inserts/updates and is more efficient than executing
        queries one by one.

        Args:
            query: SQL query string (use %s placeholders for parameters)
            params_list: List of parameter tuples

        Returns:
            None

        Raises:
            RuntimeError: If database is not connected
            Exception: Database errors propagate to caller

        Example:
            # Bulk insert
            await kirak.execute_many(
                "INSERT INTO users (name, email) VALUES (%s, %s)",
                [
                    ("Alice", "alice@example.com"),
                    ("Bob", "bob@example.com"),
                    ("Charlie", "charlie@example.com")
                ]
            )

            # Bulk update
            await kirak.execute_many(
                "UPDATE products SET price = %s WHERE id = %s",
                [
                    (99.99, 1),
                    (149.99, 2),
                    (79.99, 3)
                ]
            )
        """
        if self.db is None:
            raise RuntimeError("Database not connected. Call await kirak.connect() first")

        async with self.get_db_connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.executemany(query, params_list)

    def _initialize_modules(self):
        """
        Initialize core modules only.

        Core modules (always loaded):
        1. Auth (no dependencies)
        2. CrudEngine (depends on auth)

        Optional modules (lazy-loaded via __getattr__ on first access):
        - Notifications
        - Payments
        - AI
        - Storage
        - Scheduler
        """
        if self._modules_initialized:
            logger.warning("Modules already initialized, skipping")
            return

        if self.db is None:
            raise RuntimeError("Database connection required. Call await kirak.connect() first")

        from .auth import Auth
        from .core.engine import CrudEngine

        # 1. Auth module - needs manifest (already loaded) for social provider setup
        self.auth = Auth(kirak=self)
        logger.debug("Auth module initialized")

        # 2. CRUD engine - depends on auth (CORE)
        self._crud_engine = CrudEngine(
            models=self.models,
            db_pool=self.db,
            auth=self.auth,
            manifest=self.manifest
        )
        logger.debug("CRUD engine initialized")

        self._modules_initialized = True
        logger.debug("Core modules initialized, optional modules will be lazy-loaded on access")

    def _link_modules(self):
        """
        Wire up cross-module dependencies for core modules only.

        Optional modules link themselves when lazy-loaded.
        """
        # Merge Kirak's own tables into the CRUD engine: core (kirak_rate_limits), the
        # enabled modules' tables, then auth, which wins on a collision. The same list
        # drives migrations (kirak/cli/commands/db.py), so every table the engine knows is
        # also created -- a module's handlers that go through the CRUD engine (e.g.
        # kirak.fetch("scheduler_jobs", ...)) would otherwise fail with "Model not found".
        from kirak.core.builtin_models import load_builtin_models

        merged = dict(self._crud_engine.models)
        merged.update(load_builtin_models(self.manifest.modules or [], self._crud_engine.models))
        self._crud_engine.models = merged
        logger.debug("Built-in models merged into CRUD engine (%d total models)", len(merged))

        # Auth needs the full Kirak facade: db/execute_query for raw SQL operations
        # and manifest for config (jwt_algorithm, token expiry, etc.)
        self.auth.kirak = self

        # One membership lookup for every module's dispatch, built once the engine has all the
        # tables (core/tenants.py). Modules loaded later get it in __getattr__.
        from .core.tenants import TenantLookup
        lookup = TenantLookup(self._crud_engine)
        self.__dict__["_tenant_lookup"] = lookup
        for module in [self._crud_engine, self.auth, *self.__dict__.values()]:
            _give_tenant_lookup(lookup, module)

        logger.debug("Core module dependencies linked")

    # ==================== Database Properties ====================

    @property
    def dialect(self):
        """
        Get the SQL dialect for the current database connection.

        Returns:
            Dialect instance with database-specific SQL generation methods.
            Returns None if not connected.

        Example:
            if kirak.dialect and kirak.dialect.supports_returning:
                # Use PostgreSQL's RETURNING clause
                pass

            # Get placeholder for PostgreSQL ($1) or MySQL (%s)
            placeholder = kirak.dialect.placeholder(0)
        """
        if self.db is not None and hasattr(self.db, 'dialect'):
            return self.db.dialect
        return None

    def _validate_module_providers(self, module_names: List[str]) -> None:
        from .core.runtime import build_at_import
        # Built at import (a Worker's snapshot), each instance is built on first use: building
        # it imports its SDK, and the snapshot has no room for them. Config is checked.
        build_instances = not build_at_import()
        for name in module_names:
            try:
                module_instance = getattr(self, name)
            except Exception:
                continue  # load failures are reported by the mount loop
            for provider_set in module_instance.provider_sets():
                provider_set.validate()
                for provider_name in provider_set.names if build_instances else ():
                    provider_set.get(provider_name)
            module_instance.validate_startup()

    def mount_routers(
        self,
        include_crud: bool = True,
        modules: Optional[List[str]] = None,
        admin_prefix: str = "/admin",
    ):
        """
        Mount module routers to the FastAPI app.

        Core routers (CRUD, Auth, Admin) are always mounted; the optional modules named in
        ``modules`` are mounted too. URL paths come from kirak.json "routes": crud_prefix,
        auth_prefix (default "/auth") and module_prefixes (default "/<module slug>").

        Args:
            include_crud: Mount CRUD engine router (default: True)
            modules: Names of the optional modules to mount, e.g. ``["notifications"]``
            admin_prefix: URL prefix for admin endpoints (default: "/admin")
        """
        routes = self.manifest.routes
        kirak_prefix = routes.crud_prefix
        # Which part of Kirak mounted each route (by route object id), so /docs and
        # openapi.json can tell Kirak's routes from the developer's custom ones. Custom
        # routes are registered at import time, before this runs at startup.
        self._route_owners: Dict[int, str] = {}
        self._crud_prefix: Optional[str] = kirak_prefix if include_crud else None

        # ===== Core routers (always mounted; CRUD last, below) =====

        if routes.auth_prefix is not None:
            self.auth.mount_path = routes.auth_prefix
        with self._routes_owned_by("auth"):
            self.app.include_router(self.auth.router(), prefix=self.auth.mount_path)
        logger.info("Auth router mounted at %s", self.auth.mount_path or "/")

        from .core.admin_router import get_router as _admin_router
        with self._routes_owned_by("admin"):
            self.app.include_router(_admin_router(self.auth, self), prefix=admin_prefix)
        logger.info("Admin router mounted at %s", admin_prefix)

        # ===== Optional module routers =====

        # Runs after on_kirak_ready so custom provider types registered there are
        # visible. Kept outside the mount try/except below: a bad provider config
        # must stop startup, not be downgraded to a "router skipped" warning.
        self._validate_module_providers(list(modules or []))

        for name in modules or []:
            try:
                module_instance = getattr(self, name)
                effective_prefix = routes.module_prefixes.get(name) or f"/{module_instance.slug}"
                with self._routes_owned_by(name):
                    self.app.include_router(module_instance.router(), prefix=effective_prefix)
                    module_instance.after_mount(self.app)
                self._register_body_size_limits(module_instance, effective_prefix)
                logger.info("Module '%s' router mounted at %s", name, effective_prefix)
            except Exception as e:
                logger.warning("Module '%s' router skipped: %s", name, e)

        # After the other routers: with the default empty prefix, CRUD's "/{model_name}/delete"
        # would otherwise match a module's own path, such as storage's "/storage/delete".
        if include_crud:
            with self._routes_owned_by("crud"):
                self.app.include_router(self._crud_engine.router(), prefix=kirak_prefix)
            logger.info("CRUD engine router mounted at %s", kirak_prefix or "/")

        # ===== GET /docs and openapi.json (after every other router, so they describe all of them) =====
        self._api_surface_cache = None
        self._mount_docs()
        self._install_openapi()
        self._guard_openapi()
        self._mount_types()
        self._mount_root()

    def _register_body_size_limits(self, module_instance: Any, prefix: str) -> None:
        """Paths a module accepts larger bodies on (storage uploads), for BodySizeLimitMiddleware."""
        limits = module_instance.body_size_limits()
        if not limits:
            return
        if not hasattr(self.app.state, "body_size_limits"):
            self.app.state.body_size_limits = {}
        for path, max_bytes in limits.items():
            self.app.state.body_size_limits[prefix + path] = max_bytes

    def _api_surface(self) -> Any:
        """The running app's API described once (kirak/docs/surface.py), for /docs and openapi.json."""
        if self._api_surface_cache is None:
            from .docs.surface import build_api_surface
            # the project's title from kirak.json, else the FastAPI app's
            title = getattr(getattr(self, "manifest", None), "title", "") or None
            self._api_surface_cache = build_api_surface(self, self.app, title=title)
        return self._api_surface_cache

    def _install_openapi(self) -> None:
        """openapi.json with one set of CRUD paths per model. Left as FastAPI renders it when
        CRUD is not mounted, and not served at all when openapi.enabled is false."""
        if self.app.openapi_url is None or getattr(self, "_crud_prefix", None) is None:
            return
        from .docs.openapi import install_openapi
        install_openapi(self.app, self._api_surface)

    def _guard_openapi(self) -> None:
        """openapi.public: false -- FastAPI's own openapi.json route, wrapped so it first needs
        a signed-in caller or an API key. Swapped in place, so FastAPI still renders it."""
        openapi_cfg = getattr(getattr(self, "manifest", None), "openapi", None)
        if openapi_cfg is None or openapi_cfg.public or self.app.openapi_url is None:
            return
        from starlette.routing import Route

        routes = self.app.router.routes
        index = next((i for i, r in enumerate(routes)
                      if isinstance(r, Route) and r.path == self.app.openapi_url), None)
        if index is None:
            return
        serve = routes[index].endpoint

        async def openapi_json(request: Any) -> Any:
            await self._require_signed_in(request)
            return await serve(request)

        routes[index] = Route(self.app.openapi_url, openapi_json, include_in_schema=False)

    def _mount_types(self) -> None:
        """GET /types.ts: the types `kirak gen types` writes, for a frontend that has only the app's
        URL. It says what openapi.json says, so it follows the same settings."""
        openapi_cfg = getattr(getattr(self, "manifest", None), "openapi", None)
        if openapi_cfg is None or self.app.openapi_url is None:
            return
        from functools import lru_cache

        from fastapi import Request
        from fastapi.responses import Response

        from .docs.surface import DOCS_OWNER
        from .docs.views import client_types

        public = openapi_cfg.public

        @lru_cache(maxsize=2)  # models and routes are fixed after startup
        def types(register: bool) -> Any:
            return client_types(self.app, self._api_surface(), register)

        async def api_types(request: Request) -> Response:
            if not public:
                await self._require_signed_in(request)
            body, etag = types(request.query_params.get("register") != "false")
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers={"ETag": etag})
            return Response(content=body, media_type="text/plain; charset=utf-8", headers={"ETag": etag})

        with self._routes_owned_by(DOCS_OWNER):
            self.app.add_api_route(TYPES_PATH, api_types, methods=["GET"], include_in_schema=False)

    async def _require_signed_in(self, request: Any) -> None:
        """401 unless the request carries a valid credential: any role but guest."""
        from .auth.operations.get_current_user import require_access, resolve_caller
        from .core import access_levels

        require_access(access_levels.USER, await resolve_caller(self.auth, request))

    def _mount_docs(self) -> None:
        """GET <docs.path>: the app's HTTP API in Markdown for AI agents (kirak/docs), with
        ?role= and ?models= views. The full document is built once: models and routes are
        fixed after startup. Not mounted when docs.enabled is false."""
        docs_cfg = getattr(getattr(self, "manifest", None), "docs", None)
        if docs_cfg is None or not docs_cfg.enabled:
            return
        from fastapi import Request
        from fastapi.responses import Response
        from .core.exceptions import ValidationError
        from .docs.markdown import CONTENT_TYPE
        from .docs.surface import DOCS_OWNER
        from .docs.views import DocsViews

        views = DocsViews(self._api_surface(), self)
        self.app.state.kirak_docs_markdown = views.full[0]
        public = docs_cfg.public

        async def api_docs(request: Request) -> Response:
            if not public:
                await self._require_signed_in(request)
            try:
                body, etag = views.get(request.query_params.get("role"), request.query_params.get("models"))
            except ValueError as exc:
                raise ValidationError(str(exc)) from None
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers={"ETag": etag})
            return Response(content=body, media_type=CONTENT_TYPE, headers={"ETag": etag})

        with self._routes_owned_by(DOCS_OWNER):
            self.app.add_api_route(docs_cfg.path, api_docs, methods=["GET"], include_in_schema=False)
        logger.info("API docs mounted at %s", docs_cfg.path)

    def _mount_root(self) -> None:
        """GET /: the API is up, and where its documents are. Mounted last, so an app's own "/"
        answers first. It does not ask the database: anyone may call it, as often as they like."""
        from fastapi import Request
        from .core.error_response import create_success_response
        from .docs.surface import DOCS_OWNER

        docs_cfg = getattr(getattr(self, "manifest", None), "docs", None)
        docs_path = docs_cfg.path if docs_cfg is not None and docs_cfg.enabled else None
        openapi_path = self.app.openapi_url

        async def api_root(request: Request) -> Dict[str, Any]:
            prefix = request.scope.get("root_path", "").rstrip("/")
            docs = prefix + docs_path if docs_path else None
            openapi = prefix + openapi_path if openapi_path else None
            message = "The API is running."
            if docs:
                message += f" Read GET {docs} for how to use it."
            if openapi:
                message += f" Its exact schemas are in GET {openapi}."
            return create_success_response({"status": "ok", "docs": docs, "openapi": openapi}, message)

        with self._routes_owned_by(DOCS_OWNER):
            self.app.add_api_route("/", api_root, methods=["GET", "HEAD"], include_in_schema=False)

    @contextmanager
    def _routes_owned_by(self, owner: str):
        """Record every route added to the app inside the block as mounted by `owner`.

        Starlette 1.3+ wraps include_router() results in _IncludedRouter objects.
        Expand them to tag each original APIRoute individually so surface.py can
        identify owners regardless of Starlette version.
        """
        before = {id(r) for r in self.app.routes}
        try:
            yield
        finally:
            for r in self.app.routes:
                if id(r) in before:
                    continue
                if hasattr(r, 'effective_candidates'):
                    for ctx in r.effective_candidates():
                        orig = getattr(ctx, 'original_route', None)
                        if orig is not None:
                            self._route_owners[id(orig)] = owner
                else:
                    self._route_owners[id(r)] = owner

    # ==================== Direct CRUD Operations ====================
    # These delegate to the internal CRUD engine

    async def fetch(self, model_name: str, where: Optional[dict] = None, *, limit: Optional[int] = None,
                    offset: Optional[int] = None, page: Optional[int] = None, order_by: Any = None,
                    order: Optional[str] = None, select: Any = None,
                    or_groups: Optional[list] = None) -> Dict[str, Any]:
        """Records matching where, a page at a time: limit rows, 10 by default. When
        pagination["has_more"] is true more rows matched, so a read that can match many rows
        passes limit= or pages. or_groups: a list of filter dicts, one of which must match too
        (OR between them, AND within each)."""
        return await self._crud_engine.dispatch(model_name, "fetch", build_params(
            where=where, limit=limit, offset=offset, page=page, order_by=order_by, order=order, select=select,
            or_groups=or_groups))

    async def search(self, model_name: str, term: str, where: Optional[dict] = None, *,
                     limit: Optional[int] = None, offset: Optional[int] = None, page: Optional[int] = None,
                     order_by: Any = None, order: Optional[str] = None, select: Any = None,
                     or_groups: Optional[list] = None) -> Dict[str, Any]:
        """Records whose searchable fields match term, narrowed by where and or_groups."""
        return await self._crud_engine.dispatch(model_name, "search", build_params(
            search=term, where=where, limit=limit, offset=offset, page=page, order_by=order_by, order=order,
            select=select, or_groups=or_groups))

    async def count(self, model_name: str, where: Optional[dict] = None, *,
                    group_by: Optional[str] = None) -> Dict[str, Any]:
        """How many records match where, or per value of group_by."""
        return await self._crud_engine.dispatch(model_name, "count", build_params(where=where, group_by=group_by))

    async def exists(self, model_name: str, where: dict) -> Dict[str, Any]:
        """Whether any record matches where."""
        return await self._crud_engine.dispatch(model_name, "exists", build_params(where=where))

    async def create(self, model_name: str, data: Any, *, batch_size: Optional[int] = None,
                     chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Create one record, or several from a list."""
        return await self._crud_engine.dispatch(model_name, "create", build_params(
            data=data, batch_size=batch_size, chunk_size=chunk_size))

    async def update(self, model_name: str, where: Optional[dict] = None, data: Any = None, *,
                     batch_size: Optional[int] = None, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Set data on the records matching where. A list of records with ids (no where) is a bulk update."""
        return await self._crud_engine.dispatch(model_name, "update", build_params(
            where=where, data=data, batch_size=batch_size, chunk_size=chunk_size))

    async def upsert(self, model_name: str, where: dict, data: dict) -> Dict[str, Any]:
        """Insert the record where names, or update it with data when it exists. where is the
        primary key, one unique field, or one unique index."""
        return await self._crud_engine.dispatch(model_name, "upsert", build_params(where=where, data=data))

    async def delete(self, model_name: str, where: dict, *, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Soft delete the records matching where."""
        return await self._crud_engine.dispatch(model_name, "delete", build_params(where=where, chunk_size=chunk_size))

    async def destroy(self, model_name: str, where: dict, *, chunk_size: Optional[int] = None) -> Dict[str, Any]:
        """Permanently delete the records matching where."""
        return await self._crud_engine.dispatch(model_name, "destroy", build_params(where=where, chunk_size=chunk_size))

    async def restore(self, model_name: str, where: dict, data: Optional[dict] = None) -> Dict[str, Any]:
        """Restore the soft-deleted records matching where, setting data on them."""
        return await self._crud_engine.dispatch(model_name, "restore", build_params(where=where, data=data))

    async def graphql(self, params: Optional[dict] = None):
        """Execute GraphQL query."""
        return await self._crud_engine.graphql(params)

    def transaction(self):
        """
        Decorator: the model writes of the decorated async function run in one transaction.

        create, update, upsert, delete, destroy and restore commit together when the
        function returns, and none does when it raises. A decorated function called from
        another one joins its transaction. Hooks run outside it: a rollback does not undo
        them. See docs/guides/crud-operations.md#transactions.

        Usage:
            @kirak.transaction()
            async def place_order(user_id, items):
                order = await kirak.create("orders", {"user_id": user_id})
                await kirak.create("order_items", items_for(order))
        """
        from .core.utils.db_conn import transaction as db_transaction

        def decorator(fn):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError(f"@kirak.transaction() needs an async function, got {fn!r}")

            @functools.wraps(fn)
            async def run(*args, **kwargs):
                # Read per call: functions are decorated at import, before connect().
                if self.db is None:
                    raise RuntimeError("Database not connected. Call await kirak.connect() first")
                async with db_transaction(self.db):
                    return await fn(*args, **kwargs)
            return run
        return decorator

    async def on_commit(self, fn):
        """
        Run fn once the enclosing @kirak.transaction() function has committed.

        fn takes no arguments; it may be sync, async, or return an awaitable. It is dropped
        if the transaction rolls back. In a hook of a write inside a transaction, fn waits for
        that transaction (the hook itself runs outside it), so it sees the committed write.
        Outside a transaction fn runs at once. A failing fn is logged; the commit stands.

        Usage:
            @kirak.transaction()
            async def place_order(user_id, items):
                order = await kirak.create("orders", {"user_id": user_id})
                await kirak.on_commit(lambda: kirak.notifications.send_email({...}))
        """
        from .core.utils.db_conn import on_commit

        await on_commit(fn)

    # ==================== Hook Management ====================

    def on(self, model_name: str):
        """
        Builder pattern for registering CRUD hooks on multi-model engine.

        Usage:
            @kirak.on("users").hook("after_create")
            async def send_welcome_email(result):
                await kirak.notifications.send_email({...})
                return result

        For single-purpose modules, use direct hook syntax:
            @kirak.auth.hook("after_login")
            @kirak.payments.hook("after_webhook")
        """
        return self._crud_engine.on(model_name)

    def register_hook_class(self, hook_class: type):
        """Register a hook class."""
        return self._crud_engine.register_hook_class(hook_class)

    def register_hook_classes(self, *hook_classes: type):
        """Register multiple hook classes."""
        return self._crud_engine.register_hook_classes(*hook_classes)


def _give_tenant_lookup(lookup: Any, module: Any) -> None:
    """Link a module to its Kirak instance's membership lookup (core/tenants.py)."""
    from .core.base_module import BaseModule
    if lookup is not None and isinstance(module, BaseModule):
        module.tenant_lookup = lookup
