"""The load harness of requirement A4.

`ScalingReport` holds one curve, a sample per device count, and reads its
knees. `compare_to_baseline` holds a measured knee to a committed baseline inside a
measured band. `Harness` drives the curve through a `LoadDriver`.

The one driver here is a model, used to test the harness. No curve of a real
system has been recorded.
"""

from __future__ import annotations

from twinflow.loadtest.gate import (
    Baseline,
    BaselineEntry,
    KneeSpread,
    RegressionResult,
    Repeatability,
    RepeatabilityEntry,
    compare_to_baseline,
    measure_spread,
    read_baseline,
    read_repeatability,
)
from twinflow.loadtest.harness import (
    Harness,
    LoadDriver,
    LoadProfile,
    Measurement,
    SimulatedDriver,
)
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
    "measure_spread",
    "percentile",
    "read_baseline",
    "read_repeatability",
]
