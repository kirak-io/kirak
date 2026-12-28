# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from kirak.core.module_registry import register_module

__all__ = ["Monitoring"]


def _factory(k):
    from .monitoring import MonitoringModule

    return MonitoringModule(db_pool=k.db, auth=k.auth, kirak_instance=k)


register_module("monitoring", _factory)


# Imported on first use: validate and catalog import light helpers of this package, and
# must not load the module (and through it the web runtime) to do it.
def __getattr__(name):
    if name == "Monitoring":
        from .monitoring import MonitoringModule
        return MonitoringModule
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
