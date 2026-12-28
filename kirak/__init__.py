# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Kirak - the open-source runtime for rapid API development. Built on FastAPI.

This package provides:
- Model-driven CRUD engine
- Authentication & authorization
- Payment processing (Stripe, Razorpay, Square, PayPal, Paddle, Paystack, Flutterwave, Mercado Pago, Xendit, Airwallex, Omise, Telr)
- Notifications (Email, SMS, Push)
- AI generation (OpenAI, Gemini)
- File/image storage (Local, S3, Wasabi, R2, DigitalOcean Spaces, Cubbit, OVHcloud, Backblaze B2, Google Cloud Storage, Azure Blob)
- Background job scheduler
- Vector search and embeddings for RAG (Pinecone, S3 Vectors)

Recommended Usage (Simplest - All-in-One):
    from kirak import create_kirak_app

    # One-liner creates fully configured app
    # Settings (modules, CORS, routes, ...) are read from kirak.json in the project root
    app = create_kirak_app(models_path="./models/models.json")

    # Access Kirak in routes
    @app.get("/users")
    async def get_users():
        kirak = app.get_kirak()
        return await kirak.fetch("users", {})

Alternative Usage (Manual Control):
    from contextlib import asynccontextmanager
    from kirak import create_app, Kirak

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
        await kirak_instance.connect()
        kirak_instance.mount_routers()
        yield
        # Shutdown
        await kirak_instance.disconnect()

    # Create app with Kirak middleware pre-configured
    app = create_app(title="My API", lifespan=lifespan)
"""

from .__version__ import (
    __version__,
    __version_info__,
    __title__,
    __description__,
    __author__,
    __author_email__,
    __license__,
)

# The rest of the API is imported on first use (PEP 562), so `import kirak` and the kirak CLI
# do not load FastAPI and the CRUD engine: `kirak validate` and `kirak catalog` need neither.
_LAZY = {
    "Kirak": "kirak.kirak_instance",
    "create_app": "kirak.kirak_instance",
    "create_kirak_app": "kirak.kirak_instance",
    "create_auth_app": "kirak.kirak_instance",
    "connect_to_db": "kirak.db",
    "close_db": "kirak.db",
    "KirakException": "kirak.core.exceptions",
    "ValidationError": "kirak.core.exceptions",
    "PermissionDenied": "kirak.core.exceptions",
    "DatabaseError": "kirak.core.exceptions",
    "NotFoundError": "kirak.core.exceptions",
    "AuthenticationError": "kirak.core.exceptions",
    "ConfigurationError": "kirak.core.exceptions",
    "RequestContextMiddleware": "kirak.middleware",
    "RequestContextFilter": "kirak.middleware",
    "Caller": "kirak.auth.caller",
    "user_context": "kirak.core.context",
}

__all__ = [
    # Application factories
    "create_app",
    "create_kirak_app",
    "create_auth_app",

    # Main facade
    "Kirak",

    # Database utilities
    "connect_to_db",
    "close_db",

    # Exceptions
    "KirakException",
    "ValidationError",
    "PermissionDenied",
    "DatabaseError",
    "NotFoundError",
    "AuthenticationError",
    "ConfigurationError",

    # Middleware
    "RequestContextMiddleware",
    "RequestContextFilter",

    # Who Kirak calls run as (as_system stays in kirak.core.context on purpose: it is for
    # work no caller owns, never a fix for a permission error)
    "Caller",
    "user_context",

    # Version info
    "__version__",
    "__version_info__",
    "__title__",
    "__description__",
    "__author__",
    "__author_email__",
    "__license__",
]


def __getattr__(name):
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
