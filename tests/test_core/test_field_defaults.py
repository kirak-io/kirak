# SPDX-License-Identifier: Apache-2.0
"""A create fills in every default the model declares, falsy ones too ({}, [], 0,
False, ""), and each record gets its own copy of a {} or [] default."""
from kirak.core.utils.model_manager import ModelManager

MODEL = {"schema": {
    "settings": {"type": "json", "default": {}},
    "tags": {"type": "multiselect", "default": []},
    "count": {"type": "integer", "default": 0},
    "active": {"type": "boolean", "default": False},
    "note": {"type": "string", "default": ""},
    "title": {"type": "string"},
}}


def test_falsy_defaults_are_filled_in():
    data = ModelManager.add_system_fields(MODEL, {"title": "a"}, action="create")
    assert data == {"title": "a", "settings": {}, "tags": [], "count": 0, "active": False, "note": ""}


def test_a_sent_value_wins_over_the_default():
    data = ModelManager.add_system_fields(MODEL, {"count": 5, "active": True}, action="create")
    assert (data["count"], data["active"]) == (5, True)


def test_records_do_not_share_a_mutable_default():
    first = ModelManager.add_system_fields(MODEL, {}, action="create")
    first["settings"]["x"] = 1
    first["tags"].append("y")
    second = ModelManager.add_system_fields(MODEL, {}, action="create")
    assert (second["settings"], second["tags"]) == ({}, [])
    assert MODEL["schema"]["settings"]["default"] == {}
