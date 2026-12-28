# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
AES-256-GCM for values stored at rest: social sign-in data, MFA secrets and integration credentials.

Keys come from the keyring in KIRAK_AUTH_ENCRYPTION_KEYS: comma-separated base64 keys of 32 bytes
each. The first key encrypts and every listed key decrypts, so a key is rotated by putting a new one
first (then auth's rotate_keys re-encrypts the stored values). When
the variable is unset, the key is derived from KIRAK_AUTH_JWT_SECRET_KEY, with a warning logged.

A ciphertext is "v3:<key id>:<nonce>:<ciphertext>" (base64 parts). The key id is the first 8 hex
characters of the SHA-256 of the key, so rows can be grouped by key without decrypting them.

The AAD ties a ciphertext to its row: a value copied to another row, user or integration does not
decrypt. A value that does not decrypt raises ENCRYPTION_KEY_UNKNOWN; it is never returned as empty.

Key generation (one-time):
    python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from typing import Any, Dict, List

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from kirak.core.exceptions import ConfigurationError, KirakException

KEYS_ENV = "KIRAK_AUTH_ENCRYPTION_KEYS"
JWT_SECRET_ENV = "KIRAK_AUTH_JWT_SECRET_KEY"
KEY_UNKNOWN = "ENCRYPTION_KEY_UNKNOWN"

_VERSION = "v3"
_NONCE_SIZE = 12  # 96 bits, the size AES-GCM recommends
_KEY_SIZE = 32
_KEY_ID_SIZE = 8  # hex characters
_logger = logging.getLogger(__name__)
_derived_key_warned = False


def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:_KEY_ID_SIZE]


def key_id_of(token: str) -> str:
    """The key id a stored value was encrypted with, or "" for no value."""
    return token.split(":")[1] if token else ""


def key_ids() -> List[str]:
    """The ids of the keyring's keys, in configured order: the first one encrypts."""
    return list(_keyring())


def key_known(token: str) -> bool:
    """Whether the key a stored value names is in the keyring. When it is and the value still does not
    decrypt, the value was altered or moved to another row; when it is not, the keyring changed."""
    parts = token.split(":") if token else []
    return len(parts) == 4 and parts[1] in _keyring()


def _parse_key(position: int, part: str) -> bytes:
    """Exactly 32 bytes of standard base64 (missing padding allowed). Anything else is refused: a
    truncated or mistyped key must not quietly become another key."""
    text = part.strip()
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except ValueError as exc:
        raise ConfigurationError(f"{KEYS_ENV} entry {position} is not base64") from exc
    if len(raw) != _KEY_SIZE:
        raise ConfigurationError(
            f"{KEYS_ENV} entry {position} is {len(raw)} bytes; a key is {_KEY_SIZE} bytes of base64. Generate one: "
            "python -c \"import os, base64; print(base64.b64encode(os.urandom(32)).decode())\"")
    return raw


def check_keys() -> None:
    """Raises ConfigurationError when KIRAK_AUTH_ENCRYPTION_KEYS is set but malformed, at startup
    instead of at the first encryption. Unset is allowed (the derived key, warned at first use)."""
    if os.getenv(KEYS_ENV, "").strip():
        _keyring()


def _keyring() -> Dict[str, bytes]:
    """Key id to key, in configured order. The first key is the one that encrypts."""
    global _derived_key_warned
    raw = os.getenv(KEYS_ENV, "").strip()
    if raw:
        keys = [_parse_key(position, part) for position, part in enumerate(raw.split(","), start=1)
                if part.strip()]
        if keys:
            return _index(keys)
    jwt_secret = os.getenv(JWT_SECRET_ENV, "")
    if not jwt_secret:
        raise ConfigurationError(f"Neither {KEYS_ENV} nor {JWT_SECRET_ENV} is set. "
                                 "Encrypted data cannot be stored or read.")
    if not _derived_key_warned:
        _logger.warning("%s is not set; the encryption key is derived from %s. Set %s in production.",
                        KEYS_ENV, JWT_SECRET_ENV, KEYS_ENV)
        _derived_key_warned = True
    return _index([hashlib.sha256(jwt_secret.encode("utf-8")).digest()])


def _index(keys: list) -> Dict[str, bytes]:
    index: Dict[str, bytes] = {}
    for key in keys:
        index.setdefault(key_id(key), key)
    return index


def encrypt(data: Dict[str, Any], aad: str) -> str:
    key = next(iter(_keyring().values()))
    nonce = os.urandom(_NONCE_SIZE)
    plaintext = json.dumps(data, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad.encode("utf-8"))
    parts = [_VERSION, key_id(key), base64.b64encode(nonce).decode(), base64.b64encode(ciphertext).decode()]
    return ":".join(parts)


def decrypt(token: str, aad: str) -> Dict[str, Any]:
    """The dict stored as token. No value (an empty token) gives {}. Anything else that does not
    decrypt raises ENCRYPTION_KEY_UNKNOWN: its key is not in the keyring, it is an older format, or
    it was altered or moved to another row."""
    if not token:
        return {}
    try:
        version, kid, nonce_b64, ciphertext_b64 = token.split(":")
        if version != _VERSION:
            raise ValueError(f"format {version}")
        key = _keyring()[kid]
        plaintext = AESGCM(key).decrypt(
            base64.b64decode(nonce_b64), base64.b64decode(ciphertext_b64), aad.encode("utf-8"))
    except (ValueError, KeyError, InvalidTag) as exc:
        raise KirakException(
            "The stored value cannot be decrypted with the configured keys: the key may have changed "
            f"({KEYS_ENV}), or the value was altered or moved.",
            code=KEY_UNKNOWN, status_code=500) from exc
    return json.loads(plaintext.decode("utf-8"))
