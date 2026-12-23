"""The agent's tools, wired to the producers of one recorded run.

twinflow-agent declares a port for every producer its tools read and imports
none of them, because the run, the flow metrics, and the statistics live in
sibling domain packages (A1.3). This module sits in the apps layer, where all of
them may be imported, and fills each port from one run of the receiving and
putaway line:

    MetricValueSource   `RunMetrics`, the twin's `window_metrics` over the window
                        asked about, for the ids profiles/micro_fulfillment.metrics.yaml
                        declares
    FindingsSource      `RunFindings`, `twinflow.lss.cycle_time_findings` over the
                        run's tape against the service times the line declares,
                        the pipeline the recorded-run dashboard serves
    CapabilityEngine    `RunCapability`, `twinflow.lss.capability` over the flow
                        time of every pallet put away inside the window
    WhatIfRunner        `TwinWhatIf`, the line rerun with the patched config at the
                        request's seed, one replication index per replication in
                        both arms, and the arms handed to `twinflow.lss.compare`
    ArtifactSink        `twinflow.agent.DirectoryArtifactSink` over a directory
                        the caller names
    BottleneckSource    `RunBottleneck`, the three detectors of the twin's
                        `window_metrics` over the window asked about
    WorkInProcessSource `RunWorkInProcess`, the twin's `units_in_system` at the
                        instant asked about

A run is the one a case's truth came from: the suite spec in
configs/evals/core.yaml, its facility profile, one arrival rate, and one seed,
run through `twinflow.evals.generate.line_for` exactly as the generator runs it.

Nothing here computes a statistic. A number reaches the agent from the twin's
own metric definitions or from the LSS engine, and a selection either producer
cannot answer is a `ToolError` that says why, never a zero.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from twinflow.agent import (
    ArtifactSink,
    BottleneckReading,
    MetricDefinitionEcho,
    MetricSelection,
    RunContext,
    SpecLimitsOverride,
    TimeWindow,
    ToolError,
    ToolRegistry,
    ToolUnanswerable,
    WhatIfRequest,
    build_default_registry,
)
from twinflow.evals.cases import RunRef
from twinflow.evals.generate import SuiteSpec, Variant, _load_profile, _Profile, line_for
from twinflow.lss import (
    CycleTimeStandard,
    Finding,
    SpecLimits,
    TestResult,
    capability,
    compare,
    cycle_time_findings,
)
from twinflow.lss.errors import LssError
from twinflow.twin import (
    RECEIVING_STREAM,
    SERVICE_STREAM,
    StationLineSpec,
    StationRun,
    WindowMetrics,
    run_station_line,
    units_in_system,
    window_metrics,
)

#: The governed registry `query_metric` resolves against for this line.
RUN_METRICS_REGISTRY = Path("profiles/micro_fulfillment.metrics.yaml")

#: The suite spec a run is rebuilt from, relative to the repository root.
RUN_SUITE_SPEC = Path("configs/evals/core.yaml")

CREATED = "twinflow.twin.pallet_created"
COMPLETED = "twinflow.twin.activity_completed"
STARTED = "twinflow.twin.activity_started"

#: The KPI this runner measures. `run_whatif` completes the rest of its KPI
#: table with the records `twinflow.agent.WHATIF_KPI_TABLE` declares (E6, E7).
WHATIF_THROUGHPUT = "twin.throughput.units_per_hour"


@dataclass(frozen=True)
class RecordedRun:
    """One run of the line, with everything needed to rebuild or rerun it."""

    root: Path
    spec: SuiteSpec
    profile: _Profile
    document: dict[str, Any]
    variant: Variant
    seed: int
    line: StationLineSpec
    run: StationRun
    _metrics: dict[tuple[int, int], WindowMetrics] = field(
        default_factory=dict, compare=False, repr=False
    )

    @classmethod
    def record(
        cls,
        root: Path | str,
        *,
        variant: str,
        seed: int,
        spec_path: Path | str = RUN_SUITE_SPEC,
    ) -> RecordedRun:
        """Run the line for one arrival-rate variant of the suite at one seed."""
        base = Path(root)
        spec = SuiteSpec.load(base / spec_path)
        chosen = {v.id: v for v in spec.variants}
        if variant not in chosen:
            raise ValueError(
                f"the suite declares variants {sorted(chosen)}, and {variant!r} is not one"
            )
        profile = _load_profile(base, spec.facility_profile)
        document = yaml.safe_load((base / spec.facility_profile).read_text(encoding="utf-8"))
        line = line_for(spec, profile, chosen[variant])
        run = run_station_line(line, seed=seed, horizon_ticks=profile.horizon_s * profile.tick_hz)
        return cls(base, spec, profile, document, chosen[variant], seed, line, run)

    @classmethod
    def for_ref(
        cls, root: Path | str, ref: RunRef, *, spec_path: Path | str = RUN_SUITE_SPEC
    ) -> RecordedRun:
        """The run an eval case's truth came from, checked against the case."""
        recorded = cls.record(root, variant=ref.variant, seed=ref.seed, spec_path=spec_path)
        if recorded.ref != ref:
            raise ValueError(
                f"the case names {ref.model_dump()}, and the suite spec rebuilds "
                f"{recorded.ref.model_dump()}. The case file is stale; regenerate it"
            )
        return recorded

    @property
    def ref(self) -> RunRef:
        return RunRef(
            facility_profile=self.profile.path,
            variant=self.variant.id,
            arrival_rate_per_hour=self.variant.arrival_rate_per_hour,
            seed=self.seed,
            horizon_s=self.profile.horizon_s,
            tick_hz=self.profile.tick_hz,
        )

    @property
    def upstream(self) -> str:
        return self.spec.receiving_station

    @property
    def downstream(self) -> str:
        return self.spec.putaway_station

    def metrics(self, window: tuple[int, int]) -> WindowMetrics:
        """`window_metrics` over `window` in ticks, computed once per window."""
        if window not in self._metrics:
            self._metrics[window] = window_metrics(
                self.run, upstream=self.upstream, downstream=self.downstream, window=window
            )
        return self._metrics[window]

    def inside(self, window: TimeWindow) -> tuple[int, int]:
        """The window as ticks, refused when any of it falls outside the run."""
        start, end = window.start_sim_ticks, window.end_sim_ticks
        last = self.run.end_tick
        hz = self.run.tick_hz
        if start >= last:
            raise ToolError(
                f"the run ends at tick {last} ({last // hz} s), so the window "
                f"[{start}, {end}) starts after it and holds no events"
            )
        if end > last:
            raise ToolError(
                f"the window [{start}, {end}) ends after the run does, at tick {last} "
                f"({last // hz} s). Ask about a window inside [0, {last})"
            )
        return start, end

    def run_context(self) -> RunContext:
        """What a planner needs to know about this run to form valid calls.

        Sim ticks, the stations, and the patch paths are not in an eval
        question and a model cannot guess them, so the answerer hands them to
        the pipeline as the run's facts. The question stays the question. The
        metrics are not listed here: the plan prompt lists them from the
        registry, with what each one measures.
        """
        hz = self.run.tick_hz
        hours = self.profile.horizon_s // 3600
        stations = self.document["layout"]["stations"]
        listed = "; ".join(
            f"{s['id']} ({s['type']}, capacity {s['capacity']}, patch path "
            f"/layout/stations/{index}/capacity)"
            for index, s in enumerate(stations)
        )
        return RunContext(
            window=TimeWindow(start_sim_ticks=0, end_sim_ticks=self.run.end_tick),
            tick_hz=hz,
            facts=(
                f"The shift is {hours} hours. Hour h of the shift is ticks "
                f"[(h-1)*{3600 * hz}, h*{3600 * hz}). A metric sliced by hour names its "
                f"rows hour-1 on.",
                f"Stations: {listed}.",
                f"Receiving feeds a staging buffer of {self.line.staging_capacity} pallets, "
                f"and putaway empties it.",
                f"run_whatif patches the facility profile at the patch paths above, and its "
                f"replications use this run's seed, {self.seed}.",
            ),
        )


