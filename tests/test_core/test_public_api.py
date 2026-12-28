# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The names `kirak` and `kirak.core` export stay importable however the packages load them
(docs/reference/api-stability.md): `from kirak import create_kirak_app` must keep working."""
import importlib

import pytest

PACKAGES = ("kirak", "kirak.core")


@pytest.mark.parametrize("package", PACKAGES)
def test_every_exported_name_resolves(package):
    module = importlib.import_module(package)
    missing = [name for name in module.__all__ if getattr(module, name, None) is None]
    assert missing == []


@pytest.mark.parametrize("package", PACKAGES)
def test_dir_lists_every_exported_name(package):
    module = importlib.import_module(package)
    assert set(module.__all__) <= set(dir(module))


def test_from_import_of_the_documented_names():
    from kirak import (  # noqa: F401
        AuthenticationError, Caller, ConfigurationError, DatabaseError, Kirak, KirakException, NotFoundError,
        PermissionDenied, RequestContextFilter, RequestContextMiddleware, ValidationError, close_db,
        connect_to_db, create_app, create_auth_app, create_kirak_app, user_context,
    )
