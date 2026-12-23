"""The Gen2 inventory round, and VG-IOT-11 of docs/design/iot-fleet.md.

VG-IOT-11 has three clauses. The reader's adaptation loop follows the
transitions of Annex D, Figure D-1, over a scripted run of slots. Q = round(Qfp)
never leaves 0 to 15. And the slot a tag loads never leaves 0 to 2 ** Q - 1,
over a million seeded draws. It is failed by a Q outside the range, a slot
outside the range, or a transition that moves Q in a direction the figure does
not name.

The expected trajectory below is written out by hand in exact fractions, so it
is not this module's arithmetic checked against itself.
"""

from __future__ import annotations

import math
from fractions import Fraction

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    ANNEX_D_LOOP,
    DEFAULT_Q,
    MAX_Q,
    MIN_Q,
    Q_STEP,
    RF_CONSTANTS,
    SLOT_COUNTER_BITS,
    QLoop,
    RfError,
    best_q,
    default_slot_budget,
    expected_frame_throughput,
    frame_outcome,
    load_slot,
    load_slots,
    run_inventory,
    singulation_probability,
)

#: A million draws over the sixteen values of Q.
DRAWS_PER_Q = 62_500


def slots_for(name: str, seed: int = 20260813):
    return generator_for(f"rf.collision.{name}.slot", base_seed=seed)


# ------------------------------------------------- VG-IOT-11: the loop's transitions

#: Replies heard in each slot of a scripted run, and the Qfp the figure leaves
#: after it, in fifths. The run opens at 4.0 with a step of 0.2.
SCRIPT = (
    (2, Fraction(21, 5)),  # a collision raises Qfp
    (3, Fraction(22, 5)),
    (7, Fraction(23, 5)),  # rounds to 5 from here
    (1, Fraction(23, 5)),  # one reply leaves it
    (1, Fraction(23, 5)),
    (0, Fraction(22, 5)),  # no reply lowers it, and it rounds to 4 again
    (0, Fraction(21, 5)),
    (0, Fraction(4)),
    (0, Fraction(19, 5)),
    (0, Fraction(18, 5)),
    (0, Fraction(17, 5)),
    (0, Fraction(16, 5)),  # rounds to 3 from here
    (1, Fraction(16, 5)),
    (2, Fraction(17, 5)),
)
EXPECTED_Q = (4, 4, 5, 5, 5, 4, 4, 4, 4, 4, 3, 3, 3, 3)


def test_the_loop_opens_where_the_figure_does():
    assert ANNEX_D_LOOP.initial_qfp == DEFAULT_Q.value == 4.0
    assert ANNEX_D_LOOP.q(ANNEX_D_LOOP.initial_qfp) == 4
    assert ANNEX_D_LOOP.step_size == Q_STEP.value == 0.2
    assert (ANNEX_D_LOOP.q_min, ANNEX_D_LOOP.q_max) == (MIN_Q, MAX_Q) == (0, 15)


def test_a_scripted_run_of_slots_follows_the_figure():
    qfp = ANNEX_D_LOOP.initial_qfp
    issued = []
    for replies, expected in SCRIPT:
        qfp = ANNEX_D_LOOP.step(qfp, replies)
        assert qfp == pytest.approx(float(expected), abs=1e-12)
        issued.append(ANNEX_D_LOOP.q(qfp))
    assert tuple(issued) == EXPECTED_Q


@pytest.mark.parametrize("qfp", [0.0, 0.3, 4.0, 7.7, 14.9, 15.0])
def test_each_transition_moves_qfp_the_way_the_figure_names(qfp):
    loop = ANNEX_D_LOOP
    assert loop.step(qfp, 0) == max(0.0, qfp - 0.2)
    assert loop.step(qfp, 1) == qfp
    for replies in (2, 3, 40):
        assert loop.step(qfp, replies) == min(15.0, qfp + 0.2)


def test_qfp_stops_at_zero_and_at_fifteen():
    loop = ANNEX_D_LOOP
    low = high = loop.initial_qfp
    for _ in range(200):
        low = loop.step(low, 0)
        high = loop.step(high, 9)
    assert low == 0.0
    assert high == 15.0
    assert loop.q(low) == 0
    assert loop.q(high) == 15


def test_q_is_the_nearest_integer_and_a_tie_goes_up():
    loop = ANNEX_D_LOOP
    assert [loop.q(value) for value in (0.0, 0.49, 0.5, 1.4, 1.5, 3.99, 14.5, 15.0)] == [
        0,
        0,
        1,
        1,
        2,
        4,
        15,
        15,
    ]


def test_q_never_leaves_the_bounds_a_loop_was_given():
    loop = QLoop(initial_qfp=3.0, q_min=2, q_max=6)
    assert loop.q(-4.0) == 2
    assert loop.q(99.0) == 6
    low = high = loop.initial_qfp
    for _ in range(100):
        low = loop.step(low, 0)
        high = loop.step(high, 2)
    assert (low, high) == (2.0, 6.0)


