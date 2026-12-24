"""The clock of an edge node: its skew, its resyncs, and the clock drift fault.

docs/design/variability-and-faults.md B.11 and C.4, and docs/design/iot-fleet.md
4.4. The first tests hold the offset of a clock with a skew and a resync
period against arithmetic done by hand. The next hold the two fault modes:
what each does to the offset, which steps it makes, and when its offset
reaches the tolerance of its answer key. Then come the refusals, the one
draw a clock takes, and the clock an edge node session reads. The last
tests are properties over drawn skews, periods, and faults: the reading
never goes back inside a clock epoch, a step and nothing else opens an
epoch, and a crossing sits on the tolerance.
"""

from __future__ import annotations

import math
import statistics
from pathlib import Path
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    BASELINE_SKEW_SIGMA_PPM,
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    RESYNC_CAUSE,
    SNTP_UNREACHABLE_MODE_ID,
    ClockFaultError,
    ClockPiece,
    ClockStep,
    ClockTrajectory,
    DeviceClock,
    DevicePlacement,
    FaultInstance,
    MessageType,
    SampleContext,
    SensorCatalog,
    ToleranceCrossing,
    catalog_fleet,
    clock_epoch_id,
    clock_skew_stream,
    clock_trajectory,
    load_sensor_catalog,
    provision_skew_ppm,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
RTD = "rtd_pt100"


