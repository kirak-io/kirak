# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Redis key names.

Every key Kirak writes in Redis starts with kirak.json redis.key_prefix (default
"kirak"), so apps sharing one Redis database keep their keys apart:
"<prefix>:jobs:default", "<prefix>:rl:<key>", "<prefix>:ai:conv:<id>", ...

At startup each app claims its prefix ("<prefix>:owner" holds the app's base_url), so a
second app configured with the same prefix refuses to start instead of mixing its data in.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from ..exceptions import ConfigurationError

DEFAULT_KEY_PREFIX = "kirak"
OWNER_KEY = "owner"

_logger = logging.getLogger("kirak.redis")
_prefix = DEFAULT_KEY_PREFIX


def set_key_prefix(prefix: str) -> None:
    """Set the prefix for this process; Kirak calls it once kirak.json is loaded."""
    global _prefix
    _prefix = prefix


def redis_key(*parts: Any) -> str:
    """'<prefix>:<part>:<part>...'"""
    return ":".join([_prefix, *(str(part) for part in parts)])


def _refused(exc: BaseException) -> bool:
    """A Redis ACL refusal (NOPERM), as opposed to Redis being down."""
    return type(exc).__name__ == "NoPermissionError" or "NOPERM" in str(exc)


async def claim_key_prefix(client: Any, owner: Optional[str]) -> None:
    """Claim the prefix for this app, identified by its base_url (owner).

    Raises ConfigurationError when another app holds it, or when this app's Redis user may
    not use the prefix: on a Redis shared by several apps each app's user is limited to its
    own prefix by an ACL, and every call would otherwise fail. The first read checks that
    for every app; without a base_url there is no owner to claim. Any other Redis error only
    logs, as the app could start before."""
    key = redis_key(OWNER_KEY)
    try:
        current = await client.get(key)   # also proves the Redis user may use this prefix
        if not owner:
            return
        if current is None:
            if await client.set(key, owner, nx=True):
                return
            current = await client.get(key)
    except Exception as exc:
        if _refused(exc):
            raise ConfigurationError(
                f"This app's Redis user may not use the key prefix '{_prefix}' ({exc}). On a Redis "
                f"shared by several apps, each app's user is limited to its own prefix: "
                f"redis.key_prefix (kirak.json or kirak.local.json) must be that prefix."
            ) from exc
        _logger.warning("Could not check Redis key prefix '%s': %s", _prefix, exc)
        return
    if isinstance(current, bytes):
        current = current.decode()
    if current == owner:
        return
    raise ConfigurationError(
        f"Redis key prefix '{_prefix}' is used by another app ({current}). Every app on a "
        f"shared Redis needs its own redis.key_prefix in kirak.json. If this app's base_url "
        f"changed, delete the Redis key '{key}' once."
    )
