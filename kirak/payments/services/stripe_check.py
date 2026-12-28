# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Credential check shared by the Stripe providers (stripe, stripe_connect)."""

from typing import Any, Awaitable, Callable, Dict, Optional

from kirak.core.http import GatewayError, GatewayUnavailable
from kirak.core.provider_check import (
    CHECK_INCONCLUSIVE,
    CREDENTIALS_INVALID,
    CREDENTIALS_MALFORMED,
    OFFLINE,
    PERMISSION_DENIED,
    PROVIDER_UNREACHABLE,
    CheckResult,
    ProviderCheckMixin,
)

SECRET_KEY_PREFIXES = ("sk_", "rk_")          # secret and restricted keys
TEST_KEY_PREFIXES = ("sk_test_", "rk_test_")
PUBLISHABLE_KEY_PREFIX = "pk_"
WEBHOOK_SECRET_PREFIX = "whsec_"
UNAUTHORIZED = 401
FORBIDDEN = 403


def check_keys(secret_key: str, webhook_secrets: Dict[str, Optional[str]]) -> CheckResult:
    """Offline: the key is a secret or restricted key, each webhook secret that is set looks
    like one, and the key's mode."""
    if secret_key.startswith(PUBLISHABLE_KEY_PREFIX):
        return CheckResult.failed(CREDENTIALS_MALFORMED, "secret_key is a publishable key (pk_); use a secret "
                                                         "(sk_) or restricted (rk_) key", layer=OFFLINE)
    if not secret_key.startswith(SECRET_KEY_PREFIXES):
        return CheckResult.failed(CREDENTIALS_MALFORMED, "secret_key does not start with sk_ or rk_", layer=OFFLINE)
    for name, value in webhook_secrets.items():
        if value and not value.startswith(WEBHOOK_SECRET_PREFIX):
            return CheckResult.failed(CREDENTIALS_MALFORMED, f"{name} does not start with {WEBHOOK_SECRET_PREFIX}",
                                      layer=OFFLINE)
    return ProviderCheckMixin._mode_result(secret_key.startswith(TEST_KEY_PREFIXES), "secret_key")


def _stripe_code(error: GatewayError) -> str:
    """Stripe's own error code from the body classify kept, e.g. api_key_expired."""
    body = error.details.get("body")
    if isinstance(body, dict):
        return str((body.get("error") or {}).get("code") or "")
    return ""


async def check_call(fetch: Callable[[], Awaitable[Any]], what: str) -> CheckResult:
    """Live: run one read-only API call. what says what it reads, e.g. "the balance"."""
    try:
        await fetch()
    except GatewayUnavailable as exc:
        # No status means no answer arrived at all: a timeout or a transport failure. A 429 or a
        # 5xx did answer, so the key may well be fine and the check is inconclusive, not failed.
        status = exc.details.get("status")
        if status is None:
            return CheckResult.failed(PROVIDER_UNREACHABLE, "Could not reach Stripe")
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"Stripe answered HTTP {status}",
                                      provider_code=_stripe_code(exc) or f"http_{status}")
    except GatewayError as exc:
        status = exc.details.get("status")
        if status == UNAUTHORIZED:
            return CheckResult.failed(CREDENTIALS_INVALID, "Stripe rejected the secret key")
        if status == FORBIDDEN:
            # The key authenticated: a restricted key without this one permission may still hold
            # the ones Kirak uses, so this is not proof of failure.
            return CheckResult.warning(PERMISSION_DENIED, f"The key is valid but may not read {what}; a restricted "
                                                          "key needs every permission Kirak uses")
        return CheckResult.unverified(CHECK_INCONCLUSIVE, f"Stripe answered HTTP {status}",
                                      provider_code=_stripe_code(exc) or f"http_{status}")
    return CheckResult.ok(f"Stripe accepted the secret key (read {what})")
