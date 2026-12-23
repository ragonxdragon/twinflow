"""Counterfactual replay and time travel, over shifts the real line model recorded.

packages/twinflow-storage tests the engine against a re-simulator small enough
to read. This file is the other half: the station line of `twinflow.twin`, run
over the shipped profile, replayed through the engine. It is where the claims
of docs/design/twin-core.md section 5.13 meet a model that draws random
service times and blocks on a full buffer.

INV-SCN-01 comes first because it is the one that catches almost every replay
bug: the recorded arrivals, replayed through the unchanged profile, reproduce
the recorded log hash. The counterfactuals and the refused patch follow. The
last section travels through the tape and reads the state of the line at one
event of it.

Two shifts are recorded. The shipped profile receives six pallets an hour, and
its second lift truck never has a pallet waiting for it: taking the truck away
changes what the model says it built and moves no pallet. That is a result
worth a test, but it cannot show a counterfactual moving anything, so the
second recording is the same line with a pallet a minute at the dock.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import in_total_order
from twinflow.storage import (
    BoundaryConflict,
    ExogenousStream,
    moment,
    null_patch_identity,
    replay_patch,
    state_at,
    take_snapshots,
)
from twinflow.twin import PalletArrival, run_station_line

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_FILE = REPO_ROOT / "scripts" / "demo" / "ten_minute_demo.py"

BUILT = "twinflow.twin.model_built"
CREATED = "twinflow.twin.pallet_created"
STARTED = "twinflow.twin.activity_started"
COMPLETED = "twinflow.twin.activity_completed"

Patch = Sequence[Mapping[str, Any]]
Resimulator = Callable[[Patch, Sequence[Envelope]], Iterable[Envelope]]

#: The one input of this line that the world decides: which pallets arrive,
#: carrying what, and when. The flows block is what generates it otherwise, and
#: the run block fixes the clock and the horizon the trace is laid out on.
ARRIVALS = ExogenousStream(
    name="pallet_arrivals", event_types=(CREATED,), config_paths=("/flows", "/run")
)

ONE_LIFT_TRUCK = ({"op": "replace", "path": "/layout/stations/1/capacity", "value": 1},)
A_PALLET_A_MINUTE = ({"op": "replace", "path": "/flows/0/arrival_rate_per_hour", "value": 60},)


def _demo():
    """Load the demo the way tests/test_demo.py loads it."""
    spec = importlib.util.spec_from_file_location("ten_minute_demo", DEMO_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


demo = _demo()


def _shipped_profile() -> dict[str, Any]:
    stage = demo.Stage()
    demo.beat_config(stage)
    return json.loads(json.dumps(stage.profile))


def _replaced(document: Mapping[str, Any], patch: Patch) -> dict[str, Any]:
    """The one RFC 6902 operation these tests use: replace the value at a pointer."""
    out = json.loads(json.dumps(document))
    for op in patch:
        assert op["op"] == "replace"
        *parents, leaf = op["path"].split("/")[1:]
        node = out
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node[part]
        node[leaf] = op["value"]
    return out


QUIET = _shipped_profile()
BUSY = _replaced(QUIET, A_PALLET_A_MINUTE)


def _run(document: Mapping[str, Any], arrivals: tuple[PalletArrival, ...] | None = None):
    spec = demo.line_spec(document)
    if arrivals is not None:
        spec = spec.model_copy(update={"arrivals": arrivals})
    return run_station_line(
        spec,
        seed=int(document["run"]["seed"]),
        replication_index=int(document["run"]["replication_index"]),
        horizon_ticks=int(document["run"]["horizon_seconds"]) * spec.tick_hz,
    )


def _line_over(document: Mapping[str, Any]) -> Resimulator:
    """The re-simulator of one recording: its profile, patched, over the recorded arrivals."""

    def resimulate(patch: Patch, exogenous: Sequence[Envelope]) -> Iterable[Envelope]:
        arrivals = tuple(
            PalletArrival(
                pallet_id=event.data["pallet_id"],
                sku_id=event.data["sku_id"],
                qty_units=event.data["qty_units"],
                release_tick=int(event.twinflowsimts),
            )
            for event in exogenous
        )
        return _run(_replaced(document, patch), arrivals).events

    return resimulate


@pytest.fixture(scope="module")
def quiet() -> tuple[Envelope, ...]:
    return _run(QUIET).events


@pytest.fixture(scope="module")
def busy() -> tuple[Envelope, ...]:
    return _run(BUSY).events


def _put_away(events: Sequence[Envelope]) -> dict[str, int]:
    """The tick each pallet finished putaway at."""
    return {
        event.data["case_id"]: int(event.twinflowsimts)
        for event in events
        if event.type == COMPLETED and event.data["activity"] == "putaway"
    }


def _arrivals(events: Sequence[Envelope]) -> list[tuple[int, Any]]:
    return [(int(e.twinflowsimts), e.data) for e in in_total_order(events) if e.type == CREATED]


# --------------------------------------------------------------- INV-SCN-01


@pytest.mark.parametrize(("profile", "pallets"), [(QUIET, 48), (BUSY, 480)])
def test_the_recorded_arrivals_through_the_unchanged_profile_reproduce_the_log_hash(
    profile, pallets
):
    recorded = _run(profile).events
    run = null_patch_identity(recorded, streams=(ARRIVALS,), resimulate=_line_over(profile))
    assert run.identical
    assert len(run.exogenous) == pallets
    assert len(run.events) == len(recorded)


# -------------------------------------------------------- the counterfactuals


def test_the_quiet_shift_loses_a_lift_truck_and_no_pallet_moves(quiet):
    """Six pallets an hour never queue for putaway, so the second truck is spare."""
    run = replay_patch(quiet, ONE_LIFT_TRUCK, streams=(ARRIVALS,), resimulate=_line_over(QUIET))

    assert not run.identical
    assert {a.type for a, b in zip(run.events, quiet, strict=True) if a != b} == {BUILT}
    assert _put_away(run.events) == _put_away(quiet)


def test_the_busy_shift_loses_a_lift_truck_and_puts_the_same_pallets_away_later(busy):
    run = replay_patch(busy, ONE_LIFT_TRUCK, streams=(ARRIVALS,), resimulate=_line_over(BUSY))

    assert not run.identical
    assert run.differences[-1].startswith("first divergence at position")
    assert _arrivals(run.exogenous) == _arrivals(busy)
    assert _arrivals(run.events) == _arrivals(busy)

    before, after = _put_away(busy), _put_away(run.events)
    assert set(after) <= set(before)
    assert len(after) < len(before)
    later = [pallet for pallet in after if after[pallet] > before[pallet]]
    assert len(later) > len(after) // 2


def test_the_same_counterfactual_run_twice_is_one_log(busy):
    """Doctrine D-05 over a counterfactual: one record, one patch, one hash."""
    line = _line_over(BUSY)
    first = replay_patch(busy, ONE_LIFT_TRUCK, streams=(ARRIVALS,), resimulate=line)
    second = replay_patch(busy, ONE_LIFT_TRUCK, streams=(ARRIVALS,), resimulate=line)
    assert first.hash == second.hash


@pytest.mark.parametrize(
    "path", ["/flows/0/arrival_rate_per_hour", "/run/horizon_seconds", "/run/seed"]
)
def test_a_patch_to_what_generates_the_arrivals_is_refused_before_anything_runs(quiet, path):
    def never(patch: Patch, exogenous: Sequence[Envelope]) -> Iterable[Envelope]:
        raise AssertionError("the model ran on a patch the boundary refuses")

    with pytest.raises(BoundaryConflict) as caught:
        replay_patch(
            quiet,
            ({"op": "replace", "path": path, "value": 12},),
            streams=(ARRIVALS,),
            resimulate=never,
        )
    assert caught.value.stream == "pallet_arrivals"


# ------------------------------------------------------------- time travel


@dataclass(frozen=True)
class Floor:
    """Where the pallets of the line are, counted from the tape alone."""

    arrived: int = 0
    in_putaway: int = 0
    put_away: int = 0
    units_received: int = 0


class FloorProjection:
    def initial(self) -> Floor:
        return Floor()

    def apply(self, state: Floor, event: Envelope) -> Floor:
        if event.type == CREATED:
            return replace(
                state,
                arrived=state.arrived + 1,
                units_received=state.units_received + event.data["qty_units"],
            )
        if event.data.get("activity") != "putaway":
            return state
        if event.type == STARTED:
            return replace(state, in_putaway=state.in_putaway + 1)
        if event.type == COMPLETED:
            return replace(state, in_putaway=state.in_putaway - 1, put_away=state.put_away + 1)
        return state


def _hourly(events: Sequence[Envelope]):
    return take_snapshots(
        events, FloorProjection(), every_ticks=3600 * int(QUIET["run"]["tick_hz"])
    )


def test_the_state_at_the_last_event_is_the_shift_the_demo_reports(quiet):
    """Beat 3 of the demo prints 1332 units received and put away, off the same tape."""
    final = state_at(quiet, in_total_order(quiet)[-1].id, FloorProjection())
    assert (final.arrived, final.put_away, final.in_putaway) == (48, 48, 0)
    assert final.units_received == 1332


def test_a_moment_shows_the_line_on_both_sides_of_one_putaway(busy):
    target = [
        event
        for event in in_total_order(busy)
        if event.type == COMPLETED and event.data["activity"] == "putaway"
    ][299]

    found = moment(busy, target.id, FloorProjection(), snapshots=_hourly(busy), lookback=3)

    assert found.event.id == target.id
    assert found.after.put_away == found.before.put_away + 1 == 300
    assert found.after.in_putaway == found.before.in_putaway - 1
    assert len(found.preceding) == 3
    assert found.from_snapshot is not None
    assert found.replayed < found.position
    assert found.after == state_at(busy, target.id, FloorProjection())


@pytest.mark.parametrize("shift", ["quiet", "busy"])
def test_every_hourly_snapshot_is_the_state_a_fold_from_the_start_reaches(shift, request):
    events = request.getfixturevalue(shift)
    hourly = _hourly(events)
    assert len(hourly) >= 7
    for snapshot in hourly:
        assert snapshot.state == state_at(events, snapshot.event_id, FloorProjection())
