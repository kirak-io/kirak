# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
from __future__ import annotations

import hashlib
import re
import secrets

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

_FORMAT_RE = re.compile(r"^[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}$")


def generate_claim_code() -> str:
    chars = "".join(secrets.choice(ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def normalize_claim_code(code: str) -> str:
    stripped = code.replace("-", "").replace(" ", "").upper()
    if len(stripped) != 8:
        raise ValueError(f"Invalid claim code length: {code!r}")
    for ch in stripped:
        if ch not in ALPHABET:
            raise ValueError(f"Invalid claim code character {ch!r} in: {code!r}")
    return stripped


def hash_claim_code(code: str) -> str:
    normalized = normalize_claim_code(code)
    return hashlib.sha256(normalized.encode("ascii")).hexdigest()


def validate_claim_code_format(code: str) -> bool:
    return bool(_FORMAT_RE.match(code))
