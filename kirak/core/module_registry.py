# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The registry of Kirak's optional modules: name -> factory(kirak_instance).

Kept out of kirak_instance so that a package can register without importing the web runtime:
`kirak validate`, `kirak catalog` and `kirak env` import helpers from these packages
(kirak.integrations.profile_files, kirak.monitoring.audit, ...) and must not load FastAPI and
the CRUD engine to do it. Kirak's _module_registry, _module_prefixes and unavailable_modules
are these same dicts.

The built-in packages are imported, and so registered, by load_builtin_modules() when an app
is created, not by `import kirak`.
"""

from __future__ import annotations

import importlib
import logging
import threading
from typing import Any, Dict, Optional

# The optional packages of Kirak; each registers its module when imported.
BUILTIN_PACKAGES = (
    "kirak.notifications",
    "kirak.payments",
    "kirak.integrations",
    "kirak.ai",
    "kirak.storage",
    "kirak.scheduler",
    "kirak.monitoring",
    "kirak.vector",
    "kirak.mcp",
)

FACTORIES: Dict[str, Any] = {}
PREFIXES: Dict[str, Optional[str]] = {}
# Optional packages that did not import, with the exception, for the startup error.
UNAVAILABLE: Dict[str, BaseException] = {}
# The AI module's AgentScope, set when kirak.ai is imported; Kirak.agent() needs it.
agent_scope_factory: Any = None

_loaded = False
# Re-entrant: a package being imported may reach code that asks for the registry again.
_load_lock = threading.RLock()

logger = logging.getLogger("kirak")


def register_module(name: str, factory: Any, default_prefix: Optional[str] = None) -> None:
    """Register a module factory so Kirak can lazy-load it on attribute access."""
    if not name.isidentifier():
        raise ValueError(f"Module name '{name}' is not a valid Python identifier")
    FACTORIES[name] = factory
    PREFIXES[name] = default_prefix


def register_agent_scope(factory: Any) -> None:
    global agent_scope_factory
    agent_scope_factory = factory


def is_missing_extra(exc: BaseException) -> bool:
    """A module's import failed because a third-party package is not installed (its extra)."""
    return isinstance(exc, ModuleNotFoundError) and (exc.name or "").split(".")[0] != "kirak"


def load_builtin_modules() -> None:
    """Import each optional package once, so it registers. A missing third-party package is an
    extra that is not installed, which is normal; any other failure is a bug in the module, so
    it is logged with its traceback."""
    global _loaded
    if _loaded:
        return
    with _load_lock:
        if _loaded:
            return
        for package in BUILTIN_PACKAGES:
            try:
                importlib.import_module(package)
            except Exception as exc:
                UNAVAILABLE[package.rsplit(".", 1)[1]] = exc
                if not is_missing_extra(exc):
                    logger.warning("Optional module %s failed to import", package, exc_info=exc)
        _loaded = True
