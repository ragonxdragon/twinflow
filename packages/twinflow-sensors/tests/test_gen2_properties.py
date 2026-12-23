"""The Gen2 loop and frame over loops, populations, and reply runs Hypothesis picks.

test_gen2.py holds VG-IOT-11 on the loop Annex D draws and on one scripted run.
These hold the same clauses on any loop the air interface allows and any run of
slots. Each property names the observation that fails it, per doctrine D-12.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    MAX_Q,
    MIN_Q,
    QLoop,
    best_q,
    expected_frame_throughput,
    frame_outcome,
    run_inventory,
)

pytestmark = pytest.mark.property

#: Float noise allowed where two numbers are equal on paper.
SLACK = 1e-12


@st.composite
def loops(draw) -> QLoop:
    q_min = draw(st.integers(min_value=MIN_Q, max_value=MAX_Q))
    q_max = draw(st.integers(min_value=q_min, max_value=MAX_Q))
    return QLoop(
        initial_qfp=draw(st.floats(min_value=q_min, max_value=q_max, allow_nan=False)),
        step_size=draw(st.floats(min_value=0.05, max_value=1.0, allow_nan=False)),
        q_min=q_min,
        q_max=q_max,
    )


replies = st.lists(st.integers(min_value=0, max_value=50), max_size=300)


@given(loop=loops(), run=replies)
def test_q_stays_in_the_loops_bounds_over_any_run_of_slots(loop, run):
    """Failed by one slot after which Q or Qfp is outside the bounds the loop was given."""
    qfp = loop.initial_qfp
    for heard in run:
        qfp = loop.step(qfp, heard)
        assert loop.q_min <= qfp <= loop.q_max
        assert loop.q_min <= loop.q(qfp) <= loop.q_max
        assert MIN_Q <= loop.q(qfp) <= MAX_Q


@given(loop=loops(), run=replies)
def test_qfp_moves_only_the_way_the_figure_names(loop, run):
    """Failed by an empty slot that raises Qfp, a collision that lowers it, or a moving read."""
    qfp = loop.initial_qfp
    for heard in run:
        after = loop.step(qfp, heard)
        if heard == 0:
            assert after <= qfp
        elif heard == 1:
            assert after == qfp
        else:
            assert after >= qfp
        assert abs(after - qfp) <= loop.step_size + SLACK
        qfp = after


@given(
    tags=st.integers(min_value=0, max_value=300),
    q=st.integers(min_value=MIN_Q, max_value=10),
    seed=st.integers(min_value=0, max_value=2**31),
)
def test_a_frame_accounts_for_every_slot_and_every_tag(tags, q, seed):
    """Failed by a frame whose slots do not add to 2 ** Q, or that reads more tags than it held."""
    frame = frame_outcome(generator_for("rf.collision.property.slot", base_seed=seed), tags, q)
    assert frame.empty + frame.single + frame.collided == 1 << q
    assert frame.single + 2 * frame.collided <= tags
    assert (frame.single + frame.collided == 0) == (tags == 0)


@given(tags=st.integers(min_value=1, max_value=20_000))
def test_no_frame_beats_the_best_frame(tags):
    """Failed by a Q whose expected throughput is above that of the Q `best_q` names."""
    best = expected_frame_throughput(tags, best_q(tags))
    assert all(expected_frame_throughput(tags, q) <= best for q in range(MIN_Q, MAX_Q + 1))
    assert 0.0 < best <= 1.0


@settings(max_examples=40, deadline=None)
@given(
    tags=st.integers(min_value=1, max_value=120),
    seed=st.integers(min_value=0, max_value=2**31),
)
def test_an_inventory_under_the_annex_d_loop_reads_every_tag(tags, seed):
    """Failed by a tag left unread inside the budget, or a tag read twice."""
    run = run_inventory(generator_for("rf.collision.property.slot", base_seed=seed), tags)
    assert run.complete
    assert run.single == run.read == tags
    assert all(MIN_Q <= q <= MAX_Q for q in run.q_trajectory)
