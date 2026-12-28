# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
kirak.auth.social -- social-core integration layer.

Provides:
- FastAPIStrategy: FastAPI request data and kirak.json settings for social-core
- KirakStorage: what social-core stores during the provider part (no accounts)
- pipeline.social_identity: the pipeline's last step, who the provider says the user is
- accounts.sign_in: the account part (find, link or create the user), async
- check_social_backend: whether a backend's client id and secret work

The three names import social-core when first used, not with the package: the auth router imports
redirect.py from here for every app, and an app without a social provider never needs social-core
(startup memory).
"""

from importlib import import_module
from typing import Any

_LAZY = {
    "FastAPIStrategy": ".strategy",
    "KirakStorage": ".storage",
    "check_social_backend": ".check",
}


def __getattr__(name: str) -> Any:
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(_LAZY[name], __name__), name)


__all__ = [
    "check_social_backend",
    "FastAPIStrategy",
    "KirakStorage",
]
