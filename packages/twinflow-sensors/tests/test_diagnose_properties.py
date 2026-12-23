"""The physics-versus-device rule over evidence Hypothesis picks.

test_diagnose.py holds the rule on evidence chosen by hand. These hold the
order of its list on any evidence at all. Each property names the observation
that fails it, per doctrine D-12.
"""

from __future__ import annotations

import dataclasses

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.sensors import (
    BandCount,
    Cause,
    PortalEvidence,
    PortalWindow,
    Signal,
    correlation,
    diagnose,
    evidence,
    majority,
    mismatch_loss_db,
    reflection_from_vswr,
    votes,
    vswr_from_reflection,
)

pytestmark = pytest.mark.property

#: Float noise allowed where two numbers are equal on paper.
SLACK = 1e-9


def maybe(values):
    return st.none() | values


def reals(low: float, high: float):
    return st.floats(min_value=low, max_value=high, allow_nan=False)


evidences = st.builds(
    PortalEvidence,
    orientation_spread=maybe(reals(0.0, 1.0)),
    rssi_shift_db=maybe(reals(-20.0, 20.0)),
    port_share_shift=maybe(reals(0.0, 1.0)),
    vswr_rise=maybe(reals(-1.0, 8.0)),
    load_correlation=maybe(reals(-1.0, 1.0)),
    temperature_rise_c=maybe(reals(-10.0, 40.0)),
    reboot_rise=maybe(st.integers(min_value=-3, max_value=30)),
    neighbor_rate_rise=maybe(reals(-1.0, 1.0)),
)


@given(evidences, reals(0.15, 8.0))
def test_a_risen_vswr_is_always_a_device_problem(observed, rise):
    """Fails when any other reading turns a rising VSWR into a physics verdict."""
    verdict = diagnose(dataclasses.replace(observed, vswr_rise=rise))
    assert verdict.cause is Cause.DEVICE
    assert verdict.decided_by == (Signal.VSWR,)


@given(evidences, st.integers(min_value=1, max_value=30))
def test_a_rebooting_reader_is_always_a_device_problem(observed, reboots):
    """Fails when a reader that rebooted is put down to physics or left undetermined."""
    assert diagnose(dataclasses.replace(observed, reboot_rise=reboots)).cause is Cause.DEVICE


@given(evidences, reals(0.5, 1.0), st.booleans())
def test_a_drop_that_moves_with_load_is_physics_unless_the_hardware_reads_out_of_range(
    observed, strength, negative
):
    """Fails when healthy hardware and a strong correlation with load give another verdict."""
    healthy = dataclasses.replace(
        observed,
        vswr_rise=0.0,
        temperature_rise_c=0.0,
        reboot_rise=0,
        load_correlation=-strength if negative else strength,
    )
    verdict = diagnose(healthy)
    assert verdict.cause is Cause.PHYSICS
    assert verdict.decided_by == (Signal.LOAD,)


@given(evidences)
def test_a_verdict_rests_on_signals_that_voted_for_it(observed):
    """Fails when a verdict names a signal that said the other thing, or names none."""
    verdict = diagnose(observed)
    cast = {vote.signal: vote.cause for vote in verdict.votes}
    if verdict.cause is Cause.UNDETERMINED:
        assert verdict.decided_by == ()
    else:
        assert verdict.decided_by
        assert all(cast[signal] is verdict.cause for signal in verdict.decided_by)


@given(evidences)
def test_the_votes_are_the_seven_signals_in_order_and_the_verdict_is_a_function_of_them(observed):
    """Fails when a signal is missing, repeated, or out of order, or two runs disagree."""
    assert [vote.signal for vote in votes(observed)] == list(Signal)
    assert diagnose(observed) == diagnose(observed)
    assert diagnose(observed).majority is majority(votes(observed))


@given(evidences)
def test_no_evidence_at_all_is_never_a_verdict(observed):
    """Fails when the rule names a cause though no signal has a column."""
    if all(vote.cause is None for vote in votes(observed)):
        assert diagnose(observed).cause is Cause.UNDETERMINED


@given(reals(0.0, 0.99))
def test_a_reflection_survives_the_trip_through_its_vswr(reflection):
    """Fails when the two conversions are not each other's inverse."""
    assert reflection_from_vswr(vswr_from_reflection(reflection)) == pytest.approx(
        reflection, abs=SLACK
    )


@given(reals(0.0, 0.99), reals(0.0, 0.99))
def test_a_joint_that_reflects_more_costs_more_and_stands_higher(one, other):
    """Fails when a larger reflection gives a lower VSWR or a smaller loss."""
    low, high = sorted((one, other))
    assert vswr_from_reflection(low) <= vswr_from_reflection(high)
    assert mismatch_loss_db(low) <= mismatch_loss_db(high) + SLACK
    assert mismatch_loss_db(low) >= 0.0


@given(st.lists(st.tuples(reals(-100.0, 100.0), reals(-100.0, 100.0)), min_size=2, max_size=40))
def test_a_correlation_lies_between_minus_one_and_one_and_is_symmetric(points):
    """Fails when a correlation leaves its range or depends on which series is named first."""
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    forward = correlation(xs, ys)
    backward = correlation(ys, xs)
    if forward is None:
        assert backward is None
    else:
        assert backward is not None
        assert -1.0 - SLACK <= forward <= 1.0 + SLACK
        assert forward == pytest.approx(backward, abs=SLACK)


bands = st.integers(min_value=30, max_value=500).flatmap(
    lambda passes: st.builds(
        BandCount, passes=st.just(passes), reads=st.integers(min_value=1, max_value=passes)
    )
)


@given(st.lists(bands, min_size=2, max_size=5))
def test_a_window_set_beside_itself_shows_no_change(counted):
    """Fails when two identical windows give a spread, a shift, or a rise."""
    same = PortalWindow(
        bands=tuple(counted),
        port_reads=(120, 80),
        rssi_mean_dbm=-60.0,
        vswr=(1.25, 1.3),
        reader_temperature_c=40.0,
        reboots=2,
        neighbor_read_rate=0.1,
    )
    observed = evidence(same, same)
    assert observed.orientation_spread == pytest.approx(0.0, abs=SLACK)
    assert observed.port_share_shift == pytest.approx(0.0, abs=SLACK)
    assert (observed.rssi_shift_db, observed.vswr_rise) == (0.0, 0.0)
    assert (observed.temperature_rise_c, observed.reboot_rise) == (0.0, 0)
    assert observed.neighbor_rate_rise == 0.0
