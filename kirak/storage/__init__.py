# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from kirak.core.module_registry import register_module

__all__ = ["Storage"]


def _factory(k):
    from .storage import Storage

    return Storage(auth=k.auth, kirak_instance=k)


register_module("storage", _factory)


# Imported on first use: validate and catalog import light helpers of this package, and
# must not load the module (and through it the web runtime) to do it.
def __getattr__(name):
    if name == "Storage":
        from .storage import Storage
        return Storage
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
