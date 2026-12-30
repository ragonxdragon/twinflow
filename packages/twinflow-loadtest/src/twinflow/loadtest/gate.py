"""A4-GATE-01: the knee of a curve against a committed baseline.

The band is three standard deviations of the knee over repeated runs on the
same hardware and topology. It is measured and never chosen, so there is no
tolerance to pass. With no measured band, or no baseline, the gate reports
and does not fail.

A knee outside the band fails in both directions. One that moved up is good
news, and it also means the committed baseline no longer describes the system.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.loadtest.report import CRITERIA, Criterion, Knee, LoadTestError, ScalingReport

#: Half the width of the band, in standard deviations, and the fewest runs one
#: is measured over.
BAND_SD = 3.0
MIN_REPEATS = 10


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class KneeSpread(_Frozen):
    """The knee of repeated runs: the mean and the run-to-run standard deviation."""

    runs: int = Field(ge=MIN_REPEATS)
    device_count_mean: float
    device_count_sd: float = Field(ge=0)
    achieved_eps_mean: float
    achieved_eps_sd: float = Field(ge=0)


class BaselineEntry(_Frozen):
    """The committed knees of one hardware profile and topology."""

    hardware_id: str
    topology: str
    manifest: dict[str, str]
    knees: dict[Criterion, Knee]


class RepeatabilityEntry(_Frozen):
    """The spread of the knees of one hardware profile and topology."""

    hardware_id: str
    topology: str
    spreads: dict[Criterion, KneeSpread]


class Baseline(_Frozen):
    """`benchmarks/baseline.json`."""

    format: Literal[1] = 1
    entries: tuple[BaselineEntry, ...]


class Repeatability(_Frozen):
    """`benchmarks/repeatability.json`."""

    format: Literal[1] = 1
    entries: tuple[RepeatabilityEntry, ...]


class RegressionResult(_Frozen):
    """What the gate says about one criterion."""

    criterion: Criterion
    status: Literal["pass", "fail", "report"]
    detail: str


def entry_for[E: (BaselineEntry, RepeatabilityEntry)](
    entries: Sequence[E], report: ScalingReport
) -> E | None:
    """The entry of the hardware and the topology of `report`, or None."""
    for entry in entries:
        if (entry.hardware_id, entry.topology) == (report.hardware.id, report.topology):
            return entry
    return None


def _outside(name: str, value: float, committed: float, sd: float) -> str | None:
    moved = value - committed
    if abs(moved) <= BAND_SD * sd:
        return None
    way = "up" if moved > 0 else "down"
    return f"{name} moved {way} from {committed:g} to {value:g}, and the band is {BAND_SD * sd:g}"


def compare_to_baseline(
    report: ScalingReport, baseline: Baseline | None, repeatability: Repeatability | None
) -> tuple[RegressionResult, ...]:
    """Hold each knee of a measured curve to the committed one."""
    if report.source != "measured":
        raise LoadTestError("a simulated curve is no evidence about a system, so no gate reads it")
    committed = None if baseline is None else entry_for(baseline.entries, report)
    spread = None if repeatability is None else entry_for(repeatability.entries, report)
    where = f"{report.hardware.id} on {report.topology}"
    results = []
    for criterion in CRITERIA:
        found = report.knee(criterion)
        before = None if committed is None else committed.knees.get(criterion)
        band = None if spread is None else spread.spreads.get(criterion)
        seen = "no knee" if found is None else found.evidence
        status: Literal["pass", "fail", "report"]
        if before is None:
            status, detail = "report", f"{where} has no committed knee; this curve: {seen}"
        elif found is None:
            status, detail = "fail", f"the committed knee is at {before.device_count}, now {seen}"
        elif band is None:
            status = "report"
            detail = f"{where} has no measured band; committed {before.device_count}, now {seen}"
        else:
            moved = [
                each
                for each in (
                    _outside(
                        "device_count",
                        found.device_count,
                        before.device_count,
                        band.device_count_sd,
                    ),
                    _outside(
                        "achieved_eps",
                        found.achieved_eps,
                        before.achieved_eps,
                        band.achieved_eps_sd,
                    ),
                )
                if each
            ]
            status, detail = ("fail", "; ".join(moved)) if moved else ("pass", seen)
        results.append(RegressionResult(criterion=criterion, status=status, detail=detail))
    return tuple(results)


def measure_spread(reports: Sequence[ScalingReport]) -> RepeatabilityEntry:
    """The spread of repeated measured curves, for `benchmarks/repeatability.json`.

    A criterion that some run never broke has no spread, and is left out.
    """
    if len(reports) < MIN_REPEATS:
        raise LoadTestError(f"{len(reports)} runs, and a band is measured over {MIN_REPEATS}")
    first = reports[0]
    for report in reports:
        if report.source != "measured":
            raise LoadTestError("a simulated curve has no run-to-run spread of a system")
        if (report.hardware, report.topology, report.manifest) != (
            first.hardware,
            first.topology,
            first.manifest,
        ):
            raise LoadTestError("the runs differ in hardware, topology, or manifest")
    spreads: dict[Criterion, KneeSpread] = {}
    for criterion in CRITERIA:
        knees = [knee for report in reports if (knee := report.knee(criterion)) is not None]
        if len(knees) < len(reports):
            continue
        counts = [float(knee.device_count) for knee in knees]
        rates = [knee.achieved_eps for knee in knees]
        spreads[criterion] = KneeSpread(
            runs=len(knees),
            device_count_mean=statistics.fmean(counts),
            device_count_sd=statistics.stdev(counts),
            achieved_eps_mean=statistics.fmean(rates),
            achieved_eps_sd=statistics.stdev(rates),
        )
    return RepeatabilityEntry(
        hardware_id=first.hardware.id, topology=first.topology, spreads=spreads
    )


def middle_baseline(reports: Sequence[ScalingReport]) -> BaselineEntry:
    """The middle knee of repeated measured curves, for `benchmarks/baseline.json`.

    The runs are ordered by device count and then by rate, and the lower of the
    two middle ones is taken from an even number, so the knee is one that a run
    had. A criterion that some run never broke is left out, as its spread is.
    """
    spread = measure_spread(reports)
    knees: dict[Criterion, Knee] = {}
    for criterion in spread.spreads:
        found = [knee for report in reports if (knee := report.knee(criterion)) is not None]
        found.sort(key=lambda knee: (knee.device_count, knee.achieved_eps))
        knees[criterion] = found[(len(found) - 1) // 2]
    first = reports[0]
    return BaselineEntry(
        hardware_id=first.hardware.id,
        topology=first.topology,
        manifest=first.manifest,
        knees=knees,
    )


def write_benchmarks(reports: Sequence[ScalingReport], directory: Path) -> None:
    """Write both files. An entry for other hardware or another topology stays."""
    entry, spread = middle_baseline(reports), measure_spread(reports)
    key = (entry.hardware_id, entry.topology)
    baseline = read_baseline(directory / "baseline.json")
    repeats = read_repeatability(directory / "repeatability.json")
    entries = [
        each
        for each in (baseline.entries if baseline else ())
        if (each.hardware_id, each.topology) != key
    ]
    spreads = [
        each
        for each in (repeats.entries if repeats else ())
        if (each.hardware_id, each.topology) != key
    ]
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in (
        ("baseline.json", Baseline(entries=(*entries, entry))),
        ("repeatability.json", Repeatability(entries=(*spreads, spread))),
    ):
        text = document.model_dump_json(indent=2) + "\n"
        (directory / name).write_text(text, encoding="utf-8", newline="\n")


def read_baseline(path: Path) -> Baseline | None:
    """The committed baseline, or None when the file is not there."""
    return Baseline.model_validate_json(path.read_bytes()) if path.exists() else None


def read_repeatability(path: Path) -> Repeatability | None:
    """The committed spreads, or None when the file is not there."""
    return Repeatability.model_validate_json(path.read_bytes()) if path.exists() else None


__all__ = [
    "Baseline",
    "BaselineEntry",
    "KneeSpread",
    "RegressionResult",
    "Repeatability",
    "RepeatabilityEntry",
    "compare_to_baseline",
    "entry_for",
    "measure_spread",
    "middle_baseline",
    "read_baseline",
    "read_repeatability",
    "write_benchmarks",
]
