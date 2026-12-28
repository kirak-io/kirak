"""Tests for kirak/scheduler/cron.py -- CronExpression, next_run, is_due."""
import time
from datetime import datetime, timezone

import pytest

from kirak.scheduler.cron import CronExpression, is_due, next_run, prev_run, validate_expression


# ---------------------------------------------------------------------------
# CronExpression parsing
# ---------------------------------------------------------------------------


class TestCronExpressionParsing:
    def test_rejects_fewer_than_5_fields(self):
        with pytest.raises(ValueError, match="5 fields"):
            CronExpression("* * * *")

    def test_rejects_more_than_5_fields(self):
        with pytest.raises(ValueError, match="5 fields"):
            CronExpression("* * * * * *")

    def test_wildcard_covers_full_range_for_minutes(self):
        expr = CronExpression("* * * * *")
        assert len(expr.minutes) == 60

    def test_wildcard_covers_full_range_for_hours(self):
        expr = CronExpression("* * * * *")
        assert len(expr.hours) == 24

    def test_exact_value_parsed(self):
        expr = CronExpression("30 9 * * *")
        assert 30 in expr.minutes
        assert 9 in expr.hours
        assert len(expr.minutes) == 1
        assert len(expr.hours) == 1

    def test_range_parsed(self):
        expr = CronExpression("* * * * 1-5")
        assert expr.weekdays == {1, 2, 3, 4, 5}

    def test_step_parsed(self):
        expr = CronExpression("*/15 * * * *")
        assert expr.minutes == {0, 15, 30, 45}

    def test_list_parsed(self):
        expr = CronExpression("0,30 * * * *")
        assert expr.minutes == {0, 30}

    def test_range_with_step_parsed(self):
        expr = CronExpression("0-30/10 * * * *")
        assert expr.minutes == {0, 10, 20, 30}

    def test_month_range(self):
        expr = CronExpression("0 0 1 1-6 *")
        assert expr.months == {1, 2, 3, 4, 5, 6}

    @pytest.mark.parametrize("expr", [
        "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
        "* * * 0 *", "* * * 13 *", "* * * * 8", "99 99 * * *", "0-60 * * * *",
    ])
    def test_rejects_out_of_range_values(self, expr):
        with pytest.raises(ValueError, match="outside"):
            CronExpression(expr)

    def test_weekday_7_is_sunday(self):
        expr = CronExpression("0 0 * * 7")
        sunday = datetime(2026, 8, 30, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(sunday) is True

    def test_weekday_wildcard_step_does_not_add_7(self):
        assert CronExpression("* * * * 1/2").weekdays == {1, 3, 5}

    @pytest.mark.parametrize("expr", ["*/0 * * * *", "*/-1 * * * *"])
    def test_rejects_step_below_1(self, expr):
        with pytest.raises(ValueError, match="step"):
            CronExpression(expr)

    def test_rejects_reversed_range(self):
        with pytest.raises(ValueError, match="matches no value"):
            CronExpression("5-3 * * * *")


# ---------------------------------------------------------------------------
# CronExpression.matches()
# ---------------------------------------------------------------------------


class TestCronExpressionMatches:
    def _dt(self, minute=0, hour=9, day=1, month=1, weekday_iso=1):
        """Build a UTC datetime with explicit fields (weekday_iso: Mon=1 ... Sun=7)."""
        # datetime.weekday(): Mon=0 ... Sun=6
        # We find a date that matches the desired ISO weekday.
        import datetime as _dt_module
        base = _dt_module.date(2026, month, day)
        # Move to the next date with the desired weekday
        while base.weekday() != weekday_iso - 1:
            base += _dt_module.timedelta(days=1)
        return datetime(base.year, base.month, base.day, hour, minute, tzinfo=timezone.utc)

    def test_every_minute_always_matches(self):
        expr = CronExpression("* * * * *")
        dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(dt) is True

    def test_exact_time_matches(self):
        # "30 9 * * *" -- 09:30 on any day
        expr = CronExpression("30 9 * * *")
        dt = datetime(2026, 6, 15, 9, 30, tzinfo=timezone.utc)
        assert expr.matches(dt) is True

    def test_wrong_minute_does_not_match(self):
        expr = CronExpression("30 9 * * *")
        dt = datetime(2026, 6, 15, 9, 31, tzinfo=timezone.utc)
        assert expr.matches(dt) is False

    def test_wrong_hour_does_not_match(self):
        expr = CronExpression("30 9 * * *")
        dt = datetime(2026, 6, 15, 10, 30, tzinfo=timezone.utc)
        assert expr.matches(dt) is False

    def test_weekday_range_monday_to_friday(self):
        # "0 9 * * 1-5" -- 09:00 Mon-Fri. Monday = cron 1, Python weekday 0
        expr = CronExpression("0 9 * * 1-5")
        monday = datetime(2026, 8, 24, 9, 0, tzinfo=timezone.utc)  # 2026-08-24 is a Monday
        assert monday.weekday() == 0  # confirm fixture
        assert expr.matches(monday) is True

    def test_weekday_range_excludes_weekend(self):
        expr = CronExpression("0 9 * * 1-5")
        saturday = datetime(2026, 8, 29, 9, 0, tzinfo=timezone.utc)  # 2026-08-29 is Saturday
        assert saturday.weekday() == 5
        assert expr.matches(saturday) is False

    def test_sunday_cron_0_matches(self):
        # cron Sunday = 0; Python Sunday = weekday() == 6
        expr = CronExpression("0 0 * * 0")
        sunday = datetime(2026, 8, 30, 0, 0, tzinfo=timezone.utc)  # 2026-08-30 is Sunday
        assert sunday.weekday() == 6
        assert expr.matches(sunday) is True

    def test_first_of_month(self):
        expr = CronExpression("0 0 1 * *")
        dt = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(dt) is True

    def test_not_first_of_month(self):
        expr = CronExpression("0 0 1 * *")
        dt = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(dt) is False

    def test_specific_month_matches(self):
        expr = CronExpression("0 0 1 1 *")  # midnight Jan 1st
        dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(dt) is True

    def test_specific_month_no_match(self):
        expr = CronExpression("0 0 1 1 *")
        dt = datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(dt) is False


# ---------------------------------------------------------------------------
# dom/dow OR semantics (POSIX)
# ---------------------------------------------------------------------------


class TestDomDowOr:
    """POSIX: when both dom and dow are non-*, they are ORed, not ANDed."""

    def test_monday_not_first_matches_on_dow(self):
        # 2026-10-19 is a Monday but not the 1st; "0 0 1 * 1" should still match
        expr = CronExpression("0 0 1 * 1")
        monday = datetime(2026, 10, 19, 0, 0, tzinfo=timezone.utc)
        assert monday.weekday() == 0  # confirm Monday
        assert expr.matches(monday) is True

    def test_first_not_monday_matches_on_dom(self):
        # 2026-11-01 is a Sunday (1st of month); "0 0 1 * 1" should still match
        expr = CronExpression("0 0 1 * 1")
        first = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        assert first.weekday() == 6  # confirm Sunday
        assert expr.matches(first) is True

    def test_neither_dom_nor_dow_does_not_match(self):
        # 2026-10-13 is a Tuesday and not the 1st; should not match "0 0 1 * 1"
        expr = CronExpression("0 0 1 * 1")
        tuesday = datetime(2026, 10, 13, 0, 0, tzinfo=timezone.utc)
        assert tuesday.weekday() == 1  # confirm Tuesday
        assert expr.matches(tuesday) is False

    def test_dom_star_uses_and_not_or(self):
        # "0 0 * * 1" -- dow only; a non-Monday must not match
        expr = CronExpression("0 0 * * 1")
        tuesday = datetime(2026, 10, 13, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(tuesday) is False

    def test_dow_star_uses_and_not_or(self):
        # "0 0 1 * *" -- dom only; a non-1st Monday must not match
        expr = CronExpression("0 0 1 * *")
        monday_not_first = datetime(2026, 10, 19, 0, 0, tzinfo=timezone.utc)
        assert expr.matches(monday_not_first) is False

    def test_next_run_uses_or_semantics(self):
        # After 00:01 on 2026-10-12 (Monday), next "0 0 1 * 1" is 2026-10-19 (Monday)
        after = int(datetime(2026, 10, 12, 0, 1, tzinfo=timezone.utc).timestamp())
        result = next_run("0 0 1 * 1", after)
        assert result == int(datetime(2026, 10, 19, 0, 0, tzinfo=timezone.utc).timestamp())

    def test_prev_run_uses_or_semantics(self):
        # At 00:01 on 2026-10-12 (Monday), prev "0 0 1 * 1" is 2026-10-12 00:00 (Monday)
        at = int(datetime(2026, 10, 12, 0, 1, tzinfo=timezone.utc).timestamp())
        result = prev_run("0 0 1 * 1", at)
        assert result == int(datetime(2026, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp())


# ---------------------------------------------------------------------------
# next_run
# ---------------------------------------------------------------------------


class TestNextRun:
    def test_next_run_returns_future_timestamp(self):
        # "* * * * *" -- every minute; next run is always within 60 s
        after = 1_000_000  # arbitrary epoch
        result = next_run("* * * * *", after)
        assert result > after
        assert result <= after + 60

    def test_next_run_is_on_minute_boundary(self):
        after = 1_000_000
        result = next_run("* * * * *", after)
        assert result % 60 == 0

    def test_next_run_skips_to_correct_hour(self):
        # Midnight 2026-01-01 UTC as baseline
        midnight = int(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp())
        # "0 9 * * *" -- next 09:00 UTC
        result = next_run("0 9 * * *", midnight)
        dt = datetime.fromtimestamp(result, tz=timezone.utc)
        assert dt.hour == 9
        assert dt.minute == 0

    def test_invalid_expression_raises_value_error(self):
        with pytest.raises(ValueError):
            next_run("not valid", 0)

    def test_yearly_expression_is_exact_and_fast(self):
        after = int(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp())
        started = time.perf_counter()
        result = next_run("30 14 1 1 *", after)
        assert time.perf_counter() - started < 0.05
        assert result == int(datetime(2026, 1, 1, 14, 30, tzinfo=timezone.utc).timestamp())
        assert next_run("30 14 1 1 *", result) == int(
            datetime(2027, 1, 1, 14, 30, tzinfo=timezone.utc).timestamp()
        )

    def test_date_hour_and_minute_all_must_match(self):
        after = int(datetime(2026, 8, 24, 10, 0, tzinfo=timezone.utc).timestamp())  # Monday
        result = next_run("15 9 * * 1", after)
        assert result == int(datetime(2026, 8, 31, 9, 15, tzinfo=timezone.utc).timestamp())

    def test_impossible_expression_raises_quickly(self):
        started = time.perf_counter()
        with pytest.raises(ValueError, match="2 years"):
            next_run("0 0 31 2 *", 0)
        assert time.perf_counter() - started < 0.1


class TestValidateExpression:
    def test_accepts_a_normal_expression(self):
        validate_expression("0 9 * * 1-5")

    def test_rejects_an_expression_that_never_fires(self):
        with pytest.raises(ValueError, match="2 years"):
            validate_expression("0 0 31 2 *")

    def test_rejects_bad_syntax(self):
        with pytest.raises(ValueError, match="5 fields"):
            validate_expression("* * *")


# ---------------------------------------------------------------------------
# is_due
# ---------------------------------------------------------------------------


class TestIsDue:
    def test_returns_true_when_next_run_is_within_window(self):
        # "* * * * *" fires every minute; 90 s window always includes a fire
        now = 1_000_060
        last = 1_000_000
        assert is_due("* * * * *", last, now) is True

    def test_returns_false_when_next_run_is_beyond_now(self):
        # "0 9 * * *" -- 09:00; last fired just before 09:00, now is still before next 09:00
        base = int(datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc).timestamp())
        last = base  # fired at 09:00 today
        now = base + 30  # 30 s later -- next fire is 09:00 tomorrow
        assert is_due("0 9 * * *", last, now) is False

    def test_returns_false_for_invalid_expression(self):
        assert is_due("not a cron", 0, 9_999_999) is False

    def test_never_fired_before_counts_as_due(self):
        # last_run=0 means "never" -- next_run from epoch 0 is always <= any reasonable now
        now = int(datetime(2026, 1, 1, 9, 1, tzinfo=timezone.utc).timestamp())
        assert is_due("* * * * *", 0, now) is True
