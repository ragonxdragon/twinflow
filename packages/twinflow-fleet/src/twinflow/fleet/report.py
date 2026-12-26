"""The fleet's health over a window, as one report (docs/design/ai-layer.md 5.2).

The registry holds the state of each device and the health scorer's events hold
each score. A question about a window needs both as they stood at its end, and
the time the detectors took to find the faults the window injected.
`FleetHealthHistory` holds the events of one run and answers for any window of
it.

The report is the payload `get_fleet_health` of twinflow-agent reads. Import
rule A1.2 keeps this package from importing that one, so the report's field
names are the contract between them, and tests/test_fleet_health_tool.py holds
the two sides together.

Determinism. Nothing here reads a clock or draws a random number. The events
are applied in the registry's total order and the devices are listed by id.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Protocol, Self

from pydantic import BaseModel, ConfigDict

from twinflow.fleet.health import (
    DetectedFault,
    HealthConfig,
    HealthError,
    HealthScore,
    InjectedFault,
    Mttd,
    MttdAccountant,
    RatedMode,
)
from twinflow.fleet.registry import (
    DeviceRegistry,
    DeviceSpec,
    HealthScored,
    LifecycleState,
    RegistryEvent,
)

#: Where the area sits in a UNS path of the form
#: `enterprise/site/area/line/equipment`, counted from zero.
_AREA_SEGMENT = 2


class TickWindow(Protocol):
    """A half-open window in sim ticks, as the agent's tools spell one."""

    @property
    def start_sim_ticks(self) -> int: ...

    @property
    def end_sim_ticks(self) -> int: ...


class ModeRating(BaseModel):
    """One active failure mode in a report, with its three ratings by name."""

    model_config = ConfigDict(frozen=True)

    mode_id: str
    detector_id: str
    severity: int
    occurrence: int
    detection: int
    rpn: int
    confidence: float

    @classmethod
    def of(cls, mode: RatedMode) -> Self:
        return cls(
            mode_id=mode.mode_id,
            detector_id=mode.detector_id,
            severity=mode.s,
            occurrence=mode.o,
            detection=mode.d,
            rpn=mode.rpn,
            confidence=mode.confidence,
        )


class DeviceHealthReport(BaseModel):
    """One device in a report.

    `health_score` and `active_modes` come from the last score inside the
    window. A device the window never scored has no score and lists no mode.
    `lifecycle_state` is the registry's state for the device at the end of the
    window, which every earlier event had a part in.
    """

    model_config = ConfigDict(frozen=True)

    device_id: str
    device_type: str
    area: str
    lifecycle_state: LifecycleState
    health_score: float | None = None
    active_modes: tuple[ModeRating, ...] = ()


class FaultClassDetection(BaseModel):
    """The time to detect one fault class in a report: `Mttd` without its subject."""

    model_config = ConfigDict(frozen=True)

    fault_class: str
    n_injected: int
    n_detected: int
    detection_rate: float
    censored_n: int
    mttd_from_onset_mean_s: float | None = None
    mttd_mean_s: float | None = None
    p50_s: float | None = None
    p90_s: float | None = None
    max_s: float | None = None

    @classmethod
    def of(cls, mttd: Mttd) -> Self:
        return cls(**mttd.model_dump(exclude={"subject"}))


class FleetHealthReport(BaseModel):
    """Every device of the fleet over one window, and the time to detect by fault class."""

    model_config = ConfigDict(frozen=True)

    #: Sorted by device id.
    devices: tuple[DeviceHealthReport, ...]
    #: Sorted by fault class. Empty when the window injected no fault.
    detection: tuple[FaultClassDetection, ...] = ()


class FleetHealthHistory:
    """The device events and the fault events of one run, read back a window at a time.

    `events` are the registry's events and `injected` and `detections` are the
    two sides the accountant pairs. `tick_hz` is the number of sim ticks in one
    second, which is what turns a window in ticks into the seconds every event
    is stamped in.

    A window is half-open. An event at its end is outside it.
    """

    def __init__(
        self,
        specs: Sequence[DeviceSpec],
        events: Iterable[RegistryEvent],
        *,
        tick_hz: int,
        config: HealthConfig | None = None,
        injected: Sequence[InjectedFault] = (),
        detections: Sequence[DetectedFault] = (),
        accountant: MttdAccountant | None = None,
    ) -> None:
        if tick_hz <= 0:
            raise HealthError(f"tick_hz is the ticks in one second, and {tick_hz} is not positive")
        if not specs:
            raise HealthError("a fleet with no device has no health to report")
        self._tick_hz = tick_hz
        self._config = config
        self._specs = tuple(sorted(specs, key=lambda spec: spec.device_id))
        self._areas = {spec.device_id: _area(spec) for spec in self._specs}
        self._events = tuple(sorted(events, key=lambda event: event.order))
        self._injected = tuple(injected)
        self._detections = tuple(detections)
        self._accountant = accountant or MttdAccountant()
        # Every event is applied once here, so an event for a device the fleet
        # does not hold, or two events at one place in the order, fails when
        # the history is built and not at the first question that reaches it.
        DeviceRegistry(self._specs, config=config).replay(self._events)

    def report(self, start_s: float, end_s: float) -> FleetHealthReport:
        """The fleet over `[start_s, end_s)` in sim seconds."""
        if not start_s < end_s:
            raise HealthError(f"the window starts at {start_s} s and ends at {end_s} s")
        registry = DeviceRegistry(self._specs, config=self._config)
        scores: dict[str, HealthScore] = {}
        for event in self._events:
            if event.sim_ts >= end_s:
                break
            registry.apply(event)
            if isinstance(event, HealthScored) and event.sim_ts >= start_s:
                scores[event.device_id] = event.score
        devices = []
        for record in registry.records():
            score = scores.get(record.device_id)
            devices.append(
                DeviceHealthReport(
                    device_id=record.device_id,
                    device_type=record.type_id,
                    area=self._areas[record.device_id],
                    lifecycle_state=record.lifecycle_state,
                    health_score=None if score is None else score.health_score,
                    active_modes=()
                    if score is None
                    else tuple(ModeRating.of(mode) for mode in score.active_modes),
                )
            )
        faults = [fault for fault in self._injected if start_s <= fault.inject_sim_ts < end_s]
        found = [hit for hit in self._detections if start_s <= hit.detect_sim_ts < end_s]
        return FleetHealthReport(
            devices=tuple(devices),
            detection=tuple(
                FaultClassDetection.of(mttd) for mttd in self._accountant.summarize(faults, found)
            ),
        )

    def fleet_health(self, window: TickWindow) -> FleetHealthReport:
        """The fleet over a window in sim ticks: the port `get_fleet_health` reads."""
        return self.report(
            window.start_sim_ticks / self._tick_hz, window.end_sim_ticks / self._tick_hz
        )


def _area(spec: DeviceSpec) -> str:
    segments = spec.uns_path.split("/")
    if len(segments) <= _AREA_SEGMENT or not segments[_AREA_SEGMENT]:
        raise HealthError(
            f"device {spec.device_id!r} has the UNS path {spec.uns_path!r}, which names no "
            f"area. A path reads enterprise/site/area/line/equipment"
        )
    return segments[_AREA_SEGMENT]