# --------------------------------------------------------------------------
# query_metric
# --------------------------------------------------------------------------


class RunMetrics:
    """`MetricValueSource` over one run, through the twin's own definitions."""

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded

    def metric_value(self, selection: MetricSelection, definition: MetricDefinitionEcho) -> object:
        recorded = self._run
        station = _station_filter(selection, recorded)
        window = recorded.inside(selection.time_window)
        scanned = len(recorded.run.events)
        metric = selection.metric
        if not selection.dimensions:
            value = self._scalar(metric, window, station)
            return {"value": _decimal(value), "rows_scanned": scanned}
        if len(selection.dimensions) != 1:
            raise ToolError(
                f"this run slices by one dimension per call, and the selection names "
                f"{selection.dimensions}. Ask once for each"
            )
        dimension = selection.dimensions[0]
        if dimension == "station":
            rows = self._by_station(metric, window, station)
        elif dimension == "hour":
            rows = self._by_hour(metric, window, station)
        elif dimension == "sku":
            rows = self._by_sku(metric, window)
        else:
            raise ToolError(
                f"this run has one facility, one shift, and no zone slices, so slicing by "
                f"{dimension!r} gives one row. Leave dimensions empty for that value, or "
                f"slice by station, hour, or sku where the metric declares it"
            )
        return {"rows": rows, "rows_scanned": scanned}

    def _by_station(
        self, metric: str, window: tuple[int, int], station: str | None
    ) -> list[dict[str, Any]]:
        """One row per station the metric has a value for inside the window."""
        if station is not None:
            raise ToolError(
                f"the selection slices by station and also filters to {station}. Drop the "
                f"filter to compare stations, or drop the dimension for {station} alone"
            )
        return self._rows(
            (name, lambda name=name: self._scalar(metric, window, name))
            for name in sorted(self._run.run.traces)
        )

    def _by_hour(
        self, metric: str, window: tuple[int, int], station: str | None
    ) -> list[dict[str, Any]]:
        """One row per whole hour of the shift inside the window, named hour-1 on."""
        hour = 3600 * self._run.run.tick_hz
        start, end = window
        if start % hour or end % hour:
            raise ToolError(
                f"slicing by hour needs a window on hour boundaries, and [{start}, {end}) "
                f"is not. Hour h of the shift is ticks [(h-1)*{hour}, h*{hour})"
            )
        return self._rows(
            (
                f"hour-{h + 1}",
                lambda h=h: self._scalar(metric, (h * hour, (h + 1) * hour), station),
            )
            for h in range(start // hour, end // hour)
        )

    def _by_sku(self, metric: str, window: tuple[int, int]) -> list[dict[str, Any]]:
        """One row per SKU with a pallet put away inside the window."""
        if metric != "twin.flow.flow_time_seconds":
            raise ToolError(f"this run slices only the flow time by sku, not {metric}")
        flows = _flow_times_by_sku(self._run, *window)
        if not flows:
            raise ToolError("no pallet was put away inside the window, so no flow time exists")
        return [
            {"members": [sku], "value": _decimal(sum(times) / len(times))}
            for sku, times in sorted(flows.items())
        ]

    def _rows(self, members: Any) -> list[dict[str, Any]]:
        """A row for each member the metric measures. A member it refuses is
        left out, and a slice with no member left is the refusal itself."""
        rows: list[dict[str, Any]] = []
        refusal: ToolError | None = None
        for name, read in members:
            try:
                rows.append({"members": [name], "value": _decimal(read())})
            except ToolError as error:
                refusal = error
        if not rows:
            raise refusal or ToolError("the slice holds no member inside the window")
        return rows

    def _scalar(self, metric: str, window: tuple[int, int], station: str | None) -> float | int:
        """The metric's one value over `window`, for `station` when one is named."""
        recorded = self._run
        m = recorded.metrics(window)
        value: float | int | None
        if metric in ("twin.throughput.units_per_hour", "twin.throughput.units_put_away"):
            if station is not None and station != recorded.downstream:
                raise ToolError(
                    f"{metric} counts units put away, which happens at {recorded.downstream}. "
                    f"{station} puts nothing away"
                )
            if metric == "twin.throughput.units_per_hour":
                value = m.throughput_per_hour
            else:
                value = m.throughput_units
        elif metric == "twin.flow.flow_time_seconds":
            value = m.flow_time_s.mean
            if value is None:
                raise ToolError("no pallet was put away inside the window, so no flow time exists")
        elif metric == "twin.flow.work_in_process":
            value = m.wip_time_weighted_mean
        elif metric == "twin.station.processing_time_seconds":
            name = _need_station(metric, station)
            value = m.station_cycle_time_s[name].processing_time_s.mean
            if value is None:
                raise ToolError(f"{name} completed no pallet inside the window")
        elif metric == "twin.station.utilization":
            value = m.utilization[_need_station(metric, station)]
        elif metric == "twin.station.oee":
            name = _need_station(metric, station)
            if name not in m.oee:
                raise ToolUnanswerable(_note_for(m, name, "OEE"))
            value = m.oee[name].oee
        elif metric == "twin.flow.takt_seconds":
            if m.takt_s is None:
                raise ToolUnanswerable(_note_for(m, "takt", "takt"))
            value = m.takt_s
        elif metric == "twin.staging.max_pallets":
            if window != (0, recorded.run.end_tick):
                raise ToolError(
                    f"the run records the staging high-water mark over the whole run only, "
                    f"window [0, {recorded.run.end_tick})"
                )
            value = recorded.run.max_staged_pallets
        else:
            raise ToolUnanswerable(
                f"this run does not produce {metric}, which the registry declares"
            )
        return value


def _station_filter(selection: MetricSelection, recorded: RecordedRun) -> str | None:
    station: str | None = None
    for item in selection.filters:
        if item.dimension != "station":
            raise ToolError(
                f"this run has one facility, one shift, and no zone slices, so a filter on "
                f"{item.dimension!r} selects nothing. Remove that filter and send the rest "
                f"of the call unchanged. Only a per-station metric takes a station filter"
            )
        if item.op != "eq" or not isinstance(item.value, str):
            raise ToolError('a station is selected with op "eq" and one station id')
        if item.value not in recorded.run.traces:
            raise ToolError(
                f"no station {item.value!r} in this run; the stations are "
                f"{sorted(recorded.run.traces)}"
            )
        station = item.value
    return station


def _need_station(metric: str, station: str | None) -> str:
    if station is None:
        raise ToolError(
            f'{metric} is per station; add the filter {{"dimension": "station", "op": "eq", '
            f'"value": "<station id>"}}'
        )
    return station


def _note_for(m: WindowMetrics, needle: str, what: str) -> str:
    for note in m.notes:
        if needle in note and (what != "OEE" or "OEE" in note):
            return f"the run does not compute this {what}: {note}"
    return f"the run does not compute this {what}"


def _decimal(value: float | int) -> Decimal:
    if isinstance(value, int):
        return Decimal(value)
    if not math.isfinite(value):
        raise ToolError(f"the twin produced {value}, which is not a reading")
    return Decimal(repr(value))


# --------------------------------------------------------------------------
# get_findings and explain_finding
# --------------------------------------------------------------------------


class RunFindings:
    """`FindingsSource` over the run's tape, by the recorded-run findings pipeline.

    The standards are the lognormal service times the line declares, which is
    what `scripts/demo/serve_dashboard.py` charts the recorded shift against.
    """

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded
        standards: dict[str, CycleTimeStandard] = {}
        for station in (recorded.line.receiving, recorded.line.putaway):
            service = station.service_time
            if service.family != "lognormal" or service.shape is None:
                raise ValueError(f"{station.station_id} is not lognormal, so no chart fits it")
            standards[station.station_id] = CycleTimeStandard(service.scale_s, service.shape)
        self._all = cycle_time_findings(
            recorded.run.events,
            standards,
            run_id=recorded.run.run_id,
            tick_hz=recorded.run.tick_hz,
        )

    def findings(self, window: TimeWindow | None) -> list[Finding]:
        if window is None:
            return list(self._all)
        hz = self._run.run.tick_hz
        start, end = window.start_sim_ticks, window.end_sim_ticks
        return [
            f
            for f in self._all
            if f.detected_sim_time is not None and start <= round(f.detected_sim_time * hz) < end
        ]


# --------------------------------------------------------------------------
# get_bottleneck
# --------------------------------------------------------------------------


class RunBottleneck:
    """`BottleneckSource` over the run's station states, by the twin's detectors.

    Every score and every leader is the twin's `BottleneckReport` for the
    window, handed over as it stands. The twin breaks a tie by station id, and
    so does the tool that orders the rows.
    """

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded

    def bottleneck(self, window: TimeWindow) -> BottleneckReading:
        report = self._run.metrics(self._run.inside(window)).bottleneck
        return BottleneckReading.from_rankings(
            active_period=[(resource[1], score) for resource, score in report.by_active_period],
            blocking_starving=[
                (resource[1], score) for resource, score in report.by_blocking_starving
            ],
            utilization=[(resource[1], score) for resource, score in report.by_utilization],
            bottleneck=report.headline_resource[1],
            rationale=report.headline_rationale,
        )


# --------------------------------------------------------------------------
# get_work_in_process
# --------------------------------------------------------------------------


class RunWorkInProcess:
    """`WorkInProcessSource` over the run's tape, by the twin's `units_in_system`."""

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded

    def units_in_system(self, at_sim_ticks: int) -> list[str]:
        last = self._run.run.end_tick
        if at_sim_ticks > last:
            raise ToolError(
                f"the run ends at tick {last} ({last // self._run.run.tick_hz} s), so no "
                f"unit is in the system at tick {at_sim_ticks}"
            )
        held = units_in_system(self._run.run, downstream=self._run.downstream, at_tick=at_sim_ticks)
        return [unit.unit_id for unit in held]


# --------------------------------------------------------------------------
# run_capability_report
# --------------------------------------------------------------------------

#: The metric a capability study can read one value per unit for.
CAPABILITY_METRIC = "twin.flow.flow_time_seconds"


class RunCapability:
    """`CapabilityEngine` over the flow time of each pallet put away in a window."""

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded

    def capability(
        self, metric: str, window: TimeWindow, spec_limits: SpecLimitsOverride | None
    ) -> object:
        if metric != CAPABILITY_METRIC:
            raise ToolError(
                f"a capability study needs one value per unit, and this run records that for "
                f"{CAPABILITY_METRIC} only"
            )
        if spec_limits is None:
            raise ToolError(
                f"no spec limits are configured for {metric} in "
                f"{self._run.profile.path}; pass spec_limits with lsl, usl, or both"
            )
        start, end = self._run.inside(window)
        sample = _flow_times(self._run, start, end)
        if len(sample) < 2:
            raise ToolError(
                f"{len(sample)} pallet(s) were put away inside the window, too few to study"
            )
        try:
            return capability(
                sample,
                SpecLimits(
                    metric=metric,
                    lsl=spec_limits.lsl,
                    usl=spec_limits.usl,
                    target=spec_limits.target,
                    unit="s",
                ),
            )
        except LssError as error:
            raise ToolError(f"the capability engine refused: {error}") from None


def _flow_times(recorded: RecordedRun, start: int, end: int) -> list[float]:
    """Seconds from creation to putaway for each pallet put away in [start, end)."""
    return [t for times in _flow_times_by_sku(recorded, start, end).values() for t in times]


def _flow_times_by_sku(recorded: RecordedRun, start: int, end: int) -> dict[str, list[float]]:
    """`_flow_times`, kept apart by the SKU each pallet was created with."""
    hz = recorded.run.tick_hz
    born: dict[str, int] = {}
    sku_of: dict[str, str] = {}
    flows: dict[str, list[float]] = {}
    for event in recorded.run.events:
        at = int(event.twinflowsimts)
        pallet = event.subject or ""
        if event.type == CREATED:
            born[pallet] = at
            sku_of[pallet] = str(event.data["sku_id"])
        elif (
            event.type == COMPLETED
            and event.data["station_id"] == recorded.downstream
            and start <= at < end
            and pallet in born
        ):
            flows.setdefault(sku_of[pallet], []).append((at - born[pallet]) / hz)
    return flows


# --------------------------------------------------------------------------
# run_whatif
# --------------------------------------------------------------------------


class TwinWhatIf:
    """`WhatIfRunner` that reruns the line with a patched facility profile.

    The patch applies to a copy of the profile document the run was built
    from. Replication r of both arms runs at the request's seed with
    replication index r, so the baseline's replication 0 is the recorded run
    itself and each pair shares its random streams. The draw count of every
    stream in both arms goes to the LSS engine as the crn_integrity record, and
    the engine decides from it whether the pairing held.
    """

    def __init__(self, recorded: RecordedRun) -> None:
        self._run = recorded

    def run(self, request: WhatIfRequest) -> dict[str, Any]:
        baseline, variant, crn = self.arms(request, self.variant_line(request))
        levels = _levels(baseline, variant)
        if baseline == variant:
            return _unchanged_payload(request, levels)
        try:
            result = compare(variant, baseline, crn_integrity=crn)
        except (LssError, ValueError, ArithmeticError) as error:
            raise ToolError(f"the hypothesis engine refused: {error}") from None
        return _whatif_payload(request, result, levels)

    def arms(
        self, request: WhatIfRequest, variant_line: StationLineSpec
    ) -> tuple[list[float], list[float], dict[str, tuple[int, int]]]:
        """Throughput per replication in each arm, and the crn_integrity record."""
        recorded = self._run
        baseline: list[float] = []
        variant: list[float] = []
        crn: dict[str, tuple[int, int]] = {}
        for r in range(request.replications):
            a = run_station_line(
                recorded.line, seed=request.seed, replication_index=r, horizon_ticks=request.horizon
            )
            b = run_station_line(
                variant_line, seed=request.seed, replication_index=r, horizon_ticks=request.horizon
            )
            baseline.append(self._throughput(a))
            variant.append(self._throughput(b))
            draws_a, draws_b = _draws(recorded, a), _draws(recorded, b)
            for stream in sorted(draws_a):
                crn[f"{stream}[r{r}]"] = (draws_a[stream], draws_b[stream])
        return baseline, variant, crn

    def variant_line(self, request: WhatIfRequest) -> StationLineSpec:
        """The line the patched profile builds, refused when the patch is no change."""
        recorded = self._run
        patched = _patched(recorded.document, [op.as_rfc6902() for op in request.config_change])
        if patched.get("run") != recorded.document.get("run"):
            raise ToolError(
                "the what-if holds the run block (clock rate, horizon, seed) fixed; patch "
                "station capacities instead"
            )
        line = _line_from(recorded, patched)
        if line == recorded.line:
            raise ToolError(
                "the patch changes nothing the station line model reads. It reads "
                "/layout/stations/<index>/capacity"
            )
        return line

    def _throughput(self, run: StationRun) -> float:
        return window_metrics(
            run, upstream=self._run.upstream, downstream=self._run.downstream
        ).throughput_per_hour


def _line_from(recorded: RecordedRun, document: dict[str, Any]) -> StationLineSpec:
    try:
        stations = {s["id"]: s for s in document["layout"]["stations"]}
        if set(stations) != set(recorded.profile.stations):
            raise ToolError(
                f"the patch changes the station set to {sorted(stations)}; the line model "
                f"has {sorted(recorded.profile.stations)}"
            )
        for station in stations.values():
            capacity = station.get("capacity")
            if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
                raise ToolError(
                    f"station {station['id']} capacity {capacity!r} is not a whole number of "
                    f"servers of at least 1"
                )
        profile = _Profile(
            path=recorded.profile.path,
            tick_hz=recorded.profile.tick_hz,
            horizon_s=recorded.profile.horizon_s,
            stations=stations,
        )
        return line_for(recorded.spec, profile, recorded.variant)
    except (KeyError, TypeError, ValidationError) as error:
        raise ToolError(f"the patched profile does not build a line: {error}") from None


def _draws(recorded: RecordedRun, run: StationRun) -> dict[str, int]:
    """Draws per random stream, read off the tape.

    The line draws one service time per started activity, at the moment it
    starts (`_service_ticks` in twinflow.twin.station), so the count of
    `activity_started` events per station is the stream's draw count.
    """
    streams = {
        recorded.upstream: RECEIVING_STREAM,
        recorded.downstream: SERVICE_STREAM.format(station_id=recorded.downstream),
    }
    counts = dict.fromkeys(sorted(streams.values()), 0)
    for event in run.events:
        if event.type == STARTED:
            counts[streams[event.data["station_id"]]] += 1
    return counts


def _levels(baseline: list[float], variant: list[float]) -> dict[str, Decimal]:
    """Throughput in each arm: the mean over the replications, and replication
    0, which is the run at the request's seed."""
    return {
        "baseline_mean": _decimal(sum(baseline) / len(baseline)),
        "variant_mean": _decimal(sum(variant) / len(variant)),
        "baseline_at_seed": _decimal(baseline[0]),
        "variant_at_seed": _decimal(variant[0]),
    }


def _surrogate(request: WhatIfRequest) -> dict[str, Any]:
    if request.use_surrogate:
        return {"surrogate_status": "unavailable", "surrogate_required_by": "E28"}
    return {"surrogate_status": "not_requested"}


def _unchanged_payload(request: WhatIfRequest, levels: dict[str, Decimal]) -> dict[str, Any]:
    """The result of a change that moved nothing: a measured zero and no test.

    Every replication gave the same throughput in both arms, so the engine has
    no variance to test. That is an answer, and refusing it would leave "what
    would the throughput be" unanswerable exactly when the answer is "the same".
    """
    return {
        "kpi_deltas": [
            {
                "metric": WHATIF_THROUGHPUT,
                "status": "measured",
                "value": Decimal(0),
                "interval": None,
                "required_by": None,
                **levels,
            }
        ],
        "test": None,
        "test_note": (
            f"throughput was the same in both arms of all {request.replications} "
            f"replications, so there is no variance to test. The change moved nothing over "
            f"this horizon"
        ),
        "replications": request.replications,
        "seed": request.seed,
        **_surrogate(request),
    }


def _whatif_payload(
    request: WhatIfRequest, result: TestResult, levels: dict[str, Decimal]
) -> dict[str, Any]:
    """The result of a change the engine tested.

    A rank test reports no interval on the estimate, and some report no
    estimate or no effect size. The levels in each arm are measured whatever
    test the engine selects, so the result still carries them, and the verdict
    names each part the test left out. With no estimate from the engine, the
    change is the variant's mean level less the baseline's, which are both in
    the result.
    """
    verdict = verdict_payload(result)
    change = (
        levels["variant_mean"] - levels["baseline_mean"]
        if result.estimate is None
        else _decimal(result.estimate)
    )
    return {
        "kpi_deltas": [
            {
                "metric": WHATIF_THROUGHPUT,
                "status": "measured",
                "value": change,
                "interval": verdict["estimate_ci"],
                "required_by": None,
                **levels,
            }
        ],
        "test": verdict,
        "replications": request.replications,
        "seed": request.seed,
        **_surrogate(request),
    }


def verdict_payload(result: TestResult) -> dict[str, Any]:
    """The hypothesis engine's verdict, as the payload of a `WhatIfTest`.

    Every figure is the engine's own. A part the selected test does not report
    is None and is named in `not_reported`. A verdict that holds a figure that
    is not finite is refused, since no answer can state it.
    """
    ci, effect = result.estimate_ci, result.effect_size
    numbers = [result.statistic, result.p_value]
    numbers.extend(n for n in (result.estimate,) if n is not None)
    numbers.extend([] if ci is None else [ci.lower, ci.upper])
    numbers.extend([] if effect is None else [effect.value])
    if not all(math.isfinite(n) for n in numbers):
        raise ToolError(f"the engine returned a non-finite figure in {tuple(numbers)}")
    interval = None
    if ci is not None:
        interval = {
            "lower": _decimal(ci.lower),
            "upper": _decimal(ci.upper),
            "level": _decimal(ci.level),
        }
    not_reported = [
        part for part, value in (("effect_size", effect), ("estimate_ci", ci)) if value is None
    ]
    report = result.why_selected
    trace = "; ".join(report.decision_trace) if report is not None else "no assumption report"
    return {
        "test": result.test,
        "paired": bool(report is not None and report.paired),
        "test_choice_reason": f"{result.selection_rule}: {trace}",
        "statistic": result.statistic,
        "p_value": result.p_value,
        "alpha": result.alpha,
        "effect_size_name": None if effect is None else effect.name,
        "effect_size": None if effect is None else effect.value,
        "estimate_ci": interval,
        "not_reported": not_reported,
        "decision": result.decision,
        "verdict_sentence": result.verdict_sentence,
    }


def _pointer(path: str) -> list[str]:
    if path == "":
        return []
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _parent(document: Any, parts: list[str]) -> tuple[Any, str]:
    if not parts:
        raise ToolError("a patch cannot replace the whole profile")
    node = document
    for part in parts[:-1]:
        node = _child(node, part)
    return node, parts[-1]


def _child(node: Any, part: str) -> Any:
    if isinstance(node, dict):
        if part not in node:
            raise ToolError(f"the profile has no member {part!r} on that path")
        return node[part]
    if isinstance(node, list):
        index = _index(node, part, allow_end=False)
        return node[index]
    raise ToolError(f"the path walks into {type(node).__name__}, which has no members")


def _index(node: list[Any], part: str, *, allow_end: bool) -> int:
    if part == "-" and allow_end:
        return len(node)
    if not part.isdigit() or (part != "0" and part.startswith("0")):
        raise ToolError(f"{part!r} is not an array index")
    index = int(part)
    if index > len(node) or (index == len(node) and not allow_end):
        raise ToolError(f"index {index} is past the end of an array of {len(node)}")
    return index


def _get(document: Any, path: str) -> Any:
    node = document
    for part in _pointer(path):
        node = _child(node, part)
    return node


def _remove(document: Any, path: str) -> Any:
    parent, key = _parent(document, _pointer(path))
    if isinstance(parent, dict):
        if key not in parent:
            raise ToolError(f"remove: the profile has no {path!r}")
        return parent.pop(key)
    if isinstance(parent, list):
        return parent.pop(_index(parent, key, allow_end=False))
    raise ToolError(f"remove: {path!r} is not inside an object or an array")


def _add(document: Any, path: str, value: Any) -> None:
    parent, key = _parent(document, _pointer(path))
    if isinstance(parent, dict):
        parent[key] = value
    elif isinstance(parent, list):
        parent.insert(_index(parent, key, allow_end=True), value)
    else:
        raise ToolError(f"add: {path!r} is not inside an object or an array")


def _patched(document: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    """RFC 6902 applied to a deep copy; the recorded document is never touched."""
    out = copy.deepcopy(document)
    for op in ops:
        kind, path = op["op"], op["path"]
        if kind == "add":
            _add(out, path, copy.deepcopy(op["value"]))
        elif kind == "remove":
            _remove(out, path)
        elif kind == "replace":
            _get(out, path)
            _remove(out, path)
            _add(out, path, copy.deepcopy(op["value"]))
        elif kind == "move":
            _add(out, path, _remove(out, op["from"]))
        elif kind == "copy":
            _add(out, path, copy.deepcopy(_get(out, op["from"])))
        elif kind == "test":
            held = json.dumps(_get(out, path), sort_keys=True)
            if held != json.dumps(op["value"], sort_keys=True):
                raise ToolError(f"test failed at {path!r}: the profile holds another value")
        else:
            raise ToolError(f"{kind!r} is not an RFC 6902 operation")
    return out


# --------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------


def recorded_registry(recorded: RecordedRun, *, artifacts: ArtifactSink) -> ToolRegistry:
    """Every tool whose producer exists for this run, over the run's metric registry."""
    return build_default_registry(
        metrics_path=recorded.root / RUN_METRICS_REGISTRY,
        findings=RunFindings(recorded),
        capability=RunCapability(recorded),
        artifacts=artifacts,
        whatif=TwinWhatIf(recorded),
        metric_values=RunMetrics(recorded),
        bottleneck=RunBottleneck(recorded),
        work_in_process=RunWorkInProcess(recorded),
    )
