"""The discrete-event process twin of receiving and putaway.

Phase 1 lands the station model that requirement 1 asks for, which is the
smallest thing that can carry a value stream: pallets arrive, are unloaded,
wait in a bounded buffer, and are put away, and every state change of every
pallet and every resource reaches the tape. The metric engine, the bottleneck
detector, and the value-stream summary read that tape and arrive with their own
work packages, because a metric with no run to measure is a formula nobody has
checked.
"""

from __future__ import annotations

from twinflow.twin.flow_metrics import (
    BottleneckReport,
    Distribution,
    LittleLaw,
    MetricError,
    OeeBreakdown,
    StationCycleTime,
    UnitInSystem,
    WindowMetrics,
    bottleneck_report,
    oee_breakdown,
    units_in_system,
    window_metrics,
)
from twinflow.twin.reconcile import (
    DivergenceFinding,
    DivergenceMonitor,
    DivergenceSignal,
    ParameterEstimate,
    ReconcileError,
    SyncPolicy,
    calibrate,
)
from twinflow.twin.station import (
    PALLET_TRANSITIONS,
    RECEIVING_STREAM,
    SERVICE_STREAM,
    DistributionSpec,
    IllegalTransitionError,
    MaterialLedger,
    PalletArrival,
    PalletState,
    SimulationClock,
    StateSpell,
    StationLineSpec,
    StationOutage,
    StationRun,
    StationSpec,
    StationState,
    check_transition,
    run_station_line,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "BottleneckReport",
    "Distribution",
    "DistributionSpec",
    "DivergenceFinding",
    "DivergenceMonitor",
    "DivergenceSignal",
    "IllegalTransitionError",
    "LittleLaw",
    "MaterialLedger",
    "MetricError",
    "OeeBreakdown",
    "PALLET_TRANSITIONS",
    "PalletArrival",
    "PalletState",
    "ParameterEstimate",
    "RECEIVING_STREAM",
    "ReconcileError",
    "SERVICE_STREAM",
    "SimulationClock",
    "StateSpell",
    "StationCycleTime",
    "StationLineSpec",
    "StationOutage",
    "StationRun",
    "StationSpec",
    "StationState",
    "SyncPolicy",
    "UnitInSystem",
    "WindowMetrics",
    "__version__",
    "bottleneck_report",
    "calibrate",
    "check_transition",
    "oee_breakdown",
    "run_station_line",
    "units_in_system",
    "window_metrics",
]
