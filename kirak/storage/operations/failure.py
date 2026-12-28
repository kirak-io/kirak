# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The error an operation raises when its storage backend fails."""

from typing import Any

from kirak.core.exceptions import KirakException
from kirak.core.http import provider_error

STORAGE_ERROR = "STORAGE_ERROR"


def provider_failure(provider: Any, message: str, exc: Exception) -> KirakException:
    """The public provider error: 502 when the backend is down or refuses Kirak's credentials or
    settings, 400 when it refused the request, 500 for anything else; details name the instance
    and, when the backend gave one, its own error code, so an operator sees the cause (rejected
    credentials, a missing bucket) without the server logs."""
    code = provider.error_code(exc)
    if code:
        message = f"{message}: {provider.CHECK_LABEL or provider.TYPE_NAME} answered {code}"
    return provider_error(STORAGE_ERROR, provider.error_kind(exc), reason=message,
                          provider=provider.instance_name, provider_code=code)
