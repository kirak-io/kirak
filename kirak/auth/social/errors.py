# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Which social-core failures mean the provider could not be reached, as opposed to refusing
the request. social-auth-core 6 reports both as AuthProviderError, told apart by code and status."""

from social_core.exceptions import AuthProviderError

# Transport failures, and a provider that is up but not serving: the caller should retry later.
UNREACHABLE_CODES = frozenset({"connection_failed", "timeout", "tls_error", "unavailable"})


def provider_unreachable(exc: BaseException) -> bool:
    """True for a transport failure or a 5xx answer (or one with no HTTP status at all). A 4xx is
    the request's fault, so it is not unreachable: a refused or reused code stays a 4xx."""
    if not isinstance(exc, AuthProviderError):
        return False
    return exc.code in UNREACHABLE_CODES or exc.status_code is None or exc.status_code >= 500
