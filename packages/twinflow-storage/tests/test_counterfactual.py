"""Counterfactual replay: the recorded inputs, replayed through a changed config.

Section 5.13 of docs/design/twin-core.md: a counterfactual replays what the
world did verbatim and re-simulates what the facility did. Which is which is
the exogenous boundary, and "a counterfactual whose boundary is wrong produces
a number that looks fine and is meaningless, so this check is not optional".

Each test here uses a re-simulator small enough to read: every recorded arrival
is served by a station whose service time is the config's. That is enough to
exercise the three things the engine owns. It refuses a patch that changes
what the boundary says is replayed. It hands the re-simulator the recorded
inputs and then checks that the log it got back replays them. And an empty
patch reproduces the recorded log hash, which is INV-SCN-01.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from twinflow.schemas import Envelope
from twinflow.schemas.log_invariants import log_hash
from twinflow.storage import (
    RESIMULATED,
    VERBATIM,
    BoundaryBroken,
    BoundaryConflict,
    CounterfactualError,
    ExogenousStream,
    ReplayDiverged,
    exogenous_events,
    null_patch_identity,
    replay_patch,
)

Patch = Sequence[Mapping[str, Any]]
Inputs = Sequence[Envelope]

ARRIVED = "twinflow.twin.pallet_created"
SERVED = "twinflow.twin.activity_completed"

ARRIVALS = ExogenousStream(
    name="pallet_arrivals",
    event_types=(ARRIVED,),
    config_paths=("/flows/*/arrival_rate_per_hour",),
)
STREAMS = (ARRIVALS,)

CONFIG = {"flows": [{"id": "inbound", "arrival_rate_per_hour": 6}], "service_ticks": 5}


def envelope(seq: int, *, sim_ts: int, kind: str, data: dict[str, Any]) -> Envelope:
    return Envelope(
        specversion="1.0",
        id=f"sim-{seq}",
        source="/twinflow/twin/station",
        type=kind,
        time=datetime(2026, 1, 1, tzinfo=UTC),
        datacontenttype="application/json",
        subject=kind,
        dataschema="twinflow:schemas/envelope/v1.json",
        twinflowsimts=str(sim_ts),
        twinflowrunid="run-0001",
        twinflowproducerid="sim",
        twinflowseq=str(seq),
        data=data,
    )


def simulate(config: Mapping[str, Any], arrivals: Sequence[tuple[int, str]]) -> list[Envelope]:
    """Each pallet arrives at its tick and is served `service_ticks` later."""
    happenings = [(tick, 0, ARRIVED, {"pallet_id": pallet}) for tick, pallet in arrivals]
    happenings += [
        (tick + int(config["service_ticks"]), 1, SERVED, {"pallet_id": pallet})
        for tick, pallet in arrivals
    ]
    return [
        envelope(seq, sim_ts=tick, kind=kind, data=data)
        for seq, (tick, _, kind, data) in enumerate(sorted(happenings, key=lambda h: h[:2]))
    ]


def patched(config: Mapping[str, Any], patch: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Enough of RFC 6902 for these tests: replace a top-level key."""
    out = dict(config)
    for op in patch:
        out[op["path"].lstrip("/")] = op["value"]
    return out


def resimulate(patch: Patch, exogenous: Inputs) -> list[Envelope]:
    arrivals = [(int(event.twinflowsimts), event.data["pallet_id"]) for event in exogenous]
    return simulate(patched(CONFIG, patch), arrivals)


def source() -> list[Envelope]:
    return simulate(CONFIG, [(0, "plt-0"), (10, "plt-1"), (20, "plt-2")])


SLOWER = ({"op": "replace", "path": "/service_ticks", "value": 9},)


# ------------------------------------------------------------- the boundary


def test_the_recorded_inputs_are_the_events_of_the_verbatim_streams_in_order():
    found = exogenous_events(reversed(source()), STREAMS)
    assert [(event.type, event.twinflowsimts) for event in found] == [
        (ARRIVED, "0"),
        (ARRIVED, "10"),
        (ARRIVED, "20"),
    ]


def test_a_stream_is_replayed_verbatim_unless_the_boundary_says_otherwise():
    assert exogenous_events(source(), STREAMS, boundary={}) == exogenous_events(source(), STREAMS)
    assert exogenous_events(source(), STREAMS, boundary={"pallet_arrivals": RESIMULATED}) == ()


@pytest.mark.parametrize(
    "path",
    [
        "/flows/0/arrival_rate_per_hour",
        "/flows/0",
        "/flows",
        "/flows/-",
        "/flows/0/arrival_rate_per_hour/unit",
    ],
)
def test_a_patch_to_what_generates_a_verbatim_stream_is_refused_by_stream_name(path):
    patch = ({"op": "replace", "path": path, "value": 12},)
    with pytest.raises(BoundaryConflict) as caught:
        replay_patch(source(), patch, streams=STREAMS, resimulate=resimulate)
    assert caught.value.stream == "pallet_arrivals"
    assert caught.value.path == path
    assert "pallet_arrivals" in str(caught.value)


