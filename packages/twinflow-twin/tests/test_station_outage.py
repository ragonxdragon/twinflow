"""An unplanned outage injected into a run of the station line.

The outage is the failing arm of a paired what-if, so the tests here hold the
three things the pairing needs: the two arms write the same tape up to the
outage, they read the same values from every stream, and the stopped work
takes exactly the service time it was dealt.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.schemas import check_log_invariants, log_hash
from twinflow.twin.flow_metrics import window_metrics
from twinflow.twin.station import (
    DistributionSpec,
    PalletArrival,
    StationLineSpec,
    StationOutage,
    StationRun,
    StationSpec,
    StationState,
    run_station_line,
)

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
TICK_HZ = 1_000
STARTED = "twinflow.twin.activity_started"
COMPLETED = "twinflow.twin.activity_completed"


def _line(
    *,
    pallets: int = 6,
    gap_ticks: int = 20_000,
    receiving_capacity: int = 1,
    putaway_capacity: int = 1,
    staging_capacity: int = 8,
) -> StationLineSpec:
    return StationLineSpec(
        line_id="outage-line",
        tick_hz=TICK_HZ,
        epoch=EPOCH,
        receiving=StationSpec(
            station_id="recv-01",
            kind="receiving",
            zone_id="dock-a",
            capacity=receiving_capacity,
            service_time=DistributionSpec(family="lognormal", scale_s=30.0, shape=0.4),
        ),
        putaway=StationSpec(
            station_id="put-01",
            kind="putaway",
            zone_id="storage-a",
            capacity=putaway_capacity,
            service_time=DistributionSpec(family="gamma", scale_s=45.0, shape=2.0),
        ),
        staging_capacity=staging_capacity,
        arrivals=tuple(
            PalletArrival(
                pallet_id=f"plt-{index:04d}",
                sku_id="sku-0001",
                qty_units=10,
                release_tick=index * gap_ticks,
            )
            for index in range(pallets)
        ),
    )


def _outage(
    station: str = "recv-01", start: int = 30_000, duration: int = 120_000
) -> StationOutage:
    return StationOutage(
        station_id=station, start_tick=start, duration_ticks=duration, failure_mode="bearing"
    )


def _ticks(run: StationRun, event_type: str, station: str) -> dict[str, int]:
    return {
        event.subject or "": int(event.twinflowsimts)
        for event in run.events
        if event.type == event_type and event.data["station_id"] == station
    }


def _durations(run: StationRun, station: str) -> dict[str, int]:
    return {
        event.subject or "": event.data["duration_ticks"]
        for event in run.events
        if event.type == COMPLETED and event.data["station_id"] == station
    }


def _down_ticks(run: StationRun, station: str) -> int:
    return sum(
        spell.duration_ticks
        for spell in run.traces[station]
        if spell.state is StationState.DOWN_UNPLANNED
    )


def test_the_two_arms_write_the_same_tape_up_to_the_outage() -> None:
    """A failing arm that differs before its failure has changed more than the failure."""
    spec = _line()
    outage = _outage()

    healthy = run_station_line(spec, seed=7)
    failed = run_station_line(spec, seed=7, outages=[outage])

    before = [e for e in healthy.events if int(e.twinflowsimts) < outage.start_tick]
    assert len(before) > 3
    assert failed.events[: len(before)] == tuple(before)
    assert failed.events[len(before)].type == "twinflow.twin.resource_failed"
    assert failed.facility_hash == healthy.facility_hash
    assert log_hash(failed.events) != log_hash(healthy.events)


def test_the_failure_and_the_repair_are_on_the_tape() -> None:
    outage = _outage()

    run = run_station_line(_line(), seed=7, outages=[outage])

    failed = next(e for e in run.events if e.type == "twinflow.twin.resource_failed")
    repaired = next(e for e in run.events if e.type == "twinflow.twin.resource_repaired")
    assert int(failed.twinflowsimts) == outage.start_tick
    assert failed.data == {
        "resource_id": "recv-01",
        "failure_mode": "bearing",
        "telemetry_signature_ref": None,
        "expected_ttr_s": 120.0,
    }
    assert int(repaired.twinflowsimts) == outage.end_tick
    assert repaired.data == {
        "resource_id": "recv-01",
        "failure_mode": "bearing",
        "ttr_s": 120.0,
        "parts_used": [],
    }
    assert run.outages == (outage,)
    check_log_invariants(run.events)


def test_the_station_is_down_for_exactly_the_outage() -> None:
    outage = _outage()

    run = run_station_line(_line(), seed=7, outages=[outage])

    down = [s for s in run.traces["recv-01"] if s.state is StationState.DOWN_UNPLANNED]
    assert [(s.start_tick, s.end_tick) for s in down] == [(outage.start_tick, outage.end_tick)]
    assert _down_ticks(run, "put-01") == 0


def test_a_stopped_pallet_takes_the_service_time_it_was_dealt() -> None:
    """The pallet in service at the failure finishes late by the length of the outage."""
    spec = _line()
    outage = _outage()
    healthy = run_station_line(spec, seed=7)
    failed = run_station_line(spec, seed=7, outages=[outage])

    started = _ticks(healthy, STARTED, "recv-01")
    done = _ticks(healthy, COMPLETED, "recv-01")
    caught = [p for p in started if started[p] < outage.start_tick <= done[p]]
    assert len(caught) == 1
    pallet = caught[0]

    assert _durations(failed, "recv-01")[pallet] == _durations(healthy, "recv-01")[pallet]
    assert _ticks(failed, STARTED, "recv-01")[pallet] == started[pallet]
    assert _ticks(failed, COMPLETED, "recv-01")[pallet] == done[pallet] + outage.duration_ticks


def test_both_arms_read_the_same_values_from_every_stream() -> None:
    """Common random numbers need the same draws in both arms, and here they are."""
    spec = _line(pallets=12, gap_ticks=15_000, receiving_capacity=2, putaway_capacity=2)
    healthy = run_station_line(spec, seed=11)
    failed = run_station_line(
        spec, seed=11, outages=[_outage(), _outage("put-01", 200_000, 90_000)]
    )

    assert _durations(failed, "recv-01") == _durations(healthy, "recv-01")
    assert sorted(_durations(failed, "put-01").values()) == sorted(
        _durations(healthy, "put-01").values()
    )
    assert failed.ledger == healthy.ledger
    assert failed.end_tick > healthy.end_tick


def test_a_down_station_starts_no_pallet_and_finishes_none() -> None:
    outage = _outage("put-01", start=100_000, duration=300_000)

    run = run_station_line(_line(pallets=10, staging_capacity=2), seed=3, outages=[outage])

    for event_type in (STARTED, COMPLETED):
        inside = [
            tick
            for tick in _ticks(run, event_type, "put-01").values()
            if outage.start_tick <= tick < outage.end_tick
        ]
        assert inside == []
    assert len(_ticks(run, COMPLETED, "put-01")) == 10


def test_a_down_putaway_station_takes_nothing_out_of_staging() -> None:
    """The buffer fills behind a down station, and the station upstream blocks."""
    outage = _outage("put-01", start=1, duration=600_000)

    run = run_station_line(
        _line(pallets=8, gap_ticks=1_000, staging_capacity=2), seed=3, outages=[outage]
    )

    assert run.max_staged_pallets == 2
    blocked = [s for s in run.traces["recv-01"] if s.state is StationState.IDLE_BLOCKED]
    assert blocked
    assert all(s.end_tick <= outage.end_tick or s.start_tick >= outage.end_tick for s in blocked)
    assert run.ledger.is_balanced
    assert run.ledger.units_putaway == 80


def test_an_outage_from_tick_zero_holds_the_first_pallet() -> None:
    outage = _outage(start=0, duration=50_000)

    run = run_station_line(_line(), seed=7, outages=[outage])

    assert min(_ticks(run, STARTED, "recv-01").values()) == outage.end_tick
    lasting = [s for s in run.traces["recv-01"] if s.duration_ticks > 0]
    assert lasting[0].state is StationState.DOWN_UNPLANNED
    assert (lasting[0].start_tick, lasting[0].end_tick) == (0, outage.end_tick)


def test_two_outages_of_one_station_each_stop_it() -> None:
    first = _outage(start=30_000, duration=40_000)
    second = _outage(start=70_000, duration=10_000)

    run = run_station_line(_line(), seed=7, outages=[second, first])

    assert run.outages == (first, second)
    assert _down_ticks(run, "recv-01") == 50_000
    failures = [e for e in run.events if e.type == "twinflow.twin.resource_failed"]
    assert [int(e.twinflowsimts) for e in failures] == [30_000, 70_000]


def test_the_same_seed_and_the_same_outage_reproduce_the_tape() -> None:
    spec = _line(receiving_capacity=2, putaway_capacity=2)

    left = run_station_line(spec, seed=5, outages=[_outage()])
    right = run_station_line(spec, seed=5, outages=[_outage()])

    assert log_hash(left.events) == log_hash(right.events)
    assert left.traces == right.traces


def test_an_outage_the_line_cannot_hold_is_refused() -> None:
    spec = _line()

    with pytest.raises(ValueError, match="names station"):
        run_station_line(spec, seed=1, outages=[_outage("put-99")])
    with pytest.raises(ValueError, match="overlap"):
        run_station_line(spec, seed=1, outages=[_outage(start=10), _outage(start=20)])


def test_downtime_lowers_availability_and_leaves_the_other_station_at_one() -> None:
    outage = _outage()
    run = run_station_line(_line(), seed=7, outages=[outage])

    metrics = window_metrics(
        run,
        upstream="recv-01",
        downstream="put-01",
        ideal_cycle_time_s={"recv-01": 30.0, "put-01": 45.0},
    )

    expected = (run.end_tick - outage.duration_ticks) / run.end_tick
    assert metrics.oee["recv-01"].availability == pytest.approx(expected)
    assert metrics.oee["put-01"].availability == 1.0


def test_a_long_outage_makes_the_down_station_the_headline_bottleneck() -> None:
    """Putaway is the slower station, and a long stop of receiving outweighs it."""
    spec = _line(pallets=4, gap_ticks=5_000)
    healthy = run_station_line(spec, seed=7)
    failed = run_station_line(spec, seed=7, outages=[_outage(start=1_000, duration=3_600_000)])

    def headline(run: StationRun) -> str:
        report = window_metrics(run, upstream="recv-01", downstream="put-01").bottleneck
        return report.headline_resource[1]

    assert headline(healthy) == "put-01"
    assert headline(failed) == "recv-01"


@st.composite
def outage_sets(draw: st.DrawFn) -> tuple[StationOutage, ...]:
    """Up to two outages per station, laid end to end so none overlap."""
    outages: list[StationOutage] = []
    for station in ("recv-01", "put-01"):
        cursor = 0
        for _ in range(draw(st.integers(min_value=0, max_value=2))):
            start = cursor + draw(st.integers(min_value=0, max_value=200_000))
            duration = draw(st.integers(min_value=1, max_value=300_000))
            outages.append(_outage(station, start, duration))
            cursor = start + duration
    return tuple(outages)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(
    outages=outage_sets(),
    seed=st.integers(min_value=0, max_value=2**32 - 1),
    receiving_capacity=st.integers(min_value=1, max_value=3),
    putaway_capacity=st.integers(min_value=1, max_value=3),
    staging_capacity=st.integers(min_value=1, max_value=4),
    gap_ticks=st.sampled_from((0, 5_000, 40_000)),
)
def test_the_invariants_of_the_line_hold_under_any_outages(
    outages: tuple[StationOutage, ...],
    seed: int,
    receiving_capacity: int,
    putaway_capacity: int,
    staging_capacity: int,
    gap_ticks: int,
) -> None:
    """Conservation, trace closure, a monotone clock, and the same draws as the healthy arm."""
    spec = _line(
        pallets=7,
        gap_ticks=gap_ticks,
        receiving_capacity=receiving_capacity,
        putaway_capacity=putaway_capacity,
        staging_capacity=staging_capacity,
    )

    healthy = run_station_line(spec, seed=seed)
    run = run_station_line(spec, seed=seed, outages=outages)

    assert run.ledger.is_balanced
    assert run.ledger.units_putaway == 70
    assert 0 <= run.max_staged_pallets <= staging_capacity

    stamps = [int(event.twinflowsimts) for event in run.events]
    assert stamps == sorted(stamps)

    for station in ("recv-01", "put-01"):
        spells = run.traces[station]
        assert spells[0].start_tick == 0
        assert spells[-1].end_tick == run.end_tick
        for earlier, later in zip(spells, spells[1:], strict=False):
            assert earlier.end_tick == later.start_tick
        own = [o for o in outages if o.station_id == station]
        assert _down_ticks(run, station) == sum(o.duration_ticks for o in own)
        for outage in own:
            for event_type in (STARTED, COMPLETED):
                ticks = _ticks(run, event_type, station).values()
                assert not [t for t in ticks if outage.start_tick <= t < outage.end_tick]

    assert _durations(run, "recv-01") == _durations(healthy, "recv-01")
    assert sorted(_durations(run, "put-01").values()) == sorted(
        _durations(healthy, "put-01").values()
    )
