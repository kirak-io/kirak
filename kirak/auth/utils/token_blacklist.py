# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
One-time ids, recorded as used so they cannot be used twice (use_once): social sign-in
codes (`sign_in_code:<id>`) and ID token nonces (`nonce:<sha256>`), each until it expires.

Access tokens are not revoked here (see token_revocation.py).

The ids are stored in the `auth_token_blacklist` table (`kirak/auth/auth_models.json`:
`jti` unique, `expires_at`), written through the model operations so its hooks run, or in
Redis when KIRAK_REDIS_URL is set (redis_token_blacklist.py, same interface).

Nightly cleanup without Redis (run via scheduler or cron):
    DELETE FROM auth_token_blacklist WHERE expires_at < CURRENT_TIMESTAMP;
"""

import logging
import os
from datetime import datetime, timezone

from kirak.core.context import as_system
from kirak.core.exceptions import KirakException, ValidationError

_logger = logging.getLogger(__name__)

BLACKLIST_MODEL = "auth_token_blacklist"


class TokenBlacklist:
    """
    DB-backed store of used one-time ids (the auth_token_blacklist table).

    It writes through the model operations (as the system user), so the model's hooks run
    for it like for any other model. Errors propagate: use_once fails closed.
    """

    def __init__(self, kirak) -> None:
        self._kirak = kirak

    async def add_if_absent(self, jti: str, expires_at: datetime) -> bool:
        """Add a jti; False when it is already there (used for one-time ids, see use_once)."""
        if expires_at.tzinfo is not None:
            expires_at = expires_at.astimezone(timezone.utc).replace(tzinfo=None)
        try:
            with as_system():
                await self._kirak.create(BLACKLIST_MODEL, {"jti": jti, "expires_at": expires_at})
        except ValidationError:
            # jti is unique: the check before the insert, or the database for a concurrent
            # insert of the same jti, refuses it as a duplicate.
            return False
        return True


def blacklist_backend(kirak):
    """The one-time id store in use: Redis when KIRAK_REDIS_URL is set, else the database; None without either."""
    if os.getenv("KIRAK_REDIS_URL", "").strip():
        from .redis_token_blacklist import RedisTokenBlacklist
        return RedisTokenBlacklist()
    if kirak is not None:
        return TokenBlacklist(kirak)
    return None


async def use_once(kirak, jti: str, expires_at: datetime) -> bool:
    """Record a one-time id (a social sign-in code, an ID token nonce) as used: True the
    first time, False after. Fails closed with 503 AUTH_UNAVAILABLE, never "not used yet"."""
    blacklist = blacklist_backend(kirak)
    try:
        if blacklist is None:
            raise RuntimeError("no database or Redis to record one-time ids in")
        return await blacklist.add_if_absent(jti, expires_at)
    except Exception as exc:
        _logger.error("Could not record a one-time id; refusing the request: %s", exc)
        raise KirakException("Could not complete the sign-in. Please try again.",
                             code="AUTH_UNAVAILABLE", status_code=503)