def test_the_source_path_of_a_move_is_checked_too():
    patch = ({"op": "move", "from": "/flows/0/arrival_rate_per_hour", "path": "/spare"},)
    with pytest.raises(BoundaryConflict) as caught:
        replay_patch(source(), patch, streams=STREAMS, resimulate=resimulate)
    assert caught.value.path == "/flows/0/arrival_rate_per_hour"


def test_the_same_patch_runs_once_the_stream_is_declared_re_simulated():
    """The boundary is redeclared, and the engine no longer holds the stream to the record."""
    patch = ({"op": "replace", "path": "/flows/0/arrival_rate_per_hour", "value": 12},)

    def doubled(patch: Patch, exogenous: Inputs) -> list[Envelope]:
        assert exogenous == ()
        return simulate(CONFIG, [(tick, f"plt-{tick}") for tick in range(0, 30, 5)])

    run = replay_patch(
        source(),
        patch,
        streams=STREAMS,
        boundary={"pallet_arrivals": RESIMULATED},
        resimulate=doubled,
    )
    assert len(run.events) == 12
    assert not run.identical


@pytest.mark.parametrize(
    "boundary,complaint",
    [
        ({"truck_arrivals": VERBATIM}, "truck_arrivals"),
        ({"pallet_arrivals": "readiness_only"}, "readiness_only"),
    ],
)
def test_a_boundary_that_names_an_unknown_stream_or_mode_is_refused(boundary, complaint):
    with pytest.raises(CounterfactualError, match=complaint):
        replay_patch(source(), SLOWER, streams=STREAMS, boundary=boundary, resimulate=resimulate)


def test_a_patch_op_with_no_path_is_refused():
    with pytest.raises(CounterfactualError, match="path"):
        replay_patch(source(), ({"op": "replace"},), streams=STREAMS, resimulate=resimulate)


# --------------------------------------------------------- the counterfactual


def test_a_patch_to_the_facility_re_simulates_it_over_the_recorded_arrivals():
    run = replay_patch(source(), SLOWER, streams=STREAMS, resimulate=resimulate)

    assert run.source_hash == log_hash(source())
    assert run.hash == log_hash(run.events)
    assert not run.identical
    assert run.differences
    assert [event.twinflowsimts for event in run.events if event.type == SERVED] == [
        "9",
        "19",
        "29",
    ]
    assert [event.data for event in run.exogenous] == [
        {"pallet_id": "plt-0"},
        {"pallet_id": "plt-1"},
        {"pallet_id": "plt-2"},
    ]
    assert run.patch == SLOWER


def test_a_re_simulator_that_drops_a_recorded_arrival_is_caught():
    def forgetful(patch: Patch, exogenous: Inputs) -> list[Envelope]:
        return resimulate(patch, exogenous[:-1])

    with pytest.raises(BoundaryBroken, match="3 recorded .* 2"):
        replay_patch(source(), SLOWER, streams=STREAMS, resimulate=forgetful)


def test_a_re_simulator_that_moves_a_recorded_arrival_is_caught():
    def late(patch: Patch, exogenous: Inputs) -> list[Envelope]:
        return simulate(patched(CONFIG, patch), [(0, "plt-0"), (11, "plt-1"), (20, "plt-2")])

    with pytest.raises(BoundaryBroken, match="plt-1"):
        replay_patch(source(), SLOWER, streams=STREAMS, resimulate=late)


def test_a_re_simulator_that_returns_a_broken_log_is_refused():
    def gapped(patch: Patch, exogenous: Inputs) -> list[Envelope]:
        events = resimulate(patch, exogenous)
        return [events[0], *events[2:]]

    with pytest.raises(CounterfactualError, match="ENV-001"):
        replay_patch(source(), SLOWER, streams=STREAMS, resimulate=gapped)


# --------------------------------------------------------------- INV-SCN-01


def test_an_empty_patch_reproduces_the_recorded_log_hash():
    run = null_patch_identity(source(), streams=STREAMS, resimulate=resimulate)
    assert run.identical
    assert run.hash == run.source_hash
    assert run.differences == ()
    assert run.patch == ()


def test_a_re_simulator_that_cannot_reproduce_the_record_is_named_with_the_first_difference():
    def drifting(patch: Patch, exogenous: Inputs) -> list[Envelope]:
        return resimulate(({"op": "replace", "path": "/service_ticks", "value": 6},), exogenous)

    with pytest.raises(ReplayDiverged, match="first divergence at position"):
        null_patch_identity(source(), streams=STREAMS, resimulate=drifting)
