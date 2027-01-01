# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Fields a before_<operation> hook wrote.

A model's write rules (access.fields) say what a caller may send. A field the caller may not
write -- a computed total_price, a seller_id taken from the product, a status the app sets --
is exactly what a before_create or before_update hook fills in. The write filter runs after
the hooks, so without this it dropped the hook's value too, and a required one made the
record impossible to create.

The hook's own fields are carried in a context variable, not in the payload, so a caller has
no way to mark its own fields as hook-written.
"""
import copy
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, FrozenSet, Iterator

from .exceptions import ValidationError

_WRITTEN: ContextVar[FrozenSet[str]] = ContextVar("kirak_hook_written_fields", default=frozenset())

# Operations whose before-hook may fill in fields of the record being written.
WRITE_OPERATIONS = frozenset({"create", "update", "upsert"})


def with_data(payload: Any) -> Any:
    """The payload with a "data" a before-hook can read: {} when the caller sent none. The
    operation then answers for the empty record; anything but a record or a list is refused."""
    if not isinstance(payload, dict):
        return payload
    data = payload.get("data")
    if data is None:
        return {**payload, "data": {}}
    if not isinstance(data, (dict, list)):
        raise ValidationError("'data' must be an object of field values, or a list of them", field="data")
    return payload


def snapshot(payload: Any) -> Any:
    """The record data a before-hook receives, to compare with what it returns."""
    return copy.deepcopy(payload.get("data")) if isinstance(payload, dict) else None


def written_fields(before: Any, payload: Any) -> FrozenSet[str]:
    """Fields the hooks added or changed between the caller's data and the hooks' result."""
    after = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(before, dict) and isinstance(after, dict):
        return _changed(before, after)
    if isinstance(before, list) and isinstance(after, list):
        fields = set()
        for i, record in enumerate(after):
            original = before[i] if i < len(before) and isinstance(before[i], dict) else {}
            if isinstance(record, dict):
                fields |= _changed(original, record)
        return frozenset(fields)
    return frozenset()


def _changed(before: dict, after: dict) -> FrozenSet[str]:
    return frozenset(k for k, v in after.items() if k not in before or before[k] != v)


@contextmanager
def hook_written(fields: FrozenSet[str]) -> Iterator[None]:
    """The operation run inside this block also accepts these fields from the hooks."""
    token = _WRITTEN.set(frozenset(fields))
    try:
        yield
    finally:
        _WRITTEN.reset(token)


def hook_written_fields() -> FrozenSet[str]:
    """Fields the current operation's before-hooks wrote (empty outside a hooked write)."""
    return _WRITTEN.get()

