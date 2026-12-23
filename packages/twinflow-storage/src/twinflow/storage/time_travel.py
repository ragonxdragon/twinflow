"""Time travel over a recorded log: the state at any event, rebuilt from the log.

Section 5.13 of docs/design/twin-core.md gives replay three modes. This is the
second, `replay --to <event_id>`: load the nearest preceding snapshot and
re-apply the entries after it in the canonical total order of doctrine D-07.
It is what lets a finding be read against the state of the line at the instant
it fired, and not against the state at the end of the shift.

The historian stores events and no state, so state is a fold. A `Projection`
says what the state is and how one event changes it, and this module owns the
replay: the order, the snapshots, and the refusal of a snapshot that belongs to
another log. The package that owns a state owns its projection. This one sits
below the twin and knows no state of its own.

A snapshot is an optimization and never an input. The state reached through
any set of snapshots is the state folded from the first event, and
`test_prop_timetravel_a_snapshot_never_changes_the_state_reached` holds that
over generated logs. A projection therefore has to be pure: `apply` returns
the next state and leaves the one it was given alone, because a snapshot holds
a state that a later `apply` must not reach back into.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import in_total_order


class TimeTravelError(ValueError):
    """A request the replay cannot answer from this log."""


class Projection[S](Protocol):
    """What a state is, and how one event of the log changes it."""

    def initial(self) -> S:
        """The state before the first event."""
        ...

    def apply(self, state: S, event: Envelope) -> S:
        """The state after `event`, built without changing `state`."""
        ...


@dataclass(frozen=True)
class StateSnapshot[S]:
    """A state, and how much of the canonical order was folded to reach it."""

    #: Events folded into `state`, counted from the start of the canonical order.
    applied: int
    #: The id of the last of them, which ties the snapshot to its log.
    event_id: str
    state: S


@dataclass(frozen=True)
class Moment[S]:
    """One event of the log with the state on both sides of it."""

    event: Envelope
    #: Where the event falls in the canonical order, from zero.
    position: int
    before: S
    after: S
    #: The events that led up to it, oldest first.
    preceding: tuple[Envelope, ...]
    #: Entries re-applied to get here, the event itself included.
    replayed: int
    #: `applied` of the snapshot the replay started from, or None for a replay
    #: from the first event.
    from_snapshot: int | None


def take_snapshots[S](
    events: Iterable[Envelope],
    projection: Projection[S],
    *,
    every_ticks: int,
    at_types: Collection[str] = (),
) -> tuple[StateSnapshot[S], ...]:
    """Fold the log once and keep a snapshot at each boundary.

    A snapshot is kept after the last event of each `every_ticks` interval of
    sim time, after every event whose type is in `at_types`, and at the end of
    the log. Section 5.13 names the same two triggers: an interval, and every
    measured window.
    """
    if every_ticks < 1:
        raise TimeTravelError(f"every_ticks is a count of ticks and {every_ticks} is not one")
    ordered = in_total_order(events)
    taken: list[StateSnapshot[S]] = []
    state = projection.initial()
    for position, event in enumerate(ordered):
        state = projection.apply(state, event)
        bucket = int(event.twinflowsimts) // every_ticks
        last_of_interval = (
            position + 1 == len(ordered)
            or int(ordered[position + 1].twinflowsimts) // every_ticks != bucket
        )
        if last_of_interval or event.type in at_types:
            taken.append(StateSnapshot(applied=position + 1, event_id=event.id, state=state))
    return tuple(taken)


def _usable[S](
    ordered: Sequence[Envelope], snapshots: Iterable[StateSnapshot[S]], position: int
) -> StateSnapshot[S] | None:
    """The latest snapshot that precedes `position`, checked against this log."""
    best: StateSnapshot[S] | None = None
    for snapshot in snapshots:
        fits = 1 <= snapshot.applied <= len(ordered)
        if not fits or ordered[snapshot.applied - 1].id != snapshot.event_id:
            raise TimeTravelError(
                f"a snapshot taken after {snapshot.applied} events, the last being "
                f"{snapshot.event_id!r}, belongs to another log: this one "
                + (
                    f"holds {ordered[snapshot.applied - 1].id!r} there"
                    if fits
                    else f"has {len(ordered)} events"
                )
            )
        if snapshot.applied <= position and (best is None or snapshot.applied > best.applied):
            best = snapshot
    return best


def moment[S](
    events: Iterable[Envelope],
    event_id: str,
    projection: Projection[S],
    *,
    snapshots: Iterable[StateSnapshot[S]] = (),
    lookback: int = 5,
) -> Moment[S]:
    """The named event, the state before and after it, and what led up to it."""
    if lookback < 0:
        raise TimeTravelError(f"lookback is a count of events and {lookback} is not one")
    ordered = in_total_order(events)
    position = next((index for index, item in enumerate(ordered) if item.id == event_id), None)
    if position is None:
        raise TimeTravelError(f"the log holds no event {event_id!r}")

    start = _usable(ordered, snapshots, position)
    state = projection.initial() if start is None else start.state
    first = 0 if start is None else start.applied
    for item in ordered[first:position]:
        state = projection.apply(state, item)
    return Moment(
        event=ordered[position],
        position=position,
        before=state,
        after=projection.apply(state, ordered[position]),
        preceding=tuple(ordered[max(0, position - lookback) : position]),
        replayed=position - first + 1,
        from_snapshot=None if start is None else start.applied,
    )


def state_at[S](
    events: Iterable[Envelope],
    event_id: str,
    projection: Projection[S],
    *,
    snapshots: Iterable[StateSnapshot[S]] = (),
) -> S:
    """The state once the named event has been applied."""
    return moment(events, event_id, projection, snapshots=snapshots, lookback=0).after
