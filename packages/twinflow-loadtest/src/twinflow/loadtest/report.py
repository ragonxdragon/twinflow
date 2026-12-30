"""A scaling curve: one sample per device count, and the knee read off it.

docs/design/repo-craft.md 2.4, 3.10 and 5.13. Nothing here opens a connection
or reads a clock. A curve recorded by any harness can be written as this
record and read by it.

Three invariants are checked when a sample is built, so a curve that breaks
one cannot be stored. A sample does not achieve more than it was offered. Its
percentiles do not cross. And a sample that shed a message names the stage
that shed it, because a loss with no recorded backpressure is a fault of the
instrument and not a result.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The stages a message passes, from the device to the store. Pressure at one
#: stage backs up into the stages before it.
STAGES = ("device_buffer", "inflight_window", "broker_queue", "ingest_queue", "batch_writer")

Stage = Literal["device_buffer", "inflight_window", "broker_queue", "ingest_queue", "batch_writer"]

#: `measured` came through a broker on real hardware. `simulated` came from a
#: model, and is evidence about this package and about no system.
Source = Literal["measured", "simulated"]

#: The two ends of a curve that section 5.13 reports.
P99_LIMIT_MS = 1000.0
TRACKING_RATIO = 0.95

Criterion = Literal["p99_latency_ms>1000", "achieved_eps<0.95*offered_eps"]
CRITERIA: tuple[Criterion, ...] = ("p99_latency_ms>1000", "achieved_eps<0.95*offered_eps")

_Count = Annotated[int, Field(ge=0)]
_Rate = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class LoadTestError(ValueError):
    """A curve, a baseline, or a setting the load harness cannot use."""


def percentile(values: NDArray[np.float64], quantile: float) -> float:
    """The nearest-rank percentile: the smallest value with `quantile` of the values at or below.

    It is always one of the values. An interpolated percentile of a latency is
    a latency no message had.
    """
    if values.size == 0:
        raise LoadTestError("a percentile of no values")
    if not 0.0 < quantile <= 1.0:
        raise LoadTestError(f"the quantile {quantile} is outside (0, 1]")
    rank = math.ceil(quantile * values.size) - 1
    return float(np.partition(values, rank)[rank])


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class HardwareProfile(_Frozen):
    """The machine a curve belongs to. A curve with no machine is not evidence."""

    id: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    cpu_class: str = Field(min_length=1)
    physical_cores: int = Field(ge=1)
    logical_cores: int = Field(ge=1)
    ram_gb: int = Field(ge=1)
    storage_class: str = Field(min_length=1)
    os: str = Field(min_length=1)
    kernel: str | None = None
    container_runtime: str | None = None
    notes: str = ""


class LoadSample(_Frozen):
    """One device count, held for `duration_s`. A figure nobody measured is None."""

    device_count: int = Field(ge=1)
    offered_eps: _Rate
    achieved_eps: _Rate
    e2e_latency_ms_p50: _Rate
    e2e_latency_ms_p95: _Rate
    e2e_latency_ms_p99: _Rate
    e2e_latency_ms_p999: _Rate
    broker_cpu_pct: _Rate | None = None
    broker_rss_mb: _Rate | None = None
    ingest_queue_depth_max: _Count | None = None
    shed_total: _Count
    buffer_bytes_max: _Count | None = None
    backpressure: dict[Stage, _Count] = Field(default_factory=dict)
    duration_s: float = Field(gt=0, allow_inf_nan=False)
    seed: _Count

    @model_validator(mode="after")
    def _holds_together(self) -> LoadSample:
        if self.achieved_eps > self.offered_eps:
            raise ValueError(
                f"INV-LT-01: achieved {self.achieved_eps} events/s of {self.offered_eps} "
                f"offered, so something is counted twice"
            )
        ladder = (
            self.e2e_latency_ms_p50,
            self.e2e_latency_ms_p95,
            self.e2e_latency_ms_p99,
            self.e2e_latency_ms_p999,
        )
        if list(ladder) != sorted(ladder):
            raise ValueError(f"INV-LT-02: the latency percentiles {ladder} cross")
        if self.shed_total and not any(self.backpressure.values()):
            raise ValueError(
                f"INV-LT-03: {self.shed_total} messages shed and no stage recorded backpressure"
            )
        return self


class Knee(_Frozen):
    """The smallest device count at which a curve breaks one criterion."""

    criterion: Criterion
    device_count: int
    achieved_eps: float
    #: The stage that saturated, or None when no stage recorded backpressure.
    binding_resource: Stage | None
    evidence: str


def breaks(sample: LoadSample, criterion: Criterion) -> bool:
    """Whether one sample is past the limit `criterion` names."""
    if criterion == "p99_latency_ms>1000":
        return sample.e2e_latency_ms_p99 > P99_LIMIT_MS
    return sample.achieved_eps < TRACKING_RATIO * sample.offered_eps


class ScalingReport(_Frozen):
    """One curve: a machine, a topology, and samples in order of device count."""

    #: In format 1 the ingest queue depth and the device buffer are 0 when nobody
    #: looked. In format 2 they are None, as every other unmeasured figure is.
    format: Literal[1, 2] = 2
    source: Source
    hardware: HardwareProfile
    topology: str = Field(min_length=1)
    #: What ran: package versions and container digests, by name.
    manifest: dict[str, str] = Field(default_factory=dict)
    samples: tuple[LoadSample, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _ascending(self) -> ScalingReport:
        counts = [sample.device_count for sample in self.samples]
        if counts != sorted(set(counts)):
            raise ValueError(f"the device counts {counts} do not rise from sample to sample")
        return self

    def knee(self, criterion: Criterion = "p99_latency_ms>1000") -> Knee | None:
        """The first sample that breaks `criterion`, or None when no sample does.

        None says the curve was not driven far enough, and not that the system
        has no knee.
        """
        for index, sample in enumerate(self.samples):
            if not breaks(sample, criterion):
                continue
            return Knee(
                criterion=criterion,
                device_count=sample.device_count,
                achieved_eps=sample.achieved_eps,
                binding_resource=_binding(self.samples[: index + 1]),
                evidence=(
                    f"at {sample.device_count} devices p99 is {sample.e2e_latency_ms_p99:.1f} ms "
                    f"and {sample.achieved_eps:.1f} of {sample.offered_eps:.1f} events/s arrive"
                ),
            )
        return None

    def to_json(self, path: Path) -> None:
        """Write the curve, one key per line, so a diff shows what moved."""
        path.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")

    @classmethod
    def from_json(cls, path: Path) -> ScalingReport:
        """Read a curve back, with every invariant checked again."""
        return cls.model_validate_json(path.read_bytes())

    def to_csv(self, path: Path) -> None:
        """Write one row per sample. A figure nobody measured is an empty cell."""
        names = [name for name in LoadSample.model_fields if name != "backpressure"]
        rows = [",".join([*names, *STAGES])]
        for sample in self.samples:
            cells = [getattr(sample, name) for name in names]
            cells += [sample.backpressure.get(stage, 0) for stage in STAGES]
            rows.append(",".join("" if cell is None else str(cell) for cell in cells))
        path.write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")


def _binding(samples: Sequence[LoadSample]) -> Stage | None:
    """The stage that saturated first.

    The first sample with any backpressure decides. When several stages show it
    in that sample, the one nearest the store is the cause: it backed up into
    the others.
    """
    for sample in samples:
        for stage in reversed(STAGES):
            if sample.backpressure.get(stage, 0):
                return stage
    return None


__all__ = [
    "CRITERIA",
    "STAGES",
    "Criterion",
    "HardwareProfile",
    "Knee",
    "LoadSample",
    "LoadTestError",
    "ScalingReport",
    "Source",
    "Stage",
    "breaks",
    "percentile",
]
