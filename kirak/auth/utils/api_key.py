# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""API key generation and verification utilities."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import zlib

_logger = logging.getLogger(__name__)
_secret_warned = False

# Key format: kirak_ + 43 random base62 chars (256 bits) + 6-char base62 CRC32 of the random
# part. The prefix lets secret scanners and people recognise a leaked key; the checksum lets
# scanners drop false matches and the server reject a mistyped key without a lookup.
API_KEY_PREFIX = "kirak_"
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_RANDOM_LENGTH = 43
_CHECKSUM_LENGTH = 6
_DISPLAY_LENGTH = len(API_KEY_PREFIX) + 8


def warn_if_secret_unset() -> None:
    """Warn once per process at startup when API keys are hashed with the JWT secret."""
    global _secret_warned
    if _secret_warned or os.getenv("KIRAK_AUTH_API_KEY_SECRET"):
        return
    _logger.warning(
        "KIRAK_AUTH_API_KEY_SECRET is not set; API keys are hashed with "
        "KIRAK_AUTH_JWT_SECRET_KEY, so rotating that secret invalidates every API key. "
        "Set a separate KIRAK_AUTH_API_KEY_SECRET in production."
    )
    _secret_warned = True


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key triple: (raw_key, key_hash, key_prefix).

    raw_key   -- shown once to the caller; never stored.
    key_hash  -- HMAC-SHA256 digest stored in auth_tokens.token_hash.
    key_prefix -- first 14 chars of raw_key kept for display/identification.
    """
    body = "".join(secrets.choice(_BASE62) for _ in range(_RANDOM_LENGTH))
    raw_key = f"{API_KEY_PREFIX}{body}{_checksum(body)}"
    key_prefix = raw_key[:_DISPLAY_LENGTH]
    key_hash = hash_api_key(raw_key)
    return raw_key, key_hash, key_prefix


def _checksum(body: str) -> str:
    value = zlib.crc32(body.encode("ascii"))
    chars = []
    for _ in range(_CHECKSUM_LENGTH):
        value, digit = divmod(value, len(_BASE62))
        chars.append(_BASE62[digit])
    return "".join(reversed(chars))


def is_well_formed_api_key(raw_key: str) -> bool:
    """True when raw_key has the prefix, length, alphabet and checksum of a generated key."""
    if not raw_key.startswith(API_KEY_PREFIX):
        return False
    rest = raw_key[len(API_KEY_PREFIX):]
    if len(rest) != _RANDOM_LENGTH + _CHECKSUM_LENGTH or any(c not in _BASE62 for c in rest):
        return False
    body, checksum = rest[:_RANDOM_LENGTH], rest[_RANDOM_LENGTH:]
    return hmac.compare_digest(_checksum(body), checksum)


def _hmac_hex(secret: str, raw_key: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_key.encode("utf-8"), digestmod=hashlib.sha256).hexdigest()


def hash_api_key(raw_key: str) -> str:
    """Return HMAC-SHA256 hex digest of raw_key.

    Keyed with KIRAK_AUTH_API_KEY_SECRET, else KIRAK_AUTH_JWT_SECRET_KEY, so the hash is
    unguessable even if the auth_tokens table is read by an attacker. A secret of its own
    means rotating the JWT secret does not invalidate every API key.
    """
    secret = os.getenv("KIRAK_AUTH_API_KEY_SECRET") or os.getenv("KIRAK_AUTH_JWT_SECRET_KEY", "")
    return _hmac_hex(secret, raw_key)


def verify_api_key(raw_key: str, stored_hash: str) -> bool:
    """Constant-time comparison of a raw key against a stored hash."""
    computed = hash_api_key(raw_key)
    return hmac.compare_digest(computed, stored_hash)
