# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The operations' fallback for an exception a provider did not turn into a KirakException."""

from typing import Any

from kirak.core.exceptions import KirakException
from kirak.core.http import KIND_UNAVAILABLE, KIND_UNEXPECTED, GatewayError

from ..providers.base import NETWORK_ERRORS


def unexpected_error(payments: Any, code: str, label: str, error: Exception) -> KirakException:
    """A transport failure -> 502 (the gateway could not be reached), anything else ->
    500; either way a GatewayError, so the caller sees a fixed message and the
    exception's text stays in the log."""
    payments._logger.error(f"Error in {label}: {error}", exc_info=error)
    kind = KIND_UNAVAILABLE if isinstance(error, NETWORK_ERRORS) else KIND_UNEXPECTED
    return GatewayError(code, str(error), kind)
