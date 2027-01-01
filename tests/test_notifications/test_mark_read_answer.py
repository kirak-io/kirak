# SPDX-License-Identifier: Apache-2.0
"""The described answer of the inbox's mark-read routes fits what they answer."""
import json

import pytest
from jsonschema import Draft7Validator

from kirak.core.context import as_system
from kirak.notifications.inbox import NotificationInbox
from kirak.notifications.router import _UPDATED
from tests.db_engines import sqlite_engine

SYSTEM = [{"role": "system"}]
MODELS = {"notifications": {"table": "notifications", "access": {"create": SYSTEM, "update": SYSTEM}, "schema": {
    "user_id": {"type": "string"}, "read_at": {"type": "datetime"}}}}


@pytest.mark.parametrize("unread", [0, 1, 2])
async def test_mark_all_read_fits_its_description(tmp_path, unread):
    engine = await sqlite_engine(tmp_path / "kirak.db", MODELS)
    try:
        with as_system():
            for _ in range(unread):
                await engine.create("notifications", {"user_id": "a"})
            answer = await NotificationInbox(engine).mark_all_read({"user_id": "a"})
    finally:
        await engine.db.disconnect()
    data = json.loads(json.dumps(answer["data"]))
    assert data["updated_count"] == unread
    assert [e.message for e in Draft7Validator(_UPDATED).iter_errors(data)] == []