class Streams:
    """The generator of a named stream of one seed."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed

    def __call__(self, stream: str) -> Any:
        return generator_for(stream, base_seed=self._seed)


def drift(
    skew_ppm: float = 5000.0,
    *,
    onset_s: float = 6 * HOUR,
    clear_s: float | None = 12 * HOUR,
    serial: int = 1,
    **more: float,
) -> FaultInstance:
    params = (("skew_ppm", skew_ppm), *more.items())
    return FaultInstance(
        f"{CLOCKDRIFT_FAULT_ID}.{serial:04d}", CLOCK_DRIFT_MODE_ID, onset_s, clear_s, params
    )


def step(
    jump_s: float = 45.0,
    *,
    onset_s: float = 6 * HOUR,
    clear_s: float | None = None,
    serial: int = 1,
    **more: float,
) -> FaultInstance:
    params = (("jump_s", jump_s), *more.items())
    return FaultInstance(
        f"{CLOCKDRIFT_FAULT_ID}.{serial:04d}", CLOCK_STEP_MODE_ID, onset_s, clear_s, params
    )


def _advance(clock: SimClock, at_s: float) -> None:
    clock.advance_to(SimInstant(round(at_s * 1_000)))


# A clock with a skew and a resync period.


def test_a_clock_with_no_skew_reads_sim_time():
    clock = clock_trajectory(until_s=DAY)

    assert clock.pieces == (ClockPiece(0.0, 0.0, 0.0, 0),)
    assert clock.steps == ()
    assert clock.crossings == ()
    for at_s in (0.0, 1.0, HOUR, DAY):
        assert clock.offset_s(at_s) == 0.0
        assert clock.device_s(at_s) == at_s
        assert clock.epoch(at_s) == 0


def test_a_skew_of_12_ppm_gains_43_ms_in_an_hour_and_a_second_in_a_day():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0)

    assert clock.offset_s(HOUR) == pytest.approx(0.0432)
    assert clock.offset_s(DAY) == pytest.approx(1.0368)
    assert clock.device_s(DAY) == pytest.approx(DAY + 1.0368)
    assert clock.steps == ()


def test_a_negative_skew_loses_time():
    clock = clock_trajectory(until_s=DAY, skew_ppm=-12.0)

    assert clock.offset_s(HOUR) == pytest.approx(-0.0432)
    assert clock.device_s(DAY) == pytest.approx(DAY - 1.0368)


def test_a_resync_takes_the_offset_out_and_opens_the_next_epoch():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR)

    # The resync at the end of the run is not taken, so a day has 23 of them.
    assert [made.at_s for made in clock.steps] == [hour * HOUR for hour in range(1, 24)]
    assert [made.epoch for made in clock.steps] == list(range(1, 24))
    for made in clock.steps:
        assert made.step_s == pytest.approx(-0.0432)
        assert made.cause == RESYNC_CAUSE
        assert made.instance_id is None
        assert clock.offset_s(made.at_s) == 0.0
    assert clock.offset_s(1.5 * HOUR) == pytest.approx(0.0216)
    assert clock.epoch(DAY) == 23


def test_at_a_step_the_clock_has_the_offset_and_the_epoch_after_it():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR)

    just_before = math.nextafter(HOUR, 0.0)
    assert clock.offset_s(just_before) == pytest.approx(0.0432)
    assert clock.epoch(just_before) == 0
    assert clock.offset_s(HOUR) == 0.0
    assert clock.epoch(HOUR) == 1


def test_a_resync_of_a_slow_clock_steps_it_forward():
    clock = clock_trajectory(until_s=DAY, skew_ppm=-250.0, resync_interval_s=6 * HOUR)

    assert [made.step_s for made in clock.steps] == pytest.approx([5.4, 5.4, 5.4])


@pytest.mark.parametrize("at_s", [-1.0, DAY + 1.0, math.nan, math.inf])
def test_a_clock_is_known_from_the_start_of_its_run_to_the_end(at_s):
    clock = clock_trajectory(until_s=DAY)

    for ask in (clock.offset_s, clock.device_s, clock.epoch):
        with pytest.raises(ClockFaultError, match="known from 0 s to 86400 s"):
            ask(at_s)


@pytest.mark.parametrize("until_s", [0.0, -1.0, math.nan, math.inf])
def test_a_run_ends_at_a_finite_instant_after_its_start(until_s):
    with pytest.raises(ClockFaultError, match="a run ends at a finite instant after 0 s"):
        clock_trajectory(until_s=until_s)


@pytest.mark.parametrize("skew_ppm", [1e6, -1e6, 2e6, math.nan, math.inf])
def test_a_clock_that_would_stop_or_run_back_is_refused(skew_ppm):
    with pytest.raises(ClockFaultError, match="skew_ppm"):
        clock_trajectory(until_s=DAY, skew_ppm=skew_ppm)


@pytest.mark.parametrize("resync_interval_s", [0.0, -HOUR, math.nan, True])
def test_a_resync_period_is_a_number_of_seconds_above_zero(resync_interval_s):
    with pytest.raises(ClockFaultError, match="resync_interval_s"):
        clock_trajectory(until_s=DAY, resync_interval_s=cast(Any, resync_interval_s))


def test_two_builds_of_one_clock_are_equal():
    def build() -> ClockTrajectory:
        return clock_trajectory(
            until_s=DAY,
            skew_ppm=7.5,
            resync_interval_s=HOUR,
            faults=[drift(), step(onset_s=14 * HOUR, serial=2)],
        )

    assert build() == build()


# The clock drift mode.


def test_a_drift_instance_sets_the_skew_while_it_is_active():
    clock = clock_trajectory(until_s=DAY, faults=[drift(5000.0)])

    assert clock.offset_s(6 * HOUR) == 0.0
    assert clock.offset_s(9 * HOUR) == pytest.approx(54.0)
    assert clock.offset_s(12 * HOUR) == pytest.approx(108.0)
    # The rate is back, and what the clock gained stays: nothing resyncs it.
    assert clock.offset_s(DAY) == pytest.approx(108.0)
    assert clock.steps == ()


def test_the_skew_of_an_instance_is_in_place_of_the_skew_of_the_device():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, faults=[drift(5000.0)])

    assert clock.offset_s(6 * HOUR) == pytest.approx(0.2592)
    # Six hours at 5,000 ppm and not at 5,012.
    assert clock.offset_s(12 * HOUR) == pytest.approx(0.2592 + 108.0)
    assert clock.offset_s(DAY) == pytest.approx(0.2592 + 108.0 + 0.5184)


def test_a_drift_instance_opens_no_epoch():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, faults=[drift()])

    assert [piece.start_s for piece in clock.pieces] == [0.0, 6 * HOUR, 12 * HOUR]
    assert [piece.skew_ppm for piece in clock.pieces] == [12.0, 5000.0, 12.0]
    assert {piece.epoch for piece in clock.pieces} == {0}


def test_the_resyncs_of_the_node_go_on_through_an_instance_that_states_no_period():
    clock = clock_trajectory(until_s=DAY, resync_interval_s=HOUR, faults=[drift(5000.0)])

    assert [made.at_s for made in clock.steps] == [hour * HOUR for hour in range(1, 24)]
    sizes = [made.step_s for made in clock.steps]
    # An hour at 5,000 ppm is 18 s, and the resync at the onset finds nothing.
    assert sizes[:6] == [0.0] * 6
    assert sizes[6:12] == pytest.approx([-18.0] * 6)
    assert sizes[12:] == [0.0] * 11


def test_the_resync_period_of_an_instance_is_counted_from_its_onset():
    fault = drift(5000.0, resync_interval_s=2 * HOUR)
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[fault])

    at = [made.at_s / HOUR for made in clock.steps]
    # The hourly resync is not taken from the onset to the clear. The instance
    # resyncs two and four hours after its onset, and the hourly one is back at
    # the clear.
    assert at == [1, 2, 3, 4, 5, 8, 10, *range(12, 24)]
    by_hour = dict(zip(at, (made.step_s for made in clock.steps), strict=True))
    assert by_hour[5] == pytest.approx(-0.0432)
    # The offset of the hour before the onset is still there.
    assert by_hour[8] == pytest.approx(-36.0432)
    assert by_hour[10] == pytest.approx(-36.0)
    assert by_hour[12] == pytest.approx(-36.0)
    assert by_hour[13] == pytest.approx(-0.0432)


def test_an_instance_that_does_not_clear_runs_to_the_end():
    clock = clock_trajectory(until_s=DAY, faults=[drift(5000.0, clear_s=None)])

    assert clock.offset_s(DAY) == pytest.approx(18 * HOUR * 0.005)


def test_an_instance_that_starts_after_the_run_ends_changes_nothing():
    late = drift(onset_s=2 * DAY, clear_s=None, auth_tolerance_s=30.0)
    clock = clock_trajectory(until_s=DAY, faults=[late])

    assert clock.pieces == (ClockPiece(0.0, 0.0, 0.0, 0),)
    assert clock.crossings == (ToleranceCrossing(late.instance_id, late.mode_id, 30.0, None),)


# The clock step mode.


def test_a_step_instance_jumps_the_clock_at_its_onset_and_opens_an_epoch():
    fault = step(45.0)
    clock = clock_trajectory(until_s=DAY, faults=[fault])

    assert clock.steps == (ClockStep(6 * HOUR, 45.0, 1, CLOCK_STEP_MODE_ID, fault.instance_id),)
    assert clock.offset_s(math.nextafter(6 * HOUR, 0.0)) == 0.0
    assert clock.offset_s(6 * HOUR) == 45.0
    assert clock.epoch(6 * HOUR) == 1
    assert clock.offset_s(DAY) == 45.0


def test_a_step_back_is_a_negative_jump():
    clock = clock_trajectory(until_s=DAY, faults=[step(-45.0)])

    assert clock.offset_s(6 * HOUR) == -45.0
    assert clock.device_s(6 * HOUR) == 6 * HOUR - 45.0


def test_the_next_resync_takes_a_jump_out():
    clock = clock_trajectory(
        until_s=DAY, resync_interval_s=4 * HOUR, faults=[step(45.0, onset_s=5 * HOUR)]
    )

    assert [(made.at_s / HOUR, made.step_s, made.epoch) for made in clock.steps] == [
        (4, 0.0, 1),
        (5, 45.0, 2),
        (8, -45.0, 3),
        (12, 0.0, 4),
        (16, 0.0, 5),
        (20, 0.0, 6),
    ]


def test_a_jump_at_the_instant_of_a_resync_stays():
    clock = clock_trajectory(
        until_s=DAY, skew_ppm=12.0, resync_interval_s=6 * HOUR, faults=[step(45.0)]
    )

    first, second = clock.steps[:2]
    assert (first.at_s, first.cause, first.epoch) == (6 * HOUR, RESYNC_CAUSE, 1)
    assert (second.at_s, second.cause, second.epoch) == (6 * HOUR, CLOCK_STEP_MODE_ID, 2)
    assert clock.offset_s(6 * HOUR) == 45.0
    assert clock.epoch(6 * HOUR) == 2


def test_a_step_instance_with_a_period_resyncs_on_it_until_it_clears():
    fault = step(45.0, clear_s=12 * HOUR, resync_interval_s=4 * HOUR)
    clock = clock_trajectory(until_s=DAY, resync_interval_s=HOUR, faults=[fault])

    at = [made.at_s / HOUR for made in clock.steps]
    assert at == [1, 2, 3, 4, 5, 6, 10, *range(12, 24)]
    assert clock.offset_s(9 * HOUR) == 45.0
    assert clock.offset_s(10 * HOUR) == 0.0


# The mode of a node that cannot reach its time server.


def sntp(
    *,
    onset_s: float = 6 * HOUR,
    clear_s: float | None = 12 * HOUR,
    serial: int = 1,
    **more: float,
) -> FaultInstance:
    return FaultInstance(
        f"{CLOCKDRIFT_FAULT_ID}.{serial:04d}",
        SNTP_UNREACHABLE_MODE_ID,
        onset_s,
        clear_s,
        tuple(more.items()),
    )


def test_a_node_with_no_time_server_takes_no_resync_while_the_instance_is_active():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[sntp()])

    # The resync at the onset is not taken, and the one at the clear is.
    assert [made.at_s / HOUR for made in clock.steps] == [1, 2, 3, 4, 5, *range(12, 24)]
    by_hour = {made.at_s / HOUR: made.step_s for made in clock.steps}
    assert by_hour[5] == pytest.approx(-0.0432)
    # Seven hours at 12 ppm, from the resync at hour 5 to the one at hour 12.
    assert by_hour[12] == pytest.approx(-0.3024)
    assert by_hour[13] == pytest.approx(-0.0432)
    assert clock.offset_s(9 * HOUR) == pytest.approx(4 * 0.0432)


def test_an_unreachable_time_server_changes_no_skew_and_opens_no_epoch():
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[sntp()])

    assert {piece.skew_ppm for piece in clock.pieces} == {12.0}
    assert clock.epoch(6 * HOUR) == clock.epoch(math.nextafter(12 * HOUR, 0.0)) == 5
    assert clock.epoch(12 * HOUR) == 6
    assert all(made.cause == RESYNC_CAUSE for made in clock.steps)


def test_a_node_that_never_resyncs_is_the_same_with_no_time_server():
    with_fault = clock_trajectory(until_s=DAY, skew_ppm=12.0, faults=[sntp()])
    without = clock_trajectory(until_s=DAY, skew_ppm=12.0)

    assert with_fault == without


def test_an_instance_that_does_not_clear_leaves_the_clock_to_run_on_to_the_end():
    clock = clock_trajectory(
        until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[sntp(clear_s=None)]
    )

    assert [made.at_s / HOUR for made in clock.steps] == [1, 2, 3, 4, 5]
    # Nineteen hours at 12 ppm.
    assert clock.offset_s(DAY) == pytest.approx(19 * 0.0432)


def test_a_node_that_gets_its_time_server_back_resyncs_on_its_own_period():
    fault = sntp(clear_s=12.5 * HOUR)
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[fault])

    # No resync is taken at the clear itself: the next one is at hour 13,
    # eight hours after the last.
    assert [made.at_s / HOUR for made in clock.steps] == [1, 2, 3, 4, 5, *range(13, 24)]
    assert clock.steps[5].step_s == pytest.approx(-8 * 0.0432)
    assert clock.offset_s(12.5 * HOUR) == pytest.approx(7.5 * 0.0432)


def test_the_skew_of_the_device_carries_an_unsynced_clock_to_the_tolerance():
    fault = sntp(auth_tolerance_s=0.25)
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[fault])

    (crossing,) = clock.crossings
    assert crossing.mode_id == SNTP_UNREACHABLE_MODE_ID
    # A quarter of a second at 12 ppm is 20,833 s after the resync at hour 5.
    assert crossing.crossed_s == pytest.approx(5 * HOUR + 0.25 / 12e-6)
    assert clock.offset_s(cast(float, crossing.crossed_s)) == pytest.approx(0.25)


def test_a_clock_with_no_skew_never_reaches_the_tolerance_however_long_it_is_unsynced():
    fault = sntp(clear_s=None, auth_tolerance_s=0.25)
    clock = clock_trajectory(until_s=30 * DAY, resync_interval_s=HOUR, faults=[fault])

    assert clock.crossings[0].crossed_s is None


@pytest.mark.parametrize("name", ["resync_interval_s", "skew_ppm", "jump_s"])
def test_an_unreachable_time_server_takes_no_parameter_but_a_tolerance(name):
    with pytest.raises(
        ClockFaultError,
        match="a sntp_unreachable instance takes no parameter of its own and may take "
        "auth_tolerance_s",
    ):
        clock_trajectory(until_s=DAY, faults=[sntp(**cast(Any, {name: 100.0}))])


def test_a_drift_may_follow_an_unreachable_time_server_at_the_instant_it_clears():
    faults = [sntp(clear_s=9 * HOUR), drift(5000.0, onset_s=9 * HOUR, clear_s=10 * HOUR, serial=2)]
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=faults)

    # The resync at hour 9 is taken: the first instance has cleared, and the
    # second states no period of its own.
    assert clock.offset_s(9 * HOUR) == 0.0
    assert clock.offset_s(math.nextafter(10 * HOUR, 0.0)) == pytest.approx(18.0)


# The instant the offset reaches the tolerance.


def test_a_drift_from_no_offset_crosses_at_the_tolerance_over_the_skew():
    fault = drift(5000.0, auth_tolerance_s=30.0)
    clock = clock_trajectory(until_s=DAY, faults=[fault])

    (crossing,) = clock.crossings
    assert (crossing.instance_id, crossing.mode_id) == (fault.instance_id, CLOCK_DRIFT_MODE_ID)
    assert crossing.fault_id == CLOCKDRIFT_FAULT_ID
    assert crossing.auth_tolerance_s == 30.0
    # 30 s at 5,000 ppm is 6,000 s.
    assert crossing.crossed_s == pytest.approx(6 * HOUR + 6000.0)
    assert clock.offset_s(cast(float, crossing.crossed_s)) == pytest.approx(30.0)


def test_a_clock_that_loses_time_crosses_as_one_that_gains_it_does():
    clock = clock_trajectory(until_s=DAY, faults=[drift(-5000.0, auth_tolerance_s=30.0)])

    (crossing,) = clock.crossings
    assert crossing.crossed_s == pytest.approx(6 * HOUR + 6000.0)
    assert clock.offset_s(cast(float, crossing.crossed_s)) == pytest.approx(-30.0)


def test_a_crossing_counts_the_offset_the_clock_had_at_the_onset():
    fault = drift(5000.0, resync_interval_s=2 * HOUR, auth_tolerance_s=30.0)
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, resync_interval_s=HOUR, faults=[fault])

    (crossing,) = clock.crossings
    # The clock is 43.2 ms ahead at the onset, which is 8.64 s less to wait.
    assert crossing.crossed_s == pytest.approx(6 * HOUR + 6000.0 - 8.64)


def test_a_resync_that_comes_first_leaves_the_tolerance_never_reached():
    fault = drift(5000.0, resync_interval_s=HOUR, auth_tolerance_s=30.0)
    clock = clock_trajectory(until_s=DAY, faults=[fault])

    # An hour at 5,000 ppm is 18 s.
    assert clock.crossings == (ToleranceCrossing(fault.instance_id, fault.mode_id, 30.0, None),)


def test_a_later_stretch_of_one_instance_can_cross_when_the_first_does_not():
    quick = drift(5000.0, clear_s=None, resync_interval_s=HOUR, auth_tolerance_s=30.0)
    slow = drift(5000.0, clear_s=None, resync_interval_s=2 * HOUR, auth_tolerance_s=30.0)

    assert clock_trajectory(until_s=DAY, faults=[quick]).crossings[0].crossed_s is None
    crossed_s = clock_trajectory(until_s=DAY, faults=[slow]).crossings[0].crossed_s
    assert crossed_s == pytest.approx(6 * HOUR + 6000.0)


def test_an_instance_that_clears_first_never_crosses():
    fault = drift(5000.0, clear_s=6 * HOUR + 5999.0, auth_tolerance_s=30.0)

    assert clock_trajectory(until_s=DAY, faults=[fault]).crossings[0].crossed_s is None


def test_a_run_that_ends_first_never_crosses():
    fault = drift(5000.0, clear_s=None, auth_tolerance_s=30.0)

    assert (
        clock_trajectory(until_s=6 * HOUR + 5999.0, faults=[fault]).crossings[0].crossed_s is None
    )
    crossed_s = clock_trajectory(until_s=6 * HOUR + 6001.0, faults=[fault]).crossings[0].crossed_s
    assert crossed_s == pytest.approx(6 * HOUR + 6000.0)


def test_a_jump_as_large_as_the_tolerance_crosses_at_the_onset():
    clock = clock_trajectory(until_s=DAY, faults=[step(-45.0, auth_tolerance_s=30.0)])

    assert clock.crossings[0].crossed_s == 6 * HOUR
    assert clock_trajectory(until_s=DAY, faults=[step(30.0, auth_tolerance_s=30.0)]).crossings[
        0
    ].crossed_s == (6 * HOUR)


def test_a_smaller_jump_crosses_when_the_skew_of_the_device_carries_it_there():
    still = clock_trajectory(until_s=3 * DAY, faults=[step(20.0, auth_tolerance_s=30.0)])
    assert still.crossings[0].crossed_s is None

    fault = step(20.0, onset_s=10_000.0, auth_tolerance_s=30.0)
    moving = clock_trajectory(until_s=3 * DAY, skew_ppm=100.0, faults=[fault])
    # One second ahead at the onset, 21 s after the jump, and 9 s more at 100 ppm.
    assert moving.crossings[0].crossed_s == pytest.approx(100_000.0)


def test_an_instance_with_no_tolerance_has_no_crossing_and_the_rest_are_in_order_of_onset():
    faults = [
        drift(onset_s=18 * HOUR, clear_s=20 * HOUR, serial=3, auth_tolerance_s=30.0),
        drift(onset_s=2 * HOUR, clear_s=4 * HOUR, serial=1, auth_tolerance_s=10.0),
        step(onset_s=8 * HOUR, clear_s=9 * HOUR, serial=2),
    ]
    clock = clock_trajectory(until_s=DAY, resync_interval_s=6 * HOUR, faults=faults)

    assert [crossing.instance_id for crossing in clock.crossings] == [
        f"{CLOCKDRIFT_FAULT_ID}.0001",
        f"{CLOCKDRIFT_FAULT_ID}.0003",
    ]
    assert clock.crossings[0].crossed_s == pytest.approx(2 * HOUR + 2000.0)
    # The resync at hour 18 falls at the onset, so the third starts from zero.
    assert clock.crossings[1].crossed_s == pytest.approx(18 * HOUR + 6000.0)


# What is refused.


@pytest.mark.parametrize("mode_id", ["rtc_corrupt", "link_flap"])
def test_a_mode_that_is_not_built_is_refused_with_the_three_that_are(mode_id):
    fault = FaultInstance("F-DEV-CLOCKDRIFT.0001", mode_id, HOUR, None, (("skew_ppm", 1.0),))

    with pytest.raises(
        ClockFaultError, match="one of clock_drift_ppm, clock_step, sntp_unreachable"
    ):
        clock_trajectory(until_s=DAY, faults=[fault])


def test_each_mode_takes_its_own_parameter_and_not_the_other():
    with pytest.raises(ClockFaultError, match="a clock_drift_ppm instance takes skew_ppm"):
        clock_trajectory(until_s=DAY, faults=[drift(jump_s=45.0)])
    with pytest.raises(ClockFaultError, match="a clock_step instance takes jump_s"):
        clock_trajectory(until_s=DAY, faults=[step(skew_ppm=5000.0)])
    bare = FaultInstance("F-DEV-CLOCKDRIFT.0001", CLOCK_STEP_MODE_ID, HOUR)
    with pytest.raises(ClockFaultError, match="gives none"):
        clock_trajectory(until_s=DAY, faults=[bare])
    with pytest.raises(ClockFaultError, match="gives n_devices, skew_ppm"):
        clock_trajectory(until_s=DAY, faults=[drift(n_devices=3)])


@pytest.mark.parametrize("jump_s", [0.0, math.nan, math.inf, True, "45"])
def test_a_jump_is_a_finite_number_that_is_not_zero(jump_s):
    with pytest.raises(ClockFaultError, match="jump_s"):
        clock_trajectory(until_s=DAY, faults=[step(cast(Any, jump_s))])


@pytest.mark.parametrize("skew_ppm", [1e6, -1e6, math.nan, None])
def test_the_skew_of_an_instance_leaves_the_clock_running_forward(skew_ppm):
    with pytest.raises(ClockFaultError, match="skew_ppm"):
        clock_trajectory(until_s=DAY, faults=[drift(cast(Any, skew_ppm))])


@pytest.mark.parametrize("name", ["resync_interval_s", "auth_tolerance_s"])
@pytest.mark.parametrize("value", [0.0, -1.0, math.inf])
def test_a_period_and_a_tolerance_are_above_zero(name, value):
    with pytest.raises(ClockFaultError, match=name):
        clock_trajectory(until_s=DAY, faults=[drift(**{name: value})])


def test_an_instance_that_starts_before_the_run_is_refused():
    with pytest.raises(ClockFaultError, match="before the run does"):
        clock_trajectory(until_s=DAY, faults=[drift(onset_s=-1.0)])


def test_one_clock_has_one_clock_fault_at_a_time():
    first = drift(onset_s=2 * HOUR, clear_s=6 * HOUR, serial=1)
    inside = step(onset_s=5 * HOUR, serial=2)
    with pytest.raises(ClockFaultError, match=r"0001 is still active when .*0002 starts"):
        clock_trajectory(until_s=DAY, faults=[inside, first])

    open_ended = drift(onset_s=2 * HOUR, clear_s=None, serial=1)
    with pytest.raises(ClockFaultError, match="one clock has one clock fault at a time"):
        clock_trajectory(until_s=DAY, faults=[open_ended, step(onset_s=20 * HOUR, serial=2)])


def test_an_instance_may_start_at_the_instant_the_one_before_it_clears():
    first = drift(5000.0, onset_s=2 * HOUR, clear_s=6 * HOUR, serial=1)
    second = drift(-5000.0, onset_s=6 * HOUR, clear_s=10 * HOUR, serial=2)
    clock = clock_trajectory(until_s=DAY, skew_ppm=12.0, faults=[second, first])

    assert clock.offset_s(6 * HOUR) == pytest.approx(0.0864 + 72.0)
    assert clock.offset_s(10 * HOUR) == pytest.approx(0.0864)
    assert clock.pieces[-1].skew_ppm == 12.0


def test_two_instances_of_one_id_are_refused():
    twins = [drift(onset_s=HOUR, clear_s=2 * HOUR), drift(onset_s=3 * HOUR, clear_s=4 * HOUR)]

    with pytest.raises(ClockFaultError, match="share an instance id"):
        clock_trajectory(until_s=DAY, faults=twins)


# The one draw a clock takes.


def test_the_skew_stream_is_the_one_the_design_names():
    assert clock_skew_stream("line-01") == "provision.device.line-01.clock_skew_ppm"


def test_the_skew_of_a_clock_is_one_draw_of_normal_0_12_from_its_stream():
    drawn = provision_skew_ppm(Streams(), "line-01")

    rng = generator_for("provision.device.line-01.clock_skew_ppm", base_seed=SEED)
    assert BASELINE_SKEW_SIGMA_PPM == 12.0
    assert drawn == float(rng.normal(0.0, 12.0))
    assert provision_skew_ppm(Streams(), "line-01") == drawn
    assert provision_skew_ppm(Streams(), "line-02") != drawn
    assert provision_skew_ppm(Streams(SEED + 1), "line-01") != drawn


def test_two_thousand_clocks_of_one_seed_have_the_spread_the_design_gives():
    skews = [provision_skew_ppm(Streams(), f"line-{serial:04d}") for serial in range(2000)]

    assert statistics.fmean(skews) == pytest.approx(-0.204, abs=0.001)
    assert statistics.stdev(skews) == pytest.approx(12.05, abs=0.01)


def test_a_clock_epoch_id_is_the_device_and_the_count_of_its_epochs():
    assert clock_epoch_id("portal-dock3-a", 3) == "portal-dock3-a:3"


# The clock an edge node reads.


def test_a_device_clock_reads_the_clock_of_the_run_moved_by_the_offset():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, clock_trajectory(until_s=DAY, skew_ppm=5000.0))

    assert believed.clock is run
    assert believed.tick_hz == 1_000
    assert int(believed.now()) == 0
    _advance(run, 1800.0)
    assert believed.offset_s() == pytest.approx(9.0)
    assert int(believed.now()) == 1_809_000
    assert int(believed.timeout(500)) == 1_809_500
    assert believed.epoch() == 0


def test_a_reading_is_rounded_to_the_nearest_tick():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, clock_trajectory(until_s=DAY, skew_ppm=5000.0))

    # 17.999995 s ahead is 17,999.995 ticks.
    run.advance_to(SimInstant(3_599_999))
    assert int(believed.now()) == 3_617_999


def test_a_fast_clock_reads_an_earlier_instant_after_its_resync():
    run = SimClock(tick_hz=1_000)
    trajectory = clock_trajectory(until_s=DAY, skew_ppm=5000.0, resync_interval_s=HOUR)
    believed = DeviceClock(run, trajectory)

    run.advance_to(SimInstant(3_599_999))
    before = int(believed.now())
    run.advance_to(SimInstant(3_600_000))
    after = int(believed.now())

    assert (before, after) == (3_617_999, 3_600_000)
    assert believed.epoch() == 1
    assert believed.trajectory is trajectory


def test_a_slow_clock_reads_a_later_instant_after_its_resync():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(
        run, clock_trajectory(until_s=DAY, skew_ppm=-5000.0, resync_interval_s=HOUR)
    )

    run.advance_to(SimInstant(3_599_999))
    before = int(believed.now())
    run.advance_to(SimInstant(3_600_000))

    assert before == 3_581_999
    assert int(believed.now()) == 3_600_000


def test_a_reading_before_tick_zero_is_refused():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, clock_trajectory(until_s=DAY, faults=[step(-45.0, onset_s=30.0)]))

    _advance(run, 30.0)
    with pytest.raises(ClockFaultError, match="-15000 ticks at 30 s, before tick zero"):
        believed.now()


def test_a_reading_past_the_end_of_the_trajectory_is_refused():
    run = SimClock(tick_hz=1_000)
    believed = DeviceClock(run, clock_trajectory(until_s=HOUR))

    _advance(run, HOUR + 1.0)
    with pytest.raises(ClockFaultError, match="known from 0 s to 3600 s"):
        believed.now()


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(SHIPPED)


def test_a_session_stamps_its_payloads_with_the_time_its_node_believes(catalog):
    run = SimClock(tick_hz=1_000)
    fast = DeviceClock(
        run, clock_trajectory(until_s=DAY, skew_ppm=5000.0, resync_interval_s=5000.0)
    )
    placements = [
        DevicePlacement("m01-temp", RTD, "line-01"),
        DevicePlacement("m02-temp", RTD, "line-02"),
    ]
    true_node, fast_node = catalog_fleet(
        catalog,
        GROUP,
        placements,
        Streams(),
        clock={"line-01": run, "line-02": fast},
        epoch_ms=EPOCH_MS,
    )
    for node in (true_node, fast_node):
        node.session.connect()
        node.births()

    def stamps(at_s: float) -> tuple[int, int]:
        _advance(run, at_s)
        context = SampleContext(at_s=at_s, state="running", environment=18.0)
        read = []
        for node in (true_node, fast_node):
            (message,) = node.sample(context).messages
            assert message.message_type is MessageType.DDATA
            read.append(message.payload.timestamp - EPOCH_MS)
        return read[0], read[1]

    # The sensor reports once an hour. Half an hour at 5,000 ppm is 9 s.
    assert stamps(1800.0) == (1_800_000, 1_809_000)
    # The resync at 5,000 s was 400 s ago, which is 2 s.
    assert stamps(5400.0) == (5_400_000, 5_402_000)
    assert stamps(9000.0) == (9_000_000, 9_020_000)
    assert stamps(12_600.0) == (12_600_000, 12_613_000)


# Properties over drawn clocks.


@st.composite
def clocks(draw: st.DrawFn) -> ClockTrajectory:
    until_s = 20_000.0
    faults = []
    free_from = 0.0
    for serial in range(draw(st.integers(0, 3))):
        onset_s = free_from + draw(st.floats(0.0, 3000.0))
        clear_s = onset_s + draw(st.floats(1.0, 4000.0))
        free_from = clear_s
        more: dict[str, float] = {}
        if draw(st.booleans()):
            more["resync_interval_s"] = draw(st.floats(50.0, 3000.0))
        if draw(st.booleans()):
            more["auth_tolerance_s"] = draw(st.floats(0.01, 60.0))
        if draw(st.booleans()):
            skew_ppm = draw(st.floats(-50_000.0, 50_000.0))
            faults.append(drift(skew_ppm, onset_s=onset_s, clear_s=clear_s, serial=serial, **more))
        else:
            jump_s = draw(st.floats(-60.0, 60.0).filter(lambda value: value != 0.0))
            faults.append(step(jump_s, onset_s=onset_s, clear_s=clear_s, serial=serial, **more))
    return clock_trajectory(
        until_s=until_s,
        skew_ppm=draw(st.floats(-500.0, 500.0)),
        resync_interval_s=draw(st.none() | st.floats(100.0, 5000.0)),
        faults=faults,
    )


@given(clocks(), st.lists(st.floats(0.0, 20_000.0), min_size=2, max_size=40))
def test_the_reading_never_goes_back_inside_one_clock_epoch(clock, instants):
    """The side of INV-CLK-1 of iot-fleet.md this model holds, on the clock alone."""
    last: dict[int, float] = {}
    for at_s in sorted(instants):
        epoch = clock.epoch(at_s)
        reading = clock.device_s(at_s)
        assert reading >= last.get(epoch, -math.inf)
        last[epoch] = reading


@given(clocks())
def test_a_step_and_nothing_else_opens_an_epoch(clock):
    """The side of INV-CLK-2 of iot-fleet.md this model holds, on the clock alone."""
    assert [made.epoch for made in clock.steps] == list(range(1, len(clock.steps) + 1))
    assert clock.pieces[0] == ClockPiece(0.0, 0.0, clock.pieces[0].skew_ppm, 0)
    opened = {made.at_s: made for made in clock.steps}
    for before, after in zip(clock.pieces, clock.pieces[1:], strict=False):
        assert after.start_s >= before.start_s
        reached = before.offset_s + before.skew_ppm * 1e-6 * (after.start_s - before.start_s)
        if after.epoch == before.epoch:
            # A change of rate leaves the reading where it is.
            assert after.offset_s == reached
        else:
            assert after.epoch == before.epoch + 1
            assert after.start_s in opened


@given(clocks())
def test_a_crossing_sits_on_the_tolerance_while_its_instance_is_active(clock):
    for crossing in clock.crossings:
        if crossing.crossed_s is None:
            continue
        size = abs(clock.offset_s(crossing.crossed_s))
        assert size >= crossing.auth_tolerance_s * (1.0 - 1e-9)
        assert 0.0 <= crossing.crossed_s < clock.until_s


@given(st.lists(st.floats(0.0, 20_000.0), min_size=1, max_size=20))
def test_a_clock_with_no_skew_and_no_jump_reads_sim_time_whatever_its_resyncs(instants):
    fault = drift(0.0, onset_s=2000.0, clear_s=9000.0, resync_interval_s=700.0)
    clock = clock_trajectory(until_s=20_000.0, resync_interval_s=450.0, faults=[fault])

    assert all(made.step_s == 0.0 for made in clock.steps)
    assert all(clock.device_s(at_s) == at_s for at_s in instants)
