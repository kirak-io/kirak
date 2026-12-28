# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The PostgreSQL driver reads and writes UUID columns as strings, as MySQL's CHAR(36) does,
so a uuid field (or an id_type "uuid" primary key) serializes to JSON on both databases."""
import json
import uuid

import pytest

from kirak.core.database.drivers.postgres import _init_connection

VALUE = "0b6f1c2e-0001-4c11-9a01-aa0000000001"


class _RecordingConnection:
    def __init__(self):
        self.codecs = {}

    async def set_type_codec(self, typename, *, schema, encoder, decoder, format):
        self.codecs[typename] = {"schema": schema, "encoder": encoder, "decoder": decoder, "format": format}


@pytest.fixture
async def codecs():
    conn = _RecordingConnection()
    await _init_connection(conn)
    return conn.codecs


async def test_uuid_gets_a_text_codec(codecs):
    assert codecs["uuid"]["schema"] == "pg_catalog"
    assert codecs["uuid"]["format"] == "text"


async def test_a_uuid_column_is_read_as_a_json_serializable_string(codecs):
    value = codecs["uuid"]["decoder"](VALUE)
    assert value == VALUE
    assert json.dumps({"reference": value})


@pytest.mark.parametrize("value", [VALUE, uuid.UUID(VALUE)])
async def test_a_string_or_a_uuid_object_is_written(codecs, value):
    assert codecs["uuid"]["encoder"](value) == VALUE


async def test_timestamp_keeps_its_codec(codecs):
    assert codecs["timestamp"]["format"] == "tuple"
