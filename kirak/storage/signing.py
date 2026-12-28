# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Signed URLs for the local storage provider.

A private local instance serves files only through a route that checks a signature, so a
file cannot be read by guessing its path. get_url mints the signed URL; the serve route
verifies it. The signature covers the instance name, the file path and an expiry, so a URL
minted for one file (by a caller scoped to their own prefix) cannot be edited to point at
another file or extended past its expiry.

Cloud providers do not use this: they sign with their own bucket credentials.
"""

import hmac
import logging
import os
import time
from hashlib import sha256
from typing import Optional

# Preferred key, then the JWT secret (always set when auth is enabled, which storage needs).
SIGNING_KEY_ENV = "KIRAK_STORAGE_URL_SIGNING_KEY"
FALLBACK_KEY_ENV = "KIRAK_AUTH_JWT_SECRET_KEY"

EXPIRES_PARAM = "exp"
SIGNATURE_PARAM = "sig"

logger = logging.getLogger("kirak.storage")


def signing_key() -> Optional[str]:
    """The secret used to sign local URLs, or None when neither variable is set."""
    return os.getenv(SIGNING_KEY_ENV) or os.getenv(FALLBACK_KEY_ENV) or None


def has_signing_key() -> bool:
    return signing_key() is not None


def _signature(key: str, instance: str, path: str, expires_at: int) -> str:
    message = f"{instance}\n{path.lstrip('/')}\n{expires_at}".encode()
    return hmac.new(key.encode(), message, sha256).hexdigest()


def sign(instance: str, path: str, ttl: int) -> str:
    """Build the query string (exp and sig) for a signed URL valid for ttl seconds.

    Raises RuntimeError when no signing key is configured: a private local instance must
    not fall back to serving files unprotected.
    """
    key = signing_key()
    if key is None:
        raise RuntimeError(
            f"Cannot sign a storage URL: set {SIGNING_KEY_ENV} (or {FALLBACK_KEY_ENV})"
        )
    expires_at = int(time.time()) + int(ttl)
    signature = _signature(key, instance, path, expires_at)
    return f"{EXPIRES_PARAM}={expires_at}&{SIGNATURE_PARAM}={signature}"


def verify(instance: str, path: str, expires_at: int, signature: str) -> bool:
    """True when the signature matches and has not expired."""
    key = signing_key()
    if key is None:
        return False
    if expires_at < int(time.time()):
        return False
    expected = _signature(key, instance, path, expires_at)
    return hmac.compare_digest(expected, signature or "")
