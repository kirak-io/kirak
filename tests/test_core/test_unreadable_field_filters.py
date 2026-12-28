# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""A filter, sort or grouping on a field the role cannot read is refused (403), in every
REST operation. Dropping it silently would widen an update / delete where to every row."""
import pytest

from kirak.core.exceptions import DatabaseError, PermissionDenied
from kirak.core.operations.count import _count
from kirak.core.operations.delete import _delete
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.exists import _exists
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.restore import _restore
from kirak.core.operations.search import _search
from kirak.core.operations.update import _update
from kirak.core.utils.model_manager import ModelManager
from tests.test_core._contract_helpers import fake_kirak

_OPERATIONS = ("fetch", "search", "count", "exists", "update", "delete", "destroy", "restore")
_ACCESS = {
    **{op: [{"role": "user"}, {"role": "admin"}] for op in _OPERATIONS},
    "fields": {"score": {"read": ["admin"]}},
}
_SCHEMA = {"name": {"type": "string", "searchable": True}, "score": {"type": "integer"}}
_MODELS = {
    "notes": {"table": "notes", "soft_delete": True, "schema": _SCHEMA, "access": _ACCESS},
    "hard_notes": {"table": "hard_notes", "schema": _SCHEMA, "access": _ACCESS},
}
_USER = {"id": 2, "role": "user", "token": None}
_ADMIN = {"id": 1, "role": "admin", "token": None}

_CALLS = [
    (_fetch, "notes", {"where": {"score": 5}}),
    (_fetch, "notes", {"where": {"score__gt": 4}}),
    (_fetch, "notes", {"order_by": "-score"}),
    (_fetch, "notes", {"order_by": "name,score DESC"}),
    (_search, "notes", {"where": {"score__lt": 3}, "search": "a"}),
    (_search, "notes", {"search": "a", "order_by": "score"}),
    (_count, "notes", {"where": {"score": 5}}),
    (_count, "notes", {"group_by": "score"}),
    (_exists, "notes", {"where": {"score": 5}}),
    (_update, "notes", {"where": {"score__gt": 4}, "data": {"name": "x"}}),
    (_delete, "notes", {"where": {"score": 5}}),
    (_destroy, "hard_notes", {"where": {"score": 5}}),
    (_restore, "notes", {"where": {"score": 5}, "data": {"name": "x"}}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,model,params", _CALLS)
async def test_user_is_refused(operation, model, params):
    with pytest.raises(PermissionDenied, match="score"):
        await operation(fake_kirak(_MODELS), model, params, _USER)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,model,params", _CALLS)
async def test_admin_is_not_refused(operation, model, params):
    try:
        await operation(fake_kirak(_MODELS), model, params, _ADMIN)
    except DatabaseError:
        pass  # the fake database cannot answer writes; the access check runs before it


def test_readable_and_unknown_names_pass():
    ModelManager.require_readable(_MODELS["notes"], "user", ["name", "id", "created_at", "not_a_field"])
