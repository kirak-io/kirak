# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Lightweight fakes for unit-testing operation raise-sites without a live DB.

Underscore-prefixed so pytest does not collect it as a test module.
"""
from unittest.mock import MagicMock


class _FakeCursor:
    rowcount = 0  # a write that matched nothing

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *a, **k):
        return None

    async def fetchone(self):
        return None

    async def fetchall(self):
        return []


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return _FakeConn()


class _FakeDb:
    dialect = None

    def acquire(self):
        return _FakeConn()


def fake_kirak(models, rate_limit_enabled=True):
    """A MagicMock kirak with a real fake DB and the given models dict."""
    from kirak.core.manifest import RateLimitManifest
    k = MagicMock()
    k.models = models
    k.logger = MagicMock()
    k.db = _FakeDb()
    k.manifest.rate_limit = RateLimitManifest(enabled=rate_limit_enabled)
    return k