@pytest.mark.parametrize(
    "fields",
    [
        {"q_max": 16},
        {"q_min": -1},
        {"q_min": 5, "q_max": 4, "initial_qfp": 4.0},
        {"step_size": 0.0},
        {"step_size": -0.2},
        {"initial_qfp": 15.5},
        {"initial_qfp": 1.0, "q_min": 2},
    ],
)
def test_a_loop_outside_the_air_interface_is_refused(fields):
    with pytest.raises(RfError):
        QLoop(**fields)


def test_a_slot_cannot_draw_a_negative_count_of_replies():
    with pytest.raises(RfError, match="replies"):
        ANNEX_D_LOOP.step(4.0, -1)


# ------------------------------------------------- VG-IOT-11: the slot a tag loads


def test_a_million_loaded_slots_stay_inside_the_frame():
    """Sixteen values of Q, 62,500 draws each: none below 0, none at or above 2 ** Q."""
    drawn = 0
    for q in range(MIN_Q, MAX_Q + 1):
        slots = load_slots(slots_for(f"range-q{q}"), q, DRAWS_PER_Q)
        drawn += len(slots)
        assert int(slots.min()) >= 0, q
        assert int(slots.max()) <= (1 << q) - 1, q
        assert int(slots.max()) < 1 << SLOT_COUNTER_BITS, q
    assert drawn == 1_000_000


def test_the_whole_frame_is_reachable():
    """A draw that never reached the last slot would pass the range check and be wrong."""
    for q in range(11):
        slots = load_slots(slots_for(f"reach-q{q}"), q, DRAWS_PER_Q)
        assert int(slots.min()) == 0, q
        assert int(slots.max()) == (1 << q) - 1, q


def test_the_largest_frame_fits_the_slot_counter():
    assert SLOT_COUNTER_BITS == 15
    assert (1 << MAX_Q) - 1 == (1 << SLOT_COUNTER_BITS) - 1


def test_one_loaded_slot_is_a_whole_number_in_the_frame():
    rng = slots_for("one")
    for _ in range(200):
        slot = load_slot(rng, 3)
        assert isinstance(slot, int)
        assert 0 <= slot <= 7
    assert load_slot(rng, 0) == 0


@pytest.mark.parametrize("q", [-1, 16])
def test_a_q_outside_the_air_interface_is_refused(q):
    with pytest.raises(RfError, match="Q is an integer"):
        load_slots(slots_for("refused"), q, 4)
    with pytest.raises(RfError, match="Q is an integer"):
        expected_frame_throughput(4, q)
    with pytest.raises(RfError, match="Q is an integer"):
        frame_outcome(slots_for("refused"), 4, q)


def test_a_count_of_tags_loading_a_slot_is_at_least_one():
    with pytest.raises(RfError, match="at least one"):
        load_slots(slots_for("refused"), 4, 0)


# ------------------------------------------------- one frame


def test_expected_throughput_at_the_cases_that_can_be_counted_by_hand():
    assert expected_frame_throughput(0, 4) == 0.0
    assert expected_frame_throughput(1, 0) == 1.0  # one tag, one slot
    assert expected_frame_throughput(2, 0) == 0.0  # two tags, one slot: always a collision
    assert expected_frame_throughput(2, 1) == 0.5  # the two differ half the time
    assert expected_frame_throughput(4, 2) == pytest.approx(27 / 64)


def test_expected_throughput_is_the_singulation_chance_times_the_load():
    """`read_zone` thins a round by the same counting, so the two cannot drift apart."""
    for q in range(MIN_Q, MAX_Q + 1):
        for tags in (1, 2, 5, 40, 500):
            expected = tags / (1 << q) * singulation_probability(tags, q)
            assert expected_frame_throughput(tags, q) == pytest.approx(expected, rel=1e-12)


def test_a_matched_frame_tends_to_one_over_e_from_above():
    matched = [expected_frame_throughput(1 << q, q) for q in range(1, MAX_Q + 1)]
    assert matched == sorted(matched, reverse=True)
    assert all(value > 1.0 / math.e for value in matched)
    assert matched[-1] == pytest.approx(1.0 / math.e, abs=1e-5)


def test_the_best_frame_is_within_one_q_step_of_the_population():
    for tags in range(1, 4097):
        q = best_q(tags)
        assert 2 ** (q - 1) <= tags <= 2 ** (q + 1), tags
        assert all(
            expected_frame_throughput(tags, q) >= expected_frame_throughput(tags, other)
            for other in range(MIN_Q, MAX_Q + 1)
        )


def test_the_best_frame_respects_the_bounds_it_was_given():
    assert best_q(1) == 0
    assert best_q(500, q_max=4) == 4
    assert best_q(1, q_min=3) == 3
    with pytest.raises(RfError, match="in order"):
        best_q(8, q_min=5, q_max=4)
    with pytest.raises(RfError, match="at least one tag"):
        best_q(0)


