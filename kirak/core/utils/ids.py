# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""
Primary keys a model's id_type gives:

    "uuid7" (default)    UUIDv7 (RFC 9562): Unix milliseconds first, so ids sort by creation time
                         and new rows land at the end of the primary key index
    "uuid"               UUIDv4: random
    "integer"            auto-increment, made by the database

Both UUID kinds are stored the same way (UUID on PostgreSQL, CHAR(36) elsewhere), so a model can
move between "uuid" and "uuid7" without a schema change: rows keep their ids, new rows get the
new kind.

A stored model set (the migration snapshot, a deploy's applied models) records every model's
id_type (with_id_types). stored_id_types reads a stored model without one as "integer", the id
column its table has: reading it as the default would write UUIDs into an integer column.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Dict, Mapping, Optional

UUID4 = "uuid"
UUID7 = "uuid7"
INTEGER_ID = "integer"
UUID_ID_TYPES = (UUID4, UUID7)
DEFAULT_ID_TYPE = UUID7

_RAND_A_MAX = 0xFFF
_lock = threading.Lock()
_last_ms = 0
_last_rand_a = 0


def id_type_of(model_config: Mapping[str, Any]) -> str:
    """The model's id_type, DEFAULT_ID_TYPE when it names none."""
    return model_config.get("id_type") or DEFAULT_ID_TYPE


def is_uuid_id(model_config: Mapping[str, Any]) -> bool:
    """Whether the model's id is a UUID Kirak generates (either kind)."""
    return id_type_of(model_config) in UUID_ID_TYPES


def with_id_types(models: Mapping[str, Any]) -> Dict[str, Any]:
    """The models, each with its id_type written out, as a stored model set keeps them."""
    return {name: {**config, "id_type": id_type_of(config)} if isinstance(config, dict) else config
            for name, config in models.items()}


def stored_id_types(models: Mapping[str, Any]) -> Dict[str, Any]:
    """A stored model set with each id_type written out; a model without one has an integer id."""
    return {name: {**config, "id_type": config.get("id_type") or INTEGER_ID} if isinstance(config, dict) else config
            for name, config in models.items()}


def parse_uuid(value: Any) -> Optional[str]:
    """value as a canonical UUID string, or None when it is not a UUID (a value from outside, such
    as a gateway's metadata, that may name nothing of ours)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return str(uuid.UUID(str(value).strip()))
    except ValueError:
        return None


def new_id(model_config: Mapping[str, Any]) -> str:
    """A new id for a UUID-keyed model, of the kind its id_type names."""
    if id_type_of(model_config) == UUID7:
        return str(uuid7())
    return str(uuid.uuid4())


def uuid7() -> uuid.UUID:
    """A UUIDv7: 48-bit Unix milliseconds, 12-bit rand_a, 62-bit rand_b. Ids made by this process
    increase strictly: within one millisecond rand_a counts up from a random start (RFC 9562
    method 1); when it runs out the timestamp moves on by a millisecond."""
    global _last_ms, _last_rand_a
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms > _last_ms:
            rand_a = int.from_bytes(os.urandom(2), "big") & 0x7FF  # room left to count up
        else:
            ms = _last_ms
            rand_a = _last_rand_a + 1
            if rand_a > _RAND_A_MAX:
                ms += 1
                rand_a = int.from_bytes(os.urandom(2), "big") & 0x7FF
        _last_ms, _last_rand_a = ms, rand_a
    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return uuid.UUID(int=value)
