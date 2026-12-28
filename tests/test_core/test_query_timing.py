# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Sizmic Limited. All rights reserved.
"""Tests for the per-request DB-time accumulator (query_timing.py)."""

import pytest

import kirak.core.utils.query_timing as query_timing
from kirak.core.utils.query_timing import (
    consume_db_time,
    peek_db_time,
    record_db_time,
    reset_db_time,
)
from kirak.middleware.request_context import clear_request_context, set_request_id


@pytest.fixture(autouse=True)
def _isolated_state():
    """The accumulator is a module-level singleton, shared across the whole
    pytest session -- clear its stacks (not just the request_id context) so
    one test's leftover frames can't leak into another's, the same way
    test_hooks.py clears hooks_module._step_starts."""
    clear_request_context()
    query_timing._db_time._stacks.clear()
    query_timing._db_time._started_at.clear()
    yield
    clear_request_context()
    query_timing._db_time._stacks.clear()
    query_timing._db_time._started_at.clear()


class TestBasicAccumulation:
    def test_consume_with_nothing_recorded_returns_zero_not_none(self):
        set_request_id("r1")
        reset_db_time()
        assert consume_db_time() == 0.0

    def test_single_record_is_consumed_correctly(self):
        set_request_id("r1")
        reset_db_time()
        record_db_time(12.5)
        assert consume_db_time() == 12.5

    def test_multiple_records_sum_within_one_frame(self):
        set_request_id("r1")
        reset_db_time()
        record_db_time(3.0)
        record_db_time(4.0)
        record_db_time(0.5)
        assert consume_db_time() == pytest.approx(7.5)

    def test_consume_pops_frame_second_consume_is_empty(self):
        set_request_id("r1")
        reset_db_time()
        record_db_time(10.0)
        assert consume_db_time() == 10.0
        assert consume_db_time() == 0.0  # frame already popped

    def test_independent_per_request_id(self):
        set_request_id("r1")
        reset_db_time()
        record_db_time(5.0)

        set_request_id("r2")
        reset_db_time()
        record_db_time(9.0)

        assert consume_db_time() == 9.0  # r2's own total

        set_request_id("r1")
        assert consume_db_time() == 5.0  # r1's total untouched by r2


class TestPeek:
    def test_peek_reads_without_clearing(self):
        set_request_id("r1")
        reset_db_time()
        record_db_time(6.0)
        assert peek_db_time() == 6.0
        assert peek_db_time() == 6.0  # still there
        assert consume_db_time() == 6.0  # consume still sees the full total

    def test_peek_on_empty_stack_is_zero(self):
        set_request_id("r-never-reset")
        assert peek_db_time() == 0.0


class TestNestedDispatch:
    """Regression: a flat
    request_id-keyed dict silently drops an outer operation's DB time
    whenever a nested dispatch (e.g. Payments calling
    payments._kirak.fetch(...) internally) resets/consumes the same slot."""

    def test_nested_reset_consume_folds_into_parent_frame(self):
        set_request_id("r1")

        reset_db_time()          # outer: e.g. payments/initiate_payment
        record_db_time(4.0)      # direct DB work before the nested call

        reset_db_time()          # nested: e.g. subscriptions/fetch
        record_db_time(5.0)
        nested_total = consume_db_time()
        assert nested_total == 5.0  # nested step gets its own correct total

        record_db_time(2.0)      # direct DB work after the nested call

        outer_total = consume_db_time()
        assert outer_total == 11.0  # 4 + 5 (folded) + 2 -- not 2 (the flat-dict bug)

    def test_doubly_nested_dispatch_folds_all_the_way_up(self):
        set_request_id("r1")

        reset_db_time()      # outermost
        record_db_time(1.0)

        reset_db_time()      # middle
        record_db_time(2.0)

        reset_db_time()      # innermost
        record_db_time(3.0)
        assert consume_db_time() == 3.0   # innermost

        record_db_time(0.5)
        assert consume_db_time() == pytest.approx(5.5)  # middle: 2 + 3(folded) + 0.5

        assert consume_db_time() == pytest.approx(6.5)  # outermost: 1 + 5.5(folded)


class TestStaleFramePurge:
    def test_abandoned_frame_does_not_corrupt_a_later_operations_total(self):
        """An operation that raises never calls consume_db_time() -- its
        frame is stranded. Verify a later, unrelated operation in the same
        request_id still reports its own correct total, not a value
        corrupted by the stranded frame."""
        set_request_id("r1")

        reset_db_time()      # operation A
        record_db_time(100.0)
        # A raises here; its after_hook (consume) never runs.

        reset_db_time()      # operation B, later, same request
        record_db_time(3.0)
        assert consume_db_time() == 3.0  # not 103.0

    def test_stale_stack_is_purged_after_threshold(self, monkeypatch):
        import kirak.core.utils.query_timing as qt

        set_request_id("r-stale")
        reset_db_time()
        record_db_time(1.0)
        # A raises; frame is stranded. Simulate time passing well beyond staleness.
        monkeypatch.setattr(
            qt.time, "monotonic",
            lambda: qt._db_time._started_at["r-stale"] + qt._STALE_ENTRY_SECONDS + 1,
        )

        set_request_id("r-other")
        reset_db_time()  # any reset() call sweeps stale stacks

        assert "r-stale" not in qt._db_time._stacks
