# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The fixed rate limits of the module's routes and operations. They are security limits,
so rate_limit.default_* does not change them. Counter keys carry the `integrations:` prefix."""
from typing import Any, Optional

from fastapi.responses import JSONResponse

from kirak.core.exceptions import KirakException
from kirak.core.utils.crud_rate_limit import enforce_rate_limit

WINDOW_SECONDS = 60
PREFIX = "integrations"
CONNECT_PER_USER = 20
CONNECT_PER_IP = 20
KEY_PER_USER = 10
DISCONNECT_PER_USER = 20
CHECK_PER_USER = 10
WEBHOOK_PER_IP = 300


async def exceeded(module: Any, key: str, limit: int) -> Optional[JSONResponse]:
    """The 429 response when the counter is over its limit, else None. Routes return it as it is."""
    response, _ = await enforce_rate_limit(f"{PREFIX}:{key}", limit, WINDOW_SECONDS, db=module.db)
    return response


async def enforce(module: Any, key: str, limit: int) -> None:
    """Refuse an operation past its limit, with INTEGRATION_RATE_LIMITED (429)."""
    if await exceeded(module, key, limit) is not None:
        raise KirakException("Too many requests. Wait a minute and try again.",
                             code="INTEGRATION_RATE_LIMITED", status_code=429)
