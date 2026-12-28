# SPDX-License-Identifier: Apache-2.0
"""The DEBUG line an operation writes for its request params names the keys, never the values.

The redaction filter only knows emails and secret-looking key names, so a phone number, a one-time code or
a record field written at DEBUG reached logs/kirak.log. Each operation is called with a stand-in that fails
soon after the first log line; the test reads what was logged.
"""
import logging
from unittest.mock import MagicMock

import pytest

from kirak.auth.operations.change_password import _change_password
from kirak.auth.operations.generate_verification_link import _generate_verification_link
from kirak.auth.operations.logout import _logout
from kirak.auth.operations.refresh_token import _refresh_token
from kirak.auth.operations.register import _register
from kirak.auth.operations.request_otp import _request_otp
from kirak.core.operations.count import _count
from kirak.core.operations.create import _create
from kirak.core.operations.delete import _delete
from kirak.core.operations.destroy import _destroy
from kirak.core.operations.exists import _exists
from kirak.core.operations.fetch import _fetch
from kirak.core.operations.restore import _restore
from kirak.core.operations.search import _search
from kirak.core.operations.update import _update
from kirak.core.operations.upsert import _upsert
from kirak.core.redact import payload_shape

VALUES = ("+15551234567", "482913", "123-45-6789", "hunter2 with spaces")
PARAMS = {
    "phone": VALUES[0],
    "otp": VALUES[1],
    "password": VALUES[3],
    "data": {"ssn": VALUES[2]},
    "where": {"phone": VALUES[0]},
}
OPERATIONS = [
    _count, _create, _delete, _destroy, _exists, _fetch, _restore, _search, _update, _upsert,
    _change_password, _generate_verification_link, _logout, _refresh_token, _register, _request_otp,
]


class TestPayloadShape:
    def test_a_dict_gives_its_sorted_keys(self):
        assert payload_shape({"b": 1, "a": "secret"}) == "keys=['a', 'b']"

    def test_a_list_gives_its_length(self):
        assert payload_shape(["x", "y"]) == "list of 2"
        assert payload_shape(("x",)) == "tuple of 1"

    def test_anything_else_gives_its_type(self):
        assert payload_shape(None) == "NoneType"
        assert payload_shape("secret") == "str"


@pytest.mark.parametrize("operation", OPERATIONS, ids=lambda op: op.__name__)
async def test_the_params_log_line_holds_no_values(operation, caplog):
    logger = logging.getLogger("kirak.test.lt301")
    stand_in = MagicMock()
    stand_in.logger = logger
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            await operation(stand_in, "users", dict(PARAMS), {"id": 1})
        except Exception:
            pass  # only the first log lines matter; the stand-in cannot run the rest

    messages = [record.getMessage() for record in caplog.records]
    assert any("params" in message.lower() for message in messages), "the params line was not reached"
    for value in VALUES:
        assert not any(value in message for message in messages), (operation.__name__, value)
