"""Time travel over a recorded log: the state at any event, rebuilt and never stored.

Section 5.13 of docs/design/twin-core.md: `replay --to <event_id>` loads the
nearest preceding snapshot and re-applies the entries after it in the canonical
total order. The property that carries the whole module is that a snapshot is
an optimization and never an input. The state reached through any set of
snapshots is the state reached by folding the log from its first event, and a
snapshot that could change the answer would make every debugging session
depend on where the snapshots happened to fall.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.schemas import Envelope, ProducerId
from twinflow.storage import (
    StateSnapshot,
    TimeTravelError,
    moment,
    state_at,
    take_snapshots,
)

ARRIVED = "twinflow.twin.pallet_created"
DONE = "twinflow.twin.activity_completed"
WINDOW = "twinflow.twin.window_measured"


def event(
    index: int, *, sim_ts: int, kind: str = ARRIVED, producer: ProducerId = "sim"
) -> Envelope:
    return Envelope(
        specversion="1.0",
        id=f"{producer}-{index}",
        source="/twinflow/twin/station",
        type=kind,
        time=datetime(2026, 1, 1, tzinfo=UTC),
        datacontenttype="application/json",
        subject=kind,
        dataschema="twinflow:schemas/envelope/v1.json",
        twinflowsimts=str(sim_ts),
        twinflowrunid="run-0001",
        twinflowproducerid=producer,
        twinflowseq=str(index),
        data={"index": index},
    )


@dataclass(frozen=True)
class Line:
    """Pallets on the line, and every event id folded in, in order."""

    waiting: int = 0
    finished: int = 0
    seen: tuple[str, ...] = ()


class LineProjection:
    """Arrivals raise the count waiting, and completions move one across."""

    def initial(self) -> Line:
        return Line()

    def apply(self, state: Line, event: Envelope) -> Line:
        seen = (*state.seen, event.id)
        if event.type == ARRIVED:
            return replace(state, waiting=state.waiting + 1, seen=seen)
        if event.type == DONE:
            return replace(state, waiting=state.waiting - 1, finished=state.finished + 1, seen=seen)
        return replace(state, seen=seen)


def log() -> list[Envelope]:
    """Six events over 50 ticks: three arrivals, a window, two completions."""
    return [
        event(0, sim_ts=0),
        event(1, sim_ts=10),
        event(2, sim_ts=20, kind=DONE),
        event(3, sim_ts=30, kind=WINDOW),
        event(4, sim_ts=40),
        event(5, sim_ts=50, kind=DONE),
    ]


# ------------------------------------------------------------- the state at


def test_the_state_at_an_event_includes_that_event():
    assert state_at(log(), "sim-2", LineProjection()) == Line(
        waiting=1, finished=1, seen=("sim-0", "sim-1", "sim-2")
    )


def test_the_state_at_the_last_event_is_the_whole_log_folded():
    final = state_at(log(), "sim-5", LineProjection())
    assert (final.waiting, final.finished) == (1, 2)
    assert len(final.seen) == 6


def test_the_log_is_replayed_in_the_canonical_order_whatever_order_it_arrives_in():
    shuffled = [log()[index] for index in (4, 0, 5, 2, 1, 3)]
    assert state_at(shuffled, "sim-3", LineProjection()).seen == (
        "sim-0",
        "sim-1",
        "sim-2",
        "sim-3",
    )


def test_two_producers_at_one_instant_are_ordered_by_producer_and_not_by_arrival():
    events = [event(0, sim_ts=5, producer="sim"), event(0, sim_ts=5, producer="device-agent")]
    assert state_at(events, "sim-0", LineProjection()).seen == ("device-agent-0", "sim-0")


def test_an_event_the_log_does_not_hold_is_refused_by_id():
    with pytest.raises(TimeTravelError, match="sim-9"):
        state_at(log(), "sim-9", LineProjection())


# ------------------------------------------------------------- snapshots


def test_a_snapshot_is_taken_at_the_end_of_each_interval_and_at_each_named_type():
    taken = take_snapshots(log(), LineProjection(), every_ticks=25, at_types=(WINDOW,))
    assert [(snapshot.applied, snapshot.event_id) for snapshot in taken] == [
        (3, "sim-2"),  # the last event of ticks 0..24
        (4, "sim-3"),  # the window, by type
        (5, "sim-4"),  # the last event of ticks 25..49
        (6, "sim-5"),  # the end of the log
    ]
    assert taken[0].state == Line(waiting=1, finished=1, seen=("sim-0", "sim-1", "sim-2"))


def test_an_interval_that_is_not_a_positive_number_of_ticks_is_refused():
    with pytest.raises(TimeTravelError, match="every_ticks"):
        take_snapshots(log(), LineProjection(), every_ticks=0)


def test_the_nearest_preceding_snapshot_is_used_and_the_rest_is_re_applied():
    taken = take_snapshots(log(), LineProjection(), every_ticks=25)
    found = moment(log(), "sim-4", LineProjection(), snapshots=taken)
    assert found.from_snapshot == 3
    assert found.replayed == 2
    assert found.after == state_at(log(), "sim-4", LineProjection())


def test_a_snapshot_at_the_event_itself_is_not_used_for_the_state_before_it():
    """The moment shows the state before the event too, so the snapshot has to precede it."""
    taken = take_snapshots(log(), LineProjection(), every_ticks=25)
    found = moment(log(), "sim-2", LineProjection(), snapshots=taken)
    assert found.from_snapshot is None
    assert found.replayed == 3
    assert found.before == Line(waiting=2, seen=("sim-0", "sim-1"))


def test_a_snapshot_from_another_log_is_refused():
    foreign = StateSnapshot(applied=2, event_id="sim-7", state=Line(waiting=9))
    with pytest.raises(TimeTravelError, match="another log"):
        state_at(log(), "sim-4", LineProjection(), snapshots=(foreign,))


def test_a_snapshot_past_the_end_of_the_log_is_refused():
    foreign = StateSnapshot(applied=40, event_id="sim-39", state=Line())
    with pytest.raises(TimeTravelError, match="another log"):
        state_at(log(), "sim-4", LineProjection(), snapshots=(foreign,))


# ----------------------------------------------------------------- a moment


def test_a_moment_carries_the_event_the_state_on_both_sides_and_what_led_to_it():
    found = moment(log(), "sim-2", LineProjection(), lookback=2)
    assert found.event.id == "sim-2"
    assert found.position == 2
    assert (found.before.waiting, found.before.finished) == (2, 0)
    assert (found.after.waiting, found.after.finished) == (1, 1)
    assert [item.id for item in found.preceding] == ["sim-0", "sim-1"]


def test_the_lookback_stops_at_the_start_of_the_log():
    found = moment(log(), "sim-0", LineProjection(), lookback=5)
    assert found.preceding == ()
    assert found.before == Line()


def test_a_negative_lookback_is_refused():
    with pytest.raises(TimeTravelError, match="lookback"):
        moment(log(), "sim-2", LineProjection(), lookback=-1)


# ------------------------------------------------------------- the property


@st.composite
def logs(draw) -> list[Envelope]:
    """A log of one or two producers with dense sequences and non-decreasing times."""
    made: list[Envelope] = []
    for producer in draw(st.sampled_from([("sim",), ("sim", "device-agent")])):
        ticks = 0
        for index in range(draw(st.integers(min_value=1, max_value=12))):
            ticks += draw(st.integers(min_value=0, max_value=30))
            kind = draw(st.sampled_from([ARRIVED, DONE, WINDOW]))
            made.append(event(index, sim_ts=ticks, kind=kind, producer=producer))
    return made


@pytest.mark.property
@settings(max_examples=120, deadline=None)
@given(
    events=logs(),
    every=st.integers(min_value=1, max_value=60),
    pick=st.integers(min_value=0, max_value=10_000),
    windows=st.booleans(),
)
def test_prop_timetravel_a_snapshot_never_changes_the_state_reached(events, every, pick, windows):
    """INV: the state through any snapshots is the state folded from the first event."""
    target = events[pick % len(events)].id
    projection = LineProjection()
    taken = take_snapshots(
        events, projection, every_ticks=every, at_types=(WINDOW,) if windows else ()
    )

    plain = moment(events, target, projection)
    helped = moment(events, target, projection, snapshots=taken)

    assert (helped.before, helped.after) == (plain.before, plain.after)
    assert helped.replayed <= plain.replayed
    assert plain.from_snapshot is None
