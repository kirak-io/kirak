# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the per-request provider-call-time accumulator (provider_timing.py)."""

import pytest

import kirak.core.utils.provider_timing as provider_timing
import kirak.core.utils.query_timing as query_timing
from kirak.core.utils.provider_timing import (
    consume_provider_time,
    record_provider_time,
    reset_provider_time,
    time_provider_call,
)
from kirak.core.utils.query_timing import consume_db_time, record_db_time, reset_db_time
from kirak.middleware.request_context import clear_request_context, set_request_id


def _clear_all_stacks():
    provider_timing._provider_time._stacks.clear()
    provider_timing._provider_time._started_at.clear()
    query_timing._db_time._stacks.clear()
    query_timing._db_time._started_at.clear()


@pytest.fixture(autouse=True)
def _isolated_state():
    """Both accumulators are module-level singletons, shared across the
    whole pytest session -- clear their stacks (not just the request_id
    context) so one test's leftover frames can't leak into another's."""
    clear_request_context()
    _clear_all_stacks()
    yield
    clear_request_context()
    _clear_all_stacks()


class TestBasicAccumulation:
    def test_consume_with_nothing_recorded_returns_zero(self):
        set_request_id("r1")
        reset_provider_time()
        assert consume_provider_time() == 0.0

    def test_records_accumulate(self):
        set_request_id("r1")
        reset_provider_time()
        record_provider_time(10.0)
        record_provider_time(5.0)
        assert consume_provider_time() == 15.0

    def test_independent_per_request_id(self):
        set_request_id("r1")
        reset_provider_time()
        record_provider_time(7.0)

        set_request_id("r2")
        reset_provider_time()
        record_provider_time(2.0)
        assert consume_provider_time() == 2.0

        set_request_id("r1")
        assert consume_provider_time() == 7.0


class TestNestedDispatch:
    """provider_timing.py is wired into the same before_<op>/after_<op> pair
    as query_timing.py, so it is exposed to the identical nested-dispatch
    problem -- same fix (RequestTimeStack), same regression coverage."""

    def test_nested_reset_consume_folds_into_parent_frame(self):
        set_request_id("r1")
        reset_provider_time()
        record_provider_time(4.0)

        reset_provider_time()
        record_provider_time(5.0)
        assert consume_provider_time() == 5.0

        record_provider_time(2.0)
        assert consume_provider_time() == 11.0


class TestTimeProviderCall:
    """The nested-DB-time-subtraction wrapper helper used by
    TimedProviderMixin. Regression coverage for the double-counting bug
    of this kind: a provider call that makes its own internal DB
    write (providers route domain data through the CRUD engine via
    _kirak_* helpers) must not have that DB time double-counted into
    provider_duration_ms."""

    def test_provider_time_excludes_nested_db_time(self):
        set_request_id("r1")
        reset_db_time()
        reset_provider_time()

        db_before = 0.0  # peek_db_time() at the start of the provider call
        record_db_time(8.0)  # simulates a nested _kirak_update inside the provider call
        elapsed_ms = 20.0  # the provider method's total wall-clock time

        time_provider_call(elapsed_ms, db_before)

        assert consume_provider_time() == pytest.approx(12.0)  # 20 - 8
        assert consume_db_time() == 8.0  # still correctly attributed to db_duration_ms too

    def test_provider_time_with_no_nested_db_call_is_unreduced(self):
        set_request_id("r1")
        reset_db_time()
        reset_provider_time()

        db_before = 0.0
        # no record_db_time() call -- pure network/SDK time
        time_provider_call(15.0, db_before)

        assert consume_provider_time() == pytest.approx(15.0)

    def test_provider_time_never_goes_negative(self):
        """Defensive floor -- shouldn't be reachable given peek_db_time()
        only grows within one operation, but must fail safe if it ever is."""
        set_request_id("r1")
        reset_db_time()
        reset_provider_time()

        # Contrived: db_before larger than any subsequent delta could produce.
        time_provider_call(elapsed_ms=1.0, db_before_ms=-100.0)

        assert consume_provider_time() >= 0.0
