"""The rate of a register that counts up and wraps.

`CounterRateMeter` takes the readings of a counter channel in time order.
The rate between two readings is the count gained over the time between
them, taken modulo the rollover when the register went through it.
"""

from __future__ import annotations

import math
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.sensors import (
    CounterRate,
    CounterRateError,
    CounterRateMeter,
    register_stalled,
    revolutions_per_minute,
    speed_step_rpm,
)

ROLLOVER = 2**32


# ------------------------------------------------------------------ the rate


def test_the_first_reading_gives_no_rate():
    assert CounterRateMeter().observe(0.0, 100) is None


def test_two_readings_give_the_counts_gained_over_the_time_between_them():
    meter = CounterRateMeter()
    meter.observe(10.0, 100)

    assert meter.observe(70.0, 92_260) == CounterRate(
        at_s=70.0, interval_s=60.0, counts=92_160, rate=1_536.0, wrapped=False
    )


def test_each_rate_is_taken_from_the_reading_before_it():
    meter = CounterRateMeter()
    meter.observe(0.0, 0)
    meter.observe(60.0, 600)

    later = meter.observe(180.0, 840)

    assert later is not None
    assert (later.interval_s, later.counts, later.rate) == (120.0, 240, 2.0)


def test_a_register_that_did_not_move_has_a_rate_of_zero():
    meter = CounterRateMeter(rollover=ROLLOVER)
    meter.observe(0.0, 7)

    still = meter.observe(60.0, 7)

    assert still is not None
    assert (still.counts, still.rate, still.wrapped) == (0, 0.0, False)


# ------------------------------------------------------------------ the wrap


def test_a_register_that_went_through_its_rollover_gains_across_it():
    meter = CounterRateMeter(rollover=ROLLOVER)
    meter.observe(0.0, ROLLOVER - 1_000)

    wrapped = meter.observe(60.0, 91_160)

    assert wrapped is not None
    assert (wrapped.counts, wrapped.rate, wrapped.wrapped) == (92_160, 1_536.0, True)


def test_a_register_with_no_rollover_that_goes_back_is_refused():
    meter = CounterRateMeter()
    meter.observe(0.0, 500)

    with pytest.raises(CounterRateError, match="went back from 500 to 20"):
        meter.observe(60.0, 20)


def test_a_refused_reading_changes_nothing():
    meter = CounterRateMeter()
    meter.observe(0.0, 500)
    with pytest.raises(CounterRateError):
        meter.observe(60.0, 20)

    after = meter.observe(120.0, 740)

    assert after is not None
    assert (after.interval_s, after.counts) == (120.0, 240)


def test_a_reset_starts_a_new_interval():
    meter = CounterRateMeter()
    meter.observe(0.0, 500)
    meter.reset()

    assert meter.observe(60.0, 20) is None
    after = meter.observe(120.0, 80)
    assert after is not None
    assert after.rate == 1.0


@given(
    start=st.integers(min_value=0, max_value=ROLLOVER - 1),
    gains=st.lists(st.integers(min_value=0, max_value=ROLLOVER - 1), min_size=1, max_size=30),
)
def test_every_gain_below_one_rollover_is_read_back(start: int, gains: list[int]):
    meter = CounterRateMeter(rollover=ROLLOVER)
    count = start
    meter.observe(0.0, count)

    for step, gain in enumerate(gains, start=1):
        wraps = count + gain >= ROLLOVER
        count = (count + gain) % ROLLOVER
        seen = meter.observe(step * 60.0, count)
        assert seen is not None
        assert seen.counts == gain
        assert seen.wrapped is (wraps and gain > 0)
        assert seen.rate == gain / 60.0


def test_a_gain_of_a_whole_rollover_reads_as_none():
    """The limit the module states: two readings do not say how many times
    the register wrapped between them."""
    meter = CounterRateMeter(rollover=1_000)
    meter.observe(0.0, 250)

    seen = meter.observe(60.0, (250 + 1_000) % 1_000)

    assert seen is not None
    assert seen.counts == 0


# ------------------------------------------------------------- the refusals


@pytest.mark.parametrize("count", [1.5, True, "12", None])
def test_a_count_that_is_not_a_whole_number_is_refused(count):
    with pytest.raises(CounterRateError, match="a count is a whole number"):
        CounterRateMeter().observe(0.0, cast(Any, count))


def test_a_negative_count_is_refused():
    with pytest.raises(CounterRateError, match="not negative"):
        CounterRateMeter().observe(0.0, -1)


def test_a_count_at_the_rollover_is_refused():
    with pytest.raises(CounterRateError, match="at or above the rollover of 1000"):
        CounterRateMeter(rollover=1_000).observe(0.0, 1_000)


