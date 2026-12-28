# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""kirak.integrations: users connect their own accounts (OAuth 2) or save API keys."""
import json as _json
import logging as _logging
from pathlib import Path as _Path

from kirak.core.module_registry import register_module

__all__ = ["IntegrationsModule"]

_logger = _logging.getLogger("kirak.integrations")
_MODELS_PATH = _Path(__file__).parent / "integrations_models.json"


def _factory(k):
    # The module's model is merged into the CRUD engine so that its hooks and access rules apply.
    # Only an enabled module reaches this factory, so with the module off there is no table.
    models = _json.loads(_MODELS_PATH.read_text(encoding="utf-8-sig"))
    merged = dict(k._crud_engine.models)
    merged.update(models)
    k._crud_engine.models = merged
    from .integrations import IntegrationsModule

    return IntegrationsModule(db_pool=k.db, auth=k.auth, kirak=k._crud_engine, kirak_instance=k)


register_module("integrations", _factory)


# Imported on first use: validate and catalog import light helpers of this package, and
# must not load the module (and through it the web runtime) to do it.
def __getattr__(name):
    if name == "IntegrationsModule":
        from .integrations import IntegrationsModule
        return IntegrationsModule
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
