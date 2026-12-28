# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Core framework components.

This module contains the foundation classes and utilities that power Kirak:
- BaseModule: Base class for all modules
- CrudEngine: The CRUD operations engine
- Exception classes
- Context utilities
- Model validation
"""

# Imported on first use (PEP 562): CrudEngine loads the query engine and GraphQL, and the
# light modules here (manifest, problems, module_registry) must not pay for it.
_LAZY = {
    "BaseModule": "kirak.core.base_module",
    "CrudEngine": "kirak.core.engine",
    "get_request_context": "kirak.core.context",
    "set_request_context": "kirak.core.context",
    "KirakException": "kirak.core.exceptions",
    "ValidationError": "kirak.core.exceptions",
    "PermissionDenied": "kirak.core.exceptions",
    "DatabaseError": "kirak.core.exceptions",
    "NotFoundError": "kirak.core.exceptions",
    "AuthenticationError": "kirak.core.exceptions",
    "ConfigurationError": "kirak.core.exceptions",
    "create_error_response": "kirak.core.error_response",
    "create_success_response": "kirak.core.error_response",
    "validate_models_config": "kirak.core.models_schema",
}

__all__ = [
    "BaseModule",
    "CrudEngine",
    "get_request_context",
    "set_request_context",
    "KirakException",
    "ValidationError",
    "PermissionDenied",
    "DatabaseError",
    "NotFoundError",
    "AuthenticationError",
    "ConfigurationError",
    "create_error_response",
    "create_success_response",
    "validate_models_config",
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
