"""Flow metrics read off a run: the definitions of twin-core sections 3.4 to 5.5.

Hand-built traces pin the arithmetic to numbers worked on paper. Real runs pin
the invariants: INV-TWIN-08 on OEE, utilization inside [0, 1], and the same
report from the same seed.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest

from twinflow.twin.flow_metrics import (
    WIP_SAMPLED,
    Distribution,
    MetricError,
    bottleneck_report,
    oee_breakdown,
    quantile,
    units_in_system,
    window_metrics,
)
from twinflow.twin.station import (
    DistributionSpec,
    PalletArrival,
    StateSpell,
    StationLineSpec,
    StationSpec,
    StationState,
    run_station_line,
)

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
HZ = 1_000
RECV, PUT = "recv-01", "put-01"


def _line(pallets: int, *, gap_s: float, recv_s: float, put_s: float, staging: int = 4):
    return StationLineSpec(
        line_id="flow-line",
        tick_hz=HZ,
        epoch=EPOCH,
        receiving=StationSpec(
            station_id=RECV,
            kind="receiving",
            zone_id="dock-a",
            capacity=1,
            service_time=DistributionSpec(family="lognormal", scale_s=recv_s, shape=0.2),
        ),
        putaway=StationSpec(
            station_id=PUT,
            kind="putaway",
            zone_id="storage-a",
            capacity=1,
            service_time=DistributionSpec(family="lognormal", scale_s=put_s, shape=0.2),
        ),
        staging_capacity=staging,
        arrivals=tuple(
            PalletArrival(
                pallet_id=f"plt-{i:04d}",
                sku_id="sku-0001",
                qty_units=10,
                release_tick=round(i * gap_s * HZ),
            )
            for i in range(pallets)
        ),
    )


def _metrics(run, **kwargs):
    return window_metrics(run, upstream=RECV, downstream=PUT, **kwargs)


# --------------------------------------------------------------- arithmetic


def test_quantiles_follow_hyndman_and_fan_type_seven():
    """Type 7 is R's and numpy's default; a reader checking there gets this."""
    values = [1.0, 2.0, 3.0, 4.0]
    assert quantile(values, 0.5) == 2.5
    assert quantile(values, 0.9) == pytest.approx(3.7)
    assert Distribution.of([]).n == 0


def test_oee_is_the_product_of_its_three_factors():
    oee = oee_breakdown(
        planned_ticks=100_000,
        down_ticks=10_000,
        run_ticks=80_000,
        ideal_cycle_time_s=5.0,
        total_count=15,
        good_count=12,
        tick_hz=HZ,
    )
    assert oee.availability == pytest.approx(0.9)
    assert oee.performance == pytest.approx(75 / 90)
    assert oee.quality == pytest.approx(0.8)
    assert oee.oee == pytest.approx(0.9 * 75 / 90 * 0.8, abs=1e-12)
    assert oee.oee <= min(oee.availability, oee.performance, oee.quality)


def test_oee_over_no_planned_time_is_refused():
    with pytest.raises(MetricError):
        oee_breakdown(
            planned_ticks=0,
            down_ticks=0,
            run_ticks=0,
            ideal_cycle_time_s=1.0,
            total_count=0,
            good_count=0,
            tick_hz=HZ,
        )


def test_blocking_is_charged_to_the_downstream_constraint():
    """The upstream station spends 40 s blocked by a full buffer. Utilization
    alone would rank it first; the blocking detector names its cause."""
    traces = {
        RECV: (
            StateSpell(StationState.RUNNING, 0, 50_000),
            StateSpell(StationState.IDLE_BLOCKED, 50_000, 90_000),
            StateSpell(StationState.RUNNING, 90_000, 100_000),
        ),
        PUT: (
            StateSpell(StationState.IDLE_STARVED, 0, 10_000),
            StateSpell(StationState.RUNNING, 10_000, 100_000),
        ),
    }
    report = bottleneck_report(
        traces, upstream=RECV, downstream=PUT, start=0, end=100_000, tick_hz=HZ
    )
    assert report.by_blocking_starving[0] == (("station", PUT), 40.0)
    assert report.by_active_period[0][0] == ("station", PUT)
    assert report.headline_resource == ("station", PUT)
    assert report.by_utilization[0] == (("station", PUT), 0.9)


def test_disagreeing_detectors_are_reported_rather_than_resolved_quietly():
    traces = {
        RECV: (
            StateSpell(StationState.RUNNING, 0, 30_000),
            StateSpell(StationState.IDLE_BLOCKED, 30_000, 100_000),
        ),
        PUT: tuple(
            StateSpell(
                StationState.RUNNING if i % 2 else StationState.IDLE_STARVED,
                i * 10_000,
                (i + 1) * 10_000,
            )
            for i in range(10)
        ),
    }
    report = bottleneck_report(
        traces, upstream=RECV, downstream=PUT, start=0, end=100_000, tick_hz=HZ
    )
    assert not report.agreement
    assert "disagree" in report.headline_rationale


# ---------------------------------------------------------------- real runs


@pytest.fixture(scope="module")
def slow_putaway():
    return run_station_line(_line(20, gap_s=20.0, recv_s=15.0, put_s=30.0), seed=7)


def test_a_slow_putaway_station_is_named_the_bottleneck(slow_putaway):
    report = _metrics(slow_putaway).bottleneck
    assert report.headline_resource == ("station", PUT)


def test_throughput_counts_the_units_stored(slow_putaway):
    metrics = _metrics(slow_putaway)
    assert metrics.throughput_units == slow_putaway.ledger.units_putaway
    assert metrics.flow_time_s.n == 20


def test_utilization_lies_in_the_unit_interval(slow_putaway):
    for value in _metrics(slow_putaway).utilization.values():
        assert 0.0 <= value <= 1.0


def test_oee_satisfies_inv_twin_08_on_a_real_run(slow_putaway):
    metrics = _metrics(slow_putaway, ideal_cycle_time_s={RECV: 12.0, PUT: 25.0})
    for oee in metrics.oee.values():
        for factor in (oee.availability, oee.performance, oee.quality):
            assert 0.0 <= factor <= 1.0
        assert math.isclose(
            oee.oee, oee.availability * oee.performance * oee.quality, abs_tol=1e-12
        )


def test_oee_without_an_ideal_cycle_time_is_omitted_and_said_so(slow_putaway):
    metrics = _metrics(slow_putaway)
    assert metrics.oee == {}
    assert any("ideal cycle time" in note for note in metrics.notes)


def test_takt_is_available_time_over_demand_and_absent_without_demand(slow_putaway):
    assert _metrics(slow_putaway).takt_s is None
    assert _metrics(slow_putaway, demand_units=10, available_time_s=600.0).takt_s == 60.0


def test_littles_law_closes_over_a_whole_run(slow_putaway):
    """Over a window that starts and ends empty, L equals lambda times W exactly
    up to the units-per-pallet scale: L counts units, so W is scaled by 10."""
    law = _metrics(slow_putaway).little_law
    assert law.l_units == pytest.approx(10 * law.lambda_per_s * law.w_s, rel=1e-9)


def test_the_same_seed_produces_the_same_report():
    spec = _line(12, gap_s=10.0, recv_s=8.0, put_s=9.0)
    a = _metrics(run_station_line(spec, seed=3))
    b = _metrics(run_station_line(spec, seed=3))
    assert a == b


def test_an_empty_window_is_refused(slow_putaway):
    with pytest.raises(MetricError):
        _metrics(slow_putaway, window=(5, 5))


# ------------------------------------------------------- the units in system


def _sampled_level(run, at: int) -> int:
    """The level the line last published at or before `at`."""
    level = 0
    for event in run.events:
        if int(event.twinflowsimts) > at:
            break
        if event.type == WIP_SAMPLED:
            level = int(event.data["units"])
    return level


def test_the_units_in_system_hold_the_quantity_the_line_sampled(slow_putaway):
    """Two paths to one number. The listing walks the created and completed
    events, and the sample is the level the line published as it ran."""
    end = slow_putaway.end_tick
    held = []
    for at in (end // 8, end // 4, end // 2, 3 * end // 4):
        units = units_in_system(slow_putaway, downstream=PUT, at_tick=at)
        assert sum(unit.qty_units for unit in units) == _sampled_level(slow_putaway, at)
        held.append(len(units))
    assert max(held) > 1


def test_the_units_in_system_come_oldest_first_and_once_each(slow_putaway):
    units = units_in_system(slow_putaway, downstream=PUT, at_tick=slow_putaway.end_tick // 2)

    assert [unit.created_tick for unit in units] == sorted(unit.created_tick for unit in units)
    assert len({unit.unit_id for unit in units}) == len(units)
    assert {unit.sku_id for unit in units} == {"sku-0001"}


def test_a_run_that_stored_every_pallet_ends_with_none_in_system(slow_putaway):
    assert _metrics(slow_putaway).flow_time_s.n == 20
    assert units_in_system(slow_putaway, downstream=PUT) == ()


def test_a_pallet_still_in_the_line_at_the_horizon_is_in_system():
    spec = _line(20, gap_s=20.0, recv_s=15.0, put_s=30.0)
    cut = run_station_line(spec, seed=7, horizon_ticks=300 * HZ)
    units = units_in_system(cut, downstream=PUT)

    assert units
    assert sum(unit.qty_units for unit in units) == _sampled_level(cut, cut.end_tick)


@pytest.mark.parametrize("at", [-1, 10**12])
def test_an_instant_outside_the_run_is_refused(slow_putaway, at):
    with pytest.raises(MetricError, match="outside the run"):
        units_in_system(slow_putaway, downstream=PUT, at_tick=at)
