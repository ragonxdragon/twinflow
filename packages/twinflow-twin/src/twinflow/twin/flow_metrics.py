"""Takt, cycle time, WIP, utilization, OEE, and the bottleneck, read off one run.

docs/design/twin-core.md sections 3.4, 5.4, and 5.5 define every number here,
and this module follows those definitions rather than restating them loosely.
Two departures from the section are deliberate and named:

- The section computes metrics by SQL over the tape in DuckDB. DuckDB sits
  behind the `delta` extra of foundations 2.7, and the base install of this
  package carries no SQL engine, so the same definitions are computed here in
  Python over the same events. The tape is the single input either way, which
  is the property E26(b) needs: there is one tape and one definition per number.
- Warm-up truncation by Welch's procedure and batch-means intervals need
  replications this module is not handed. A window is the caller's choice, and
  every distribution reports its `n` so a reader can tell a thin window apart.

Everything is integer ticks until the last division, and every collection that
reaches an output is sorted, so two runs of one seed produce equal reports.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from twinflow.schemas import Envelope
from twinflow.twin.station import StateSpell, StationRun, StationState

CREATED = "twinflow.twin.pallet_created"
COMPLETED = "twinflow.twin.activity_completed"
WIP_SAMPLED = "twinflow.twin.wip_sampled"

#: Below this time-weighted WIP the Little's law residual is suppressed, per
#: section 5.4: a residual over a near-zero L is large for a correct simulation.
LITTLE_LAW_MIN_L = 1.0

#: States a resource is active in for the Roser active-period method. Waiting,
#: whether for work or for room downstream, is inactive. A down station waits
#: on neither neighbor, so by that rule its outage is part of its active period.
ACTIVE_STATES = frozenset({StationState.RUNNING, StationState.DOWN_UNPLANNED})


class MetricError(ValueError):
    """A window or an input the definitions cannot be applied to."""


@dataclass(frozen=True)
class Distribution:
    """A sample reported as quantiles, never as a bare mean."""

    n: int
    mean: float | None
    p50: float | None
    p90: float | None
    p95: float | None
    max: float | None

    @classmethod
    def of(cls, values: Sequence[float]) -> Distribution:
        if not values:
            return cls(n=0, mean=None, p50=None, p90=None, p95=None, max=None)
        ordered = sorted(values)
        return cls(
            n=len(ordered),
            mean=math.fsum(ordered) / len(ordered),
            p50=quantile(ordered, 0.50),
            p90=quantile(ordered, 0.90),
            p95=quantile(ordered, 0.95),
            max=ordered[-1],
        )


def quantile(ordered: Sequence[float], q: float) -> float:
    """Linear interpolation between order statistics, Hyndman and Fan type 7.

    Type 7 is the default of R's `quantile` and of numpy, so a reader checking a
    number in either tool gets the same value.
    """
    if not ordered:
        raise MetricError("the quantile of an empty sample is undefined")
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


@dataclass(frozen=True)
class StationCycleTime:
    """Section 5.4 reports cycle time two ways, because practice means two things."""

    processing_time_s: Distribution
    departure_interval_s: Distribution


@dataclass(frozen=True)
class OeeBreakdown:
    """Section 3.4, under the Nakajima convention.

    INV-TWIN-08: A, P, and Q each lie in [0, 1], and `oee == a * p * q`.
    """

    availability: float
    performance: float
    quality: float
    oee: float
    planned_production_time_s: float
    run_time_s: float
    ideal_cycle_time_s: float
    total_count: int
    good_count: int
    convention: Literal["nakajima"] = "nakajima"


@dataclass(frozen=True)
class LittleLaw:
    """L, lambda, W, and the residual between L and lambda times W."""

    l_units: float
    lambda_per_s: float
    w_s: float | None
    residual_pct: float | None
    suppressed_reason: str | None


ResourceRef = tuple[Literal["station"], str]
RankedResources = tuple[tuple[ResourceRef, float], ...]


@dataclass(frozen=True)
class BottleneckReport:
    """Section 5.5: three detectors, all published, headline from active period."""

    by_utilization: RankedResources
    by_active_period: RankedResources
    by_blocking_starving: RankedResources
    agreement: bool
    headline_resource: ResourceRef
    headline_rationale: str


@dataclass(frozen=True)
class WindowMetrics:
    """Section 3.4, for the fields a receiving and putaway line can produce."""

    run_id: str
    window_start_s: float
    window_end_s: float
    takt_s: float | None
    throughput_units: int
    throughput_per_hour: float
    flow_time_s: Distribution
    station_cycle_time_s: Mapping[str, StationCycleTime]
    wip_time_weighted_mean: float
    wip_max: int
    utilization: Mapping[str, float]
    oee: Mapping[str, OeeBreakdown]
    little_law: LittleLaw
    bottleneck: BottleneckReport
    notes: tuple[str, ...] = field(default=())


def _ticks(event: Envelope) -> int:
    return int(event.twinflowsimts)


def _overlap(spell: StateSpell, start: int, end: int) -> int:
    return max(0, min(spell.end_tick, end) - max(spell.start_tick, start))


def _state_ticks(spells: Sequence[StateSpell], start: int, end: int) -> dict[StationState, int]:
    totals: dict[StationState, int] = {state: 0 for state in StationState}
    for spell in spells:
        totals[spell.state] += _overlap(spell, start, end)
    return totals


def _wip_integral(events: Sequence[Envelope], start: int, end: int) -> tuple[float, int]:
    """The exact integral of the WIP step function over the window, and its max.

    Every change in units in system emits one `wip_sampled`, so the step function
    is exact rather than polled. The level before the first sample is zero,
    which is the empty line the model starts from.
    """
    level = 0
    level_since = start
    area = 0
    peak = 0
    for event in events:
        if event.type != WIP_SAMPLED:
            continue
        at = _ticks(event)
        units = int(event.data["units"])
        if at <= start:
            level = units
            continue
        if at > end:
            break
        area += level * (at - level_since)
        peak = max(peak, level)
        level, level_since = units, at
    area += level * (end - level_since)
    peak = max(peak, level)
    return area, peak


def _rank(scores: Mapping[str, float]) -> RankedResources:
    """Highest first, then by id, so a tie has one order on every machine."""
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return tuple((("station", station), score) for station, score in ordered)


def _mean_active_period(spells: Sequence[StateSpell], start: int, end: int) -> float:
    """Roser, Nakano, and Tanaka (2001): the average duration of active periods.

    Adjacent active spells are one period: a state change between two active
    states does not end the period, and an inactive spell does.
    """
    periods: list[int] = []
    current = 0
    for spell in spells:
        span = _overlap(spell, start, end)
        if span == 0:
            continue
        if spell.state in ACTIVE_STATES:
            current += span
        elif current:
            periods.append(current)
            current = 0
    if current:
        periods.append(current)
    return math.fsum(periods) / len(periods) if periods else 0.0


def bottleneck_report(
    traces: Mapping[str, Sequence[StateSpell]],
    *,
    upstream: str,
    downstream: str,
    start: int,
    end: int,
    tick_hz: int,
) -> BottleneckReport:
    """The three detectors of section 5.5 over a two-station serial line.

    The blocking and starving detector attributes each loss to the neighbor
    that caused it: an upstream station blocked by a full buffer charges the
    downstream station, and a starved downstream station charges the upstream
    one. That is what points the detector at the constraint rather than at its
    victim.
    """
    window = end - start
    if window <= 0:
        raise MetricError(f"the window [{start}, {end}) is empty")
    stations = sorted(traces)
    states = {station: _state_ticks(traces[station], start, end) for station in stations}

    utilization = {s: states[s][StationState.RUNNING] / window for s in stations}
    active = {s: _mean_active_period(traces[s], start, end) / tick_hz for s in stations}
    blame = {s: 0.0 for s in stations}
    blame[downstream] += states[upstream][StationState.IDLE_BLOCKED] / tick_hz
    blame[upstream] += states[downstream][StationState.IDLE_STARVED] / tick_hz

    by_utilization = _rank(utilization)
    by_active = _rank(active)
    by_blame = _rank(blame)
    leaders = {by_utilization[0][0], by_active[0][0], by_blame[0][0]}
    agreement = len(leaders) == 1
    headline = by_active[0][0]
    rationale = f"{headline[1]} has the longest mean active period, {by_active[0][1]:.1f} s; " + (
        "all three detectors agree"
        if agreement
        else "the detectors disagree, which is a shifting bottleneck rather than a defect"
    )
    return BottleneckReport(
        by_utilization=by_utilization,
        by_active_period=by_active,
        by_blocking_starving=by_blame,
        agreement=agreement,
        headline_resource=headline,
        headline_rationale=rationale,
    )


@dataclass(frozen=True)
class UnitInSystem:
    """One unit that was created and that the last station has not completed."""

    unit_id: str
    sku_id: str
    qty_units: int
    created_tick: int


def units_in_system(
    run: StationRun, *, downstream: str, at_tick: int | None = None
) -> tuple[UnitInSystem, ...]:
    """The units in the system at one instant, oldest first.

    A unit is in the system from its `pallet_created` event until `downstream`
    completes it, which is the span `wip_sampled` counts its quantity for.
    `at_tick` defaults to the end of the run, and an event at `at_tick` itself
    has happened. Two units created on one tick come in id order.
    """
    at = run.end_tick if at_tick is None else at_tick
    if not 0 <= at <= run.end_tick:
        raise MetricError(f"tick {at} is outside the run, which covers [0, {run.end_tick}]")
    held: dict[str, UnitInSystem] = {}
    for event in run.events:
        when = _ticks(event)
        if when > at:
            break
        unit = event.subject or ""
        if event.type == CREATED:
            held[unit] = UnitInSystem(
                unit_id=unit,
                sku_id=str(event.data["sku_id"]),
                qty_units=int(event.data["qty_units"]),
                created_tick=when,
            )
        elif event.type == COMPLETED and event.data["station_id"] == downstream:
            held.pop(unit, None)
    return tuple(sorted(held.values(), key=lambda unit: (unit.created_tick, unit.unit_id)))


def oee_breakdown(
    *,
    planned_ticks: int,
    down_ticks: int,
    run_ticks: int,
    ideal_cycle_time_s: float,
    total_count: int,
    good_count: int,
    tick_hz: int,
) -> OeeBreakdown:
    """Nakajima OEE. Availability is operating over planned time, performance
    is ideal cycle time times count over operating time, quality is good over
    total. Performance is capped at 1, which is where an ideal cycle time
    slower than the observed one lands, and the cap is the convention's."""
    if planned_ticks <= 0:
        raise MetricError("OEE over a window with no planned production time is undefined")
    if ideal_cycle_time_s <= 0:
        raise MetricError("the ideal cycle time is a positive duration")
    operating = planned_ticks - down_ticks
    availability = operating / planned_ticks
    run_s = run_ticks / tick_hz
    performance = (
        min(1.0, ideal_cycle_time_s * total_count / (operating / tick_hz)) if operating else 0.0
    )
    quality = good_count / total_count if total_count else 0.0
    return OeeBreakdown(
        availability=availability,
        performance=performance,
        quality=quality,
        oee=availability * performance * quality,
        planned_production_time_s=planned_ticks / tick_hz,
        run_time_s=run_s,
        ideal_cycle_time_s=ideal_cycle_time_s,
        total_count=total_count,
        good_count=good_count,
    )


