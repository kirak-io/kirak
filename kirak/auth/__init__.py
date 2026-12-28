# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
__all__ = ["Auth"]


# Imported on first use: validate and catalog import light helpers of this package, and
# must not load the module (and through it the web runtime) to do it.
def __getattr__(name):
    if name == "Auth":
        from .auth import Auth
        return Auth
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")