def test_a_frame_counts_every_slot_once():
    rng = slots_for("frame")
    for q, tags in ((0, 1), (0, 3), (2, 4), (4, 40), (6, 9), (9, 500)):
        frame = frame_outcome(rng, tags, q)
        assert frame.slots == 1 << q
        assert frame.empty + frame.single + frame.collided == frame.slots
        assert frame.single <= tags
        assert frame.single + 2 * frame.collided <= tags
        assert frame.throughput == frame.single / frame.slots


def test_a_frame_with_no_tags_is_all_empty_and_draws_nothing():
    rng = slots_for("empty")
    frame = frame_outcome(rng, 0, 3)
    assert (frame.empty, frame.single, frame.collided) == (8, 0, 0)
    assert load_slot(rng, 3) == load_slot(slots_for("empty"), 3)


def test_two_tags_in_one_slot_always_collide():
    rng = slots_for("collide")
    for _ in range(20):
        frame = frame_outcome(rng, 2, 0)
        assert (frame.empty, frame.single, frame.collided) == (0, 0, 1)


def test_the_same_stream_draws_the_same_frame():
    assert frame_outcome(slots_for("same"), 40, 5) == frame_outcome(slots_for("same"), 40, 5)
    one = [int(slot) for slot in load_slots(slots_for("same"), 5, 40)]
    other = [int(slot) for slot in load_slots(slots_for("other"), 5, 40)]
    assert one != other


# ------------------------------------------------- an inventory under the loop


@pytest.mark.parametrize("tags", [1, 2, 5, 40, 200])
def test_an_inventory_reads_every_tag_once(tags):
    run = run_inventory(slots_for(f"run-t{tags}"), tags)
    assert run.complete
    assert run.read == run.single == tags
    assert run.slots == run.empty + run.single + run.collided == len(run.q_trajectory)
    assert run.slots <= default_slot_budget(tags)
    assert all(MIN_Q <= q <= MAX_Q for q in run.q_trajectory)
    assert run.q_trajectory[0] == 4
    assert run.queries >= 1
    assert run.slots_per_tag == run.slots / tags
    assert run.throughput == tags / run.slots


def test_q_moves_one_step_at_a_time_and_only_when_the_figure_says_so():
    """Between two slots Q moves by at most one, and each command redraws the unread tags."""
    run = run_inventory(slots_for("steps"), 200)
    moves = [
        after - before
        for before, after in zip(run.q_trajectory, run.q_trajectory[1:], strict=False)
    ]
    assert set(moves) <= {-1, 0, 1}
    assert 1 in moves
    assert -1 in moves
    assert run.queries >= 1 + sum(1 for move in moves if move)


def test_the_loop_climbs_to_a_population_larger_than_its_opening_frame():
    run = run_inventory(slots_for("climb"), 500)
    assert run.complete
    assert max(run.q_trajectory) >= 7


def test_the_same_stream_runs_the_same_inventory():
    assert run_inventory(slots_for("again"), 40) == run_inventory(slots_for("again"), 40)
    assert run_inventory(slots_for("again"), 40) != run_inventory(slots_for("again", 7), 40)


def test_a_larger_population_costs_more_slots():
    """The reason a forty-case pallet reads worse than a five-case pallet at the same speed."""
    slots = {
        tags: sum(run_inventory(slots_for(f"cost-t{tags}", seed), tags).slots for seed in range(40))
        for tags in (5, 40, 200)
    }
    assert slots[5] < slots[40] < slots[200]


def test_an_inventory_stops_at_its_slot_budget_and_says_it_is_unfinished():
    run = run_inventory(slots_for("budget"), 40, slot_budget=3)
    assert run.slots == 3
    assert not run.complete
    assert run.read < 40


def test_a_reader_held_at_one_slot_never_reads_two_tags():
    """Q fixed at 0 is a frame of one slot, and two tags collide in it every time."""
    stuck = QLoop(initial_qfp=0.0, q_min=0, q_max=0)
    run = run_inventory(slots_for("stuck"), 2, stuck, slot_budget=50)
    assert not run.complete
    assert (run.read, run.collided, run.slots) == (0, 50, 50)
    assert run.slots_per_tag == math.inf
    assert run.throughput == 0.0


def test_a_reader_held_at_one_slot_reads_one_tag_at_once():
    alone = QLoop(initial_qfp=0.0, q_min=0, q_max=0)
    run = run_inventory(slots_for("alone"), 1, alone)
    assert (run.read, run.slots, run.queries) == (1, 1, 1)


@pytest.mark.parametrize(("tags", "slot_budget"), [(0, None), (4, 0), (4, -3)])
def test_an_inventory_of_nothing_or_in_no_slots_is_refused(tags, slot_budget):
    with pytest.raises(RfError):
        run_inventory(slots_for("refused"), tags, slot_budget=slot_budget)


# ------------------------------------------------- the constants


def test_the_gen2_constants_are_on_the_rf_models_list_with_their_source():
    names = {constant.name: constant for constant in RF_CONSTANTS}
    for constant in (DEFAULT_Q, Q_STEP):
        assert names[constant.name] is constant
        assert not constant.assumed
        assert "Annex D" in constant.source