def window_metrics(
    run: StationRun,
    *,
    upstream: str,
    downstream: str,
    demand_units: int | None = None,
    available_time_s: float | None = None,
    ideal_cycle_time_s: Mapping[str, float] | None = None,
    window: tuple[int, int] | None = None,
) -> WindowMetrics:
    """Every section 3.4 number this line produces, over one window of the tape.

    `window` is in ticks and defaults to the whole run. `takt_s` needs the
    demand for the window and is None without it, rather than inferred from
    throughput, which would make takt equal to the observed cycle by definition.
    OEE needs an ideal cycle time per station and is omitted for a station that
    has none, with a note saying so.
    """
    start, end = window if window is not None else (0, run.end_tick)
    if end <= start:
        raise MetricError(f"the window [{start}, {end}) is empty")
    hz = run.tick_hz
    span_s = (end - start) / hz
    notes: list[str] = []

    created: dict[str, int] = {}
    finished: dict[str, list[int]] = {}
    durations: dict[str, list[float]] = {}
    stored_units = 0
    flow: list[float] = []
    for event in run.events:
        at = _ticks(event)
        if event.type == CREATED:
            created[event.subject or ""] = at
        elif event.type == COMPLETED and start <= at <= end:
            station = event.data["station_id"]
            finished.setdefault(station, []).append(at)
            durations.setdefault(station, []).append(float(event.data["duration_s"]))
            if station == downstream:
                stored_units += int(event.data["attrs"]["qty_units"])
                born = created.get(event.subject or "")
                if born is not None:
                    flow.append((at - born) / hz)

    stations = sorted(run.traces)
    cycle: dict[str, StationCycleTime] = {}
    for station in stations:
        departures = sorted(finished.get(station, []))
        gaps = [(b - a) / hz for a, b in zip(departures, departures[1:], strict=False)]
        cycle[station] = StationCycleTime(
            processing_time_s=Distribution.of(durations.get(station, [])),
            departure_interval_s=Distribution.of(gaps),
        )

    states = {s: _state_ticks(run.traces[s], start, end) for s in stations}
    utilization = {s: states[s][StationState.RUNNING] / (end - start) for s in stations}

    oee: dict[str, OeeBreakdown] = {}
    for station in stations:
        ideal = (ideal_cycle_time_s or {}).get(station)
        if ideal is None:
            notes.append(f"no ideal cycle time for {station}, so its OEE is not computed")
            continue
        count = len(finished.get(station, []))
        oee[station] = oee_breakdown(
            planned_ticks=end - start,
            down_ticks=states[station][StationState.DOWN_UNPLANNED],
            run_ticks=states[station][StationState.RUNNING],
            ideal_cycle_time_s=ideal,
            total_count=count,
            # No scrap source is modeled on this line, per the material ledger.
            good_count=count,
            tick_hz=hz,
        )

    area, peak = _wip_integral(run.events, start, end)
    wip_mean = area / (end - start)

    departures = len(finished.get(downstream, []))
    lam = departures / span_s
    w = math.fsum(flow) / len(flow) if flow else None
    if wip_mean < LITTLE_LAW_MIN_L:
        little = LittleLaw(wip_mean, lam, w, None, f"L is {wip_mean:.3f}, below {LITTLE_LAW_MIN_L}")
    elif w is None:
        little = LittleLaw(wip_mean, lam, None, None, "no pallet completed in the window")
    else:
        residual = 100.0 * abs(wip_mean - lam * w) / wip_mean
        little = LittleLaw(wip_mean, lam, w, residual, None)

    takt = None
    if demand_units:
        takt = (available_time_s if available_time_s is not None else span_s) / demand_units
    else:
        notes.append("no demand for the window, so takt is not computed")

    return WindowMetrics(
        run_id=run.run_id,
        window_start_s=start / hz,
        window_end_s=end / hz,
        takt_s=takt,
        throughput_units=stored_units,
        throughput_per_hour=stored_units / span_s * 3600.0,
        flow_time_s=Distribution.of(flow),
        station_cycle_time_s=cycle,
        wip_time_weighted_mean=wip_mean,
        wip_max=peak,
        utilization=utilization,
        oee=oee,
        little_law=little,
        bottleneck=bottleneck_report(
            run.traces, upstream=upstream, downstream=downstream, start=start, end=end, tick_hz=hz
        ),
        notes=tuple(notes),
    )
