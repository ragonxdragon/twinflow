"""Cycle times off a recorded run, judged against the times the model declares.

A service time is lognormal, so its logarithm is normal with mean ``ln(median)``
and the declared shape as its standard deviation. Charting the logarithm against
those two numbers is the "standard given" case of design section 5.3: nothing is
fitted, so a run too short for a phase I baseline can still be judged, and the
long right tail of a healthy process is not read as a fault.

Events are read by attribute through a protocol. This package depends on no
twinflow schema, and an event log from another system fits if it has these three
fields.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from twinflow.lss.errors import LssError
from twinflow.lss.findings import Finding, SubjectRef, sort_findings, violation_findings
from twinflow.lss.spc import RULE_SETS, ChartSpec, ControlChart, Stream

__all__ = ["CycleTimeStandard", "LoggedEvent", "cycle_time_findings"]

COMPLETED = "twinflow.twin.activity_completed"
METRIC = "station.cycle_time.ln_s"

_STATEMENTS = {rule.rule_id: rule.statement for rule in RULE_SETS["western_electric"].rules}


class LoggedEvent(Protocol):
    """The part of an event this module reads."""

    @property
    def type(self) -> str: ...

    @property
    def twinflowsimts(self) -> int | str: ...

    @property
    def data(self) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class CycleTimeStandard:
    """What one station's cycle time is declared to be."""

    median_s: float
    log_sigma: float

    def __post_init__(self) -> None:
        if not (self.median_s > 0 and self.log_sigma > 0):
            raise LssError(f"a cycle time standard needs two positive numbers, got {self}")


def cycle_time_findings(
    events: Iterable[LoggedEvent],
    standards: Mapping[str, CycleTimeStandard],
    *,
    run_id: str,
    tick_hz: int,
    stream: Stream = "predicted",
) -> list[Finding]:
    """The Western Electric violations of each station's cycle time, as findings.

    ``events`` are read in the order given, which is the order the points are
    plotted in. One rule set rather than both, because Nelson's tests 1, 5, and 6
    restate the first three Western Electric rules and would raise each signal
    twice. ``stream`` is ``predicted`` for a simulated run, per design section 5.2.
    """
    series: dict[str, list[tuple[float, float, str]]] = {station: [] for station in standards}
    for event in events:
        if event.type != COMPLETED or event.data["station_id"] not in series:
            continue
        duration = float(event.data["duration_s"])
        if duration <= 0:
            raise LssError(f"{event.data['case_id']} completed in {duration} s; no log exists")
        series[event.data["station_id"]].append(
            (int(event.twinflowsimts) / tick_hz, duration, event.data["case_id"])
        )

    raised: list[Finding] = []
    for station, points in sorted(series.items()):
        if not points:
            continue
        standard = standards[station]
        chart = ControlChart(
            ChartSpec(
                chart_id=f"{station}.cycle_time",
                chart_type="i_mr",
                data_type="continuous",
                subgroup_size=1,
                stream=stream,
                rule_sets=("western_electric",),
                rationale="one pallet at a time, on the log scale the model declares",
            )
        )
        violations = chart.evaluate(
            [math.log(duration) for _, duration, _ in points],
            chart.from_standard(math.log(standard.median_s), standard.log_sigma),
            sim_times=[at for at, _, _ in points],
        )
        for finding in violation_findings(
            violations,
            run_id=run_id,
            subject=SubjectRef(type="station_id", value=station),
            metric=METRIC,
            stream=stream,
        ):
            window = finding.evidence_window
            covered = points[window.start_index : window.end_index + 1]
            evidence = {
                **finding.evidence,
                "rule_statement": _STATEMENTS[finding.evidence["rule_id"]],
                "case_ids": [case for _, _, case in covered],
                "durations_s": [duration for _, duration, _ in covered],
                "standard": {"median_s": standard.median_s, "log_sigma": standard.log_sigma},
            }
            raised.append(finding.model_copy(update={"evidence": evidence}))
    return sort_findings(raised)
