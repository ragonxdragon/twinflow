"""The load harness of requirement A4.

`ScalingReport` holds one curve, a sample per device count, and reads its
knees. `compare_to_baseline` holds a measured knee to a committed baseline inside a
measured band. `Harness` drives the curve through a `LoadDriver`.

The driver here is a model, used to test the harness. The one that goes through
a broker is `twinflow.loadtest.broker`, behind the `broker` extra.
"""

from __future__ import annotations

from twinflow.loadtest.chart import scaling_chart
from twinflow.loadtest.gate import (
    Baseline,
    BaselineEntry,
    KneeSpread,
    RegressionResult,
    Repeatability,
    RepeatabilityEntry,
    compare_to_baseline,
    measure_spread,
    middle_baseline,
    read_baseline,
    read_repeatability,
    write_benchmarks,
)
from twinflow.loadtest.harness import (
    Harness,
    LoadDriver,
    LoadProfile,
    Measurement,
    SimulatedDriver,
)
from twinflow.loadtest.machine import hardware_from, this_machine
from twinflow.loadtest.process import ProcessProbe, ProcessReading
from twinflow.loadtest.records import sample_records, summary_records, write_records
from twinflow.loadtest.report import (
    CRITERIA,
    STAGES,
    Criterion,
    HardwareProfile,
    Knee,
    LoadSample,
    LoadTestError,
    ScalingReport,
    Source,
    Stage,
    percentile,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "Baseline",
    "BaselineEntry",
    "CRITERIA",
    "Criterion",
    "HardwareProfile",
    "Harness",
    "Knee",
    "KneeSpread",
    "LoadDriver",
    "LoadProfile",
    "LoadSample",
    "LoadTestError",
    "Measurement",
    "ProcessProbe",
    "ProcessReading",
    "RegressionResult",
    "Repeatability",
    "RepeatabilityEntry",
    "STAGES",
    "ScalingReport",
    "SimulatedDriver",
    "Source",
    "Stage",
    "__version__",
    "compare_to_baseline",
    "hardware_from",
    "measure_spread",
    "middle_baseline",
    "percentile",
    "read_baseline",
    "read_repeatability",
    "sample_records",
    "scaling_chart",
    "summary_records",
    "this_machine",
    "write_benchmarks",
    "write_records",
]