@pytest.mark.parametrize("at_s", [math.nan, math.inf, -math.inf])
def test_an_instant_that_is_not_finite_is_refused(at_s: float):
    with pytest.raises(CounterRateError, match="finite instant"):
        CounterRateMeter().observe(at_s, 1)


@pytest.mark.parametrize("at_s", [60.0, 59.0])
def test_a_reading_that_is_not_after_the_last_one_is_refused(at_s: float):
    meter = CounterRateMeter()
    meter.observe(60.0, 1)

    with pytest.raises(CounterRateError, match="not after the last one"):
        meter.observe(at_s, 2)


@pytest.mark.parametrize("rollover", [0, 1, -8, 2.5, True])
def test_a_rollover_that_is_not_a_whole_number_of_two_or_more_is_refused(rollover):
    with pytest.raises(CounterRateError, match="a rollover is a whole number of at least 2"):
        CounterRateMeter(rollover=cast(Any, rollover))


def test_a_meter_states_its_rollover():
    assert CounterRateMeter(rollover=ROLLOVER).rollover == ROLLOVER
    assert CounterRateMeter().rollover is None


# ----------------------------------------------------------------- the speed


def test_the_speed_of_a_shaft_is_its_count_rate_over_the_counts_of_a_turn():
    assert revolutions_per_minute(1_536.0, counts_per_revolution=1_024) == 90.0
    assert revolutions_per_minute(0.0, counts_per_revolution=1_024) == 0.0


def test_one_count_more_in_the_interval_is_one_step_of_speed():
    step = speed_step_rpm(60.0, counts_per_revolution=1_024)

    assert step == 60.0 / (1_024 * 60.0)
    one_more = revolutions_per_minute(92_161 / 60.0, counts_per_revolution=1_024)
    assert one_more - 90.0 == pytest.approx(step)


def test_the_step_is_a_larger_share_of_a_slow_speed():
    """Row 8 of the sensor catalog design: speed comes from the counts in an
    interval, so the resolution degrades at low speed."""
    step = speed_step_rpm(1.0, counts_per_revolution=1_024)

    assert step / 3.0 > step / 90.0
    assert speed_step_rpm(0.1, counts_per_revolution=1_024) == pytest.approx(10 * step)


@pytest.mark.parametrize("rate", [-1.0, math.nan, math.inf])
def test_a_count_rate_that_is_negative_or_not_finite_is_refused(rate: float):
    with pytest.raises(CounterRateError, match="a count rate is a finite number"):
        revolutions_per_minute(rate, counts_per_revolution=1_024)


@pytest.mark.parametrize("counts", [0, -1_024, math.nan, math.inf])
def test_counts_of_a_turn_that_are_not_above_zero_are_refused(counts: float):
    with pytest.raises(CounterRateError, match="counts_per_revolution"):
        revolutions_per_minute(1.0, counts_per_revolution=counts)
    with pytest.raises(CounterRateError, match="counts_per_revolution"):
        speed_step_rpm(60.0, counts_per_revolution=counts)


@pytest.mark.parametrize("interval_s", [0.0, -60.0, math.nan])
def test_an_interval_that_is_not_above_zero_is_refused(interval_s: float):
    with pytest.raises(CounterRateError, match="interval_s"):
        speed_step_rpm(interval_s, counts_per_revolution=1_024)


# ------------------------------------------------------- a stalled register


def _rate(counts: int, interval_s: float = 60.0) -> CounterRate:
    return CounterRate(
        at_s=interval_s,
        interval_s=interval_s,
        counts=counts,
        rate=counts / interval_s,
        wrapped=False,
    )


def test_a_register_with_no_gain_under_a_turning_shaft_is_stalled():
    assert register_stalled(_rate(0), 90.0, counts_per_revolution=1_024)


def test_a_register_that_gained_is_not_stalled():
    assert not register_stalled(_rate(1), 90.0, counts_per_revolution=1_024)
    assert not register_stalled(_rate(92_160), 90.0, counts_per_revolution=1_024)


def test_a_register_with_no_gain_under_a_still_shaft_is_not_stalled():
    assert not register_stalled(_rate(0), 0.0, counts_per_revolution=1_024)


def test_a_speed_too_slow_to_give_one_count_is_not_told_from_a_still_shaft():
    step = speed_step_rpm(60.0, counts_per_revolution=1_024)

    assert not register_stalled(_rate(0), 0.99 * step, counts_per_revolution=1_024)
    assert register_stalled(_rate(0), step, counts_per_revolution=1_024)


@pytest.mark.parametrize("reported", [-1.0, math.nan, math.inf])
def test_a_reported_speed_that_is_negative_or_not_finite_is_refused(reported: float):
    with pytest.raises(CounterRateError, match="a reported speed is a finite number"):
        register_stalled(_rate(0), reported, counts_per_revolution=1_024)
