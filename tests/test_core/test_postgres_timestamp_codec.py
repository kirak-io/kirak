# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""The PostgreSQL driver's TIMESTAMP codec: asyncpg's own behaviour, except that a
timezone-aware datetime is stored as UTC instead of being refused."""
from datetime import date, datetime, timedelta, timezone

import pytest

from kirak.core.database.drivers.postgres import _decode_timestamp, _encode_timestamp

IST = timezone(timedelta(hours=5, minutes=30))
NOON_UTC = datetime(2026, 9, 1, 12, 0)


class TestEncode:
    def test_a_naive_datetime_is_stored_as_it_is(self):
        assert _decode_timestamp(_encode_timestamp(NOON_UTC)) == NOON_UTC

    @pytest.mark.parametrize("aware", [NOON_UTC.replace(tzinfo=timezone.utc), datetime(2026, 9, 1, 17, 30, tzinfo=IST)])
    def test_a_timezone_aware_datetime_is_stored_as_utc(self, aware):
        assert _decode_timestamp(_encode_timestamp(aware)) == NOON_UTC

    def test_a_date_is_midnight(self):
        assert _decode_timestamp(_encode_timestamp(date(2026, 9, 1))) == datetime(2026, 9, 1)

    def test_microseconds_survive(self):
        value = datetime(1999, 12, 31, 23, 59, 59, 123456)
        assert _decode_timestamp(_encode_timestamp(value)) == value

    def test_the_epoch_is_zero(self):
        assert _encode_timestamp(datetime(2000, 1, 1)) == (0,)

    def test_asyncpgs_infinity_datetimes_round_trip(self):
        for value in (datetime(9999, 12, 31, 23, 59, 59, 999999), datetime(1, 1, 1)):
            assert _decode_timestamp(_encode_timestamp(value)) == value
        assert _encode_timestamp(datetime(9999, 12, 31, 23, 59, 59, 999999)) == (0x7FFFFFFFFFFFFFFF,)

    def test_anything_else_is_refused_as_asyncpg_does(self):
        with pytest.raises(TypeError):
            _encode_timestamp("2026-09-01T12:00:00")
