"""The fault schedule of a fleet's sensors, fixed before the clock starts.

WP-P3-04, docs/design/variability-and-faults.md C.2, and
docs/design/iot-fleet.md 5.12. A schedule is every fault instance of a run:
which device, which failure mode of its catalog entry, when the effect starts,
when it ends, and with what parameters. Nothing samples a fault arrival while
the run is under way. An injector reads the instances of its device from the
schedule, `SensorFaultSchedule.for_device`.

C.2 gives a schedule two sources, and both end in the same artifact:

    explicit    `load_fault_schedule` reads a YAML file that lists the
                instances. A labeled scenario uses it, so its labels do not
                move.
    stochastic  `materialize_fault_schedule` samples the instances from the
                `hazard` each failure mode declares, with the generator of
                the one stream `schedule.faults` (A.2), before the clock
                advances.

The artifact is `SensorFaultSchedule.to_json`: one line of JSON with sorted
keys, in the shape of the explicit file. `digest` is the SHA-256 of those
bytes, the value a run manifest records. `load_fault_schedule` reads the
artifact back to an equal schedule, which is how a replay carries a schedule
forward unchanged.

The explicit load has two stages, as the catalog load has:

    shape   the file against its published schema,
            `config/sensor_fault_schedule`. An unknown key is an error.
    rules   what the schema cannot say. These carry the codes TF-C520 to
            TF-C531.

The rules:

    TF-C520  an `instance_id` is unique in the schedule
    TF-C521  `type_id` is an entry of the sensor catalog
    TF-C522  `mode_id` is a failure mode the entry declares
    TF-C523  an `instance_id` is the `catalog_id` of its mode, a dot, and a serial
    TF-C524  `clear_s` is after `onset_s`
    TF-C525  the kind of the mode has a transform, and it reads every parameter
    TF-C526  an onset inside the baseline window needs `faults_in_baseline: true`
    TF-C527  a device is one the caller names, and is of the `type_id` stated

TF-C523 is what keeps the stream of an instance the one A.2 writes,
`fault.<fault_id>.<serial>.<quantity>`: `twinflow.sensors.fault_stream` drops
the class id an instance id starts with.

A schedule also holds the faults that act on an edge node as a whole: on
its uplink, its connection, or its clock. A file lists them under
`node_faults`, each with the edge node it acts on and one of the modes of
`twinflow.sensors.node_faults`. TF-C520, TF-C523, TF-C524, and TF-C526 hold
for them as well, and four more rules are theirs:

    TF-C528  `mode_id` is a node fault mode that is built
    TF-C529  the module of the mode takes the instance and its parameters
    TF-C530  an edge node is one the caller names
    TF-C531  two instances that act on one part of one edge node are not
             active at one instant

`SensorFaultSchedule.for_node` returns the instances of one edge node, and
of one fault class when the caller names it, which is how a path, a clock,
or a connection driver takes its own. A node fault is never sampled: no
catalog entry declares a hazard for one. The artifact carries `node_faults`
when the schedule holds one and not otherwise, so the artifact of a
schedule of sensor faults alone has no such key.

Sampling takes one draw per device and mode that declares a hazard, whether
or not the instance falls inside the horizon. Devices are walked in order of
id and modes in the order the entry declares them. A longer horizon keeps
every instance of a shorter one, with the same id. The stream is one stream
(A.2), so adding a device moves the draws of the devices after it.

A hazard is the distribution of the time from `start_s` to the onset:

    exponential  {mtbf_hours}           mean `mtbf_hours`
    weibull      {shape, scale_hours}   `scale_hours` times a standard Weibull

A sampled instance does not clear, and carries no parameters of its own, so
the transform reads the ones the mode declares. A mode with no hazard is
never sampled.

C.2 keeps faults out of the baseline window of a control chart unless the
scenario opts in. The explicit load takes the end of the window as
`baseline_until_s` and refuses an earlier onset unless the file says
`faults_in_baseline: true`. Sampling starts its hazard clock at `start_s`,
which the caller sets to the end of the window.

`SensorFaultSchedule.ground_truth` is the answer key of the sensor faults of
a schedule. `node_ground_truth` is the answer key of its node faults. The
instant a node fault is detectable from depends on the messages of the run,
so the call takes it for each instance, after the run, and a fleet built by
`twinflow.sensors.scheduled_fleet` keeps it as it runs. The key is one
`FaultGroundTruth` for each fault, carrying the fields docs/design/iot-fleet.md
4.6 gives `iot.fault.injected.v1`, the end of the fault, and where the
instance came from. Its `detectable_from_sim_ts` is the instant
`twinflow.sensors.detectable_instant` computes, the `detectable_from` of C.3.
The record is ground truth (R7): it belongs beside a run and never in a
reading, a topic, or a table a detector reads. Nothing here writes it
anywhere. `FaultGroundTruth.injected_record` is the nine key fields alone,
the payload `schemas/iot/fault_injected/v1.json` publishes.

Nothing here is a set (D-03). A schedule holds its faults in order of onset,
then of instance id, and its node faults in the same order.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from twinflow.config import ConfigError, Diagnostic, nearest
from twinflow.sensors.catalog import (
    CatalogFailureMode,
    SensorCatalog,
    _finding,
    _mark,
    _mark_item,
    _pairs,
    _read,
    _schemas_root,
)
from twinflow.sensors.faults import (
    FAULT_TRANSFORMS,
    FaultContext,
    FaultInstance,
    FaultTransformError,
    FaultTransformRegistry,
    detectable_instant,
)
from twinflow.sensors.node_faults import NODE_FAULT_MODES, node_fault_mode
from twinflow.sensors.signal_models import SampleContext

__all__ = [
    "FAULT_SCHEDULE_FORMAT",
    "FAULT_SCHEDULE_SCHEMA",
    "FAULT_SCHEDULE_STREAM",
    "FaultGroundTruth",
    "ScheduledFault",
    "ScheduledNodeFault",
    "SensorFaultSchedule",
    "load_fault_schedule",
    "materialize_fault_schedule",
]

#: The published schema of the explicit file and of the artifact, as a path
#: below the schemas root.
FAULT_SCHEDULE_SCHEMA = "config/sensor_fault_schedule/v1.json"
#: The `format` an explicit file and an artifact carry.
FAULT_SCHEDULE_FORMAT = 1
#: The one stream that samples a schedule (variability-and-faults.md A.2).
FAULT_SCHEDULE_STREAM = "schedule.faults"

_HOUR_S = 3600.0
_SERIAL = re.compile(r"^[0-9]{4,}$")
_SOURCES = ("explicit", "stochastic")


@dataclass(frozen=True, slots=True)
class ScheduledFault:
    """One fault instance of a run, with the device and the channel it acts on."""

    #: The `catalog_id` of the mode, a dot, and a serial: `F-DEV-DRIFT.0003`.
    instance_id: str
    device_id: str
    #: The `type_id` of the device's catalog entry.
    type_id: str
    #: A `failure_modes[].mode_id` of that entry.
    mode_id: str
    #: The id of the fault class in the fault catalog, read from the mode.
    catalog_id: str
    #: The channel the mode targets, read from the mode.
    channel_id: str
    #: Sim time the effect starts, seconds.
    onset_s: float
    #: Sim time the effect ends, seconds. None for a fault that does not clear.
    clear_s: float | None = None
    #: Parameters of this instance, laid over the ones the mode declares.
    params: tuple[tuple[str, Any], ...] = ()
    #: `explicit` for an instance a file listed, `stochastic` for a sampled one.
    source: str = "explicit"

    def instance(self) -> FaultInstance:
        """The instance as a `FaultInjector` takes it."""
        return FaultInstance(
            self.instance_id, self.mode_id, self.onset_s, self.clear_s, self.params
        )


@dataclass(frozen=True, slots=True)
class ScheduledNodeFault:
    """One fault instance of a run that acts on an edge node as a whole."""

    #: The fault class of the mode, a dot, and a serial: `F-NET-LATENCY.0001`.
    instance_id: str
    edge_node_id: str
    #: A mode of `twinflow.sensors.node_faults.NODE_FAULT_MODES`.
    mode_id: str
    #: The id of the fault class in the fault catalog, read from the mode.
    catalog_id: str
    #: Sim time the effect starts, seconds.
    onset_s: float
    #: Sim time the effect ends, seconds. None for a fault that does not clear.
    clear_s: float | None = None
    #: The parameters of this instance. The module of the mode reads them.
    params: tuple[tuple[str, Any], ...] = ()
    #: `explicit` for an instance a file listed.
    source: str = "explicit"

    def instance(self) -> FaultInstance:
        """The instance as the module of its mode takes it."""
        return FaultInstance(
            self.instance_id, self.mode_id, self.onset_s, self.clear_s, self.params
        )


@dataclass(frozen=True, slots=True)
class FaultGroundTruth:
    """The answer key of one scheduled fault. A detector never reads one."""

    #: The fault class, such as F-DEV-DRIFT.
    fault_id: str
    instance_id: str
    #: The device of a sensor fault, and the edge node of a node fault.
    device_id: str
    #: The channel of a sensor fault. None for a node fault, which acts on
    #: no one channel.
    channel_id: str | None
    mode_id: str
    #: The `catalog_id` of the mode. It is the fault class again.
    catalog_id: str
    #: The parameters the transform reads: the mode's with the instance's
    #: laid over them, sorted by name.
    params: tuple[tuple[str, Any], ...]
    #: Sim time the effect starts, seconds.
    inject_sim_ts: float
    #: The earliest instant the effect stands clear of the noise. None for a
    #: fault whose effect never does, or not before it clears.
    detectable_from_sim_ts: float | None
    #: Sim time the effect ends. None for a fault that does not clear.
    clear_sim_ts: float | None
    #: `explicit` or `stochastic`.
    schedule_source: str

    def as_record(self) -> dict[str, Any]:
        """The fields by name, with `params` a mapping, ready to be written as JSON."""
        return {
            "fault_id": self.fault_id,
            "instance_id": self.instance_id,
            "device_id": self.device_id,
            "channel_id": self.channel_id,
            "mode_id": self.mode_id,
            "catalog_id": self.catalog_id,
            "params": dict(self.params),
            "inject_sim_ts": self.inject_sim_ts,
            "detectable_from_sim_ts": self.detectable_from_sim_ts,
            "clear_sim_ts": self.clear_sim_ts,
            "schedule_source": self.schedule_source,
        }

    def injected_record(self) -> dict[str, Any]:
        """The key fields docs/design/iot-fleet.md 4.6 lists for `iot.fault.injected.v1`."""
        return {
            "fault_id": self.fault_id,
            "instance_id": self.instance_id,
            "device_id": self.device_id,
            "channel_id": self.channel_id,
            "mode_id": self.mode_id,
            "catalog_id": self.catalog_id,
            "params": dict(self.params),
            "inject_sim_ts": self.inject_sim_ts,
            "detectable_from_sim_ts": self.detectable_from_sim_ts,
        }


@dataclass(frozen=True, slots=True)
class SensorFaultSchedule:
    """Every fault instance of a run, in order of onset and then of instance id."""

    faults: tuple[ScheduledFault, ...] = ()
    #: Whether the scenario allows an onset inside the baseline window.
    faults_in_baseline: bool = False
    #: The faults that act on an edge node as a whole, in the same order.
    node_faults: tuple[ScheduledNodeFault, ...] = ()

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.faults, key=lambda fault: (fault.onset_s, fault.instance_id)))
        object.__setattr__(self, "faults", ordered)
        on_nodes = tuple(
            sorted(self.node_faults, key=lambda fault: (fault.onset_s, fault.instance_id))
        )
        object.__setattr__(self, "node_faults", on_nodes)

    def for_device(self, device_id: str) -> tuple[FaultInstance, ...]:
        """The instances of one device, as a `FaultInjector` of any of its channels takes them."""
        return tuple(fault.instance() for fault in self.faults if fault.device_id == device_id)

    def for_node(self, edge_node_id: str, fault_id: str | None = None) -> tuple[FaultInstance, ...]:
        """The node faults of one edge node, and of one fault class when `fault_id` names it.

        A `ReorderPath` takes the F-NET-REORDER instances of its node, a
        `LatencyPath` the F-NET-LATENCY ones, `clock_trajectory` the
        F-DEV-CLOCKDRIFT ones, and `down_windows` each F-DEV-DROP and
        F-DEV-CRASHLOOP one.
        """
        return tuple(
            fault.instance()
            for fault in self.node_faults
            if fault.edge_node_id == edge_node_id
            and (fault_id is None or fault.catalog_id == fault_id)
        )

    def ground_truth(
        self,
        catalog: SensorCatalog,
        *,
        levels: Mapping[tuple[str, str], float] | None = None,
        k: float = 3.0,
        registry: FaultTransformRegistry = FAULT_TRANSFORMS,
        contexts: Mapping[tuple[str, str], Sequence[SampleContext]] | None = None,
    ) -> tuple[FaultGroundTruth, ...]:
        """The answer key of every fault, in the order of the schedule.

        `levels` maps `(device_id, channel_id)` to the fault-free level of
        that channel. A held value and a calibration loss are measured
        against it, and a schedule that holds one needs the level of its
        channel. `k` is the number of noise standard deviations an effect
        has to pass to be detectable. `contexts` maps the same pair to the
        context of each sample of the channel, in time order. A schedule
        that holds a register at its last count needs those of its channel.
        """
        levels = levels or {}
        contexts = contexts or {}
        truth = []
        for fault in self.faults:
            entry = catalog.entry(fault.type_id)
            mode = _mode(entry.failure_modes, fault.mode_id)
            if mode is None:
                raise FaultTransformError(
                    f"{fault.instance_id} is of mode {fault.mode_id!r}, which "
                    f"{fault.type_id} does not declare"
                )
            detectable = detectable_instant(
                entry,
                fault.instance(),
                level=levels.get((fault.device_id, mode.target_channel)),
                k=k,
                registry=registry,
                contexts=contexts.get((fault.device_id, mode.target_channel)),
            )
            params = {**dict(mode.params), **dict(fault.params)}
            truth.append(
                FaultGroundTruth(
                    fault_id=mode.catalog_id,
                    instance_id=fault.instance_id,
                    device_id=fault.device_id,
                    channel_id=mode.target_channel,
                    mode_id=mode.mode_id,
                    catalog_id=mode.catalog_id,
                    params=tuple(sorted(params.items())),
                    inject_sim_ts=fault.onset_s,
                    detectable_from_sim_ts=detectable,
                    clear_sim_ts=fault.clear_s,
                    schedule_source=fault.source,
                )
            )
        return tuple(truth)

    def node_ground_truth(
        self, detectable_from: Mapping[str, float | None]
    ) -> tuple[FaultGroundTruth, ...]:
        """The answer key of every node fault, in the order of the schedule.

        `detectable_from` maps the instance id of each node fault to the
        first instant the run shows the fault at, or to None for a fault
        the run does not show. The module of each fault class says what
        that instant is: the arrival of the first message a path acted on,
        the first loss of a connection, the arrival of the first message a
        clock stamped differently. A record carries the edge node as its
        `device_id` and no `channel_id`.

        Raises `ValueError` when a node fault has no entry, when an entry
        names no node fault of the schedule, and when an instant is not
        finite or is before the onset of its fault.
        """
        known = {fault.instance_id for fault in self.node_faults}
        missing = sorted(known - set(detectable_from))
        if missing:
            raise ValueError(
                "the answer key of a node fault needs the instant the run shows it at, and "
                f"none was given for {', '.join(missing)}; give None for a fault the run "
                "does not show"
            )
        unknown = sorted(set(detectable_from) - known)
        if unknown:
            raise ValueError(
                f"an instant was given for {', '.join(unknown)}, which is not a node fault "
                f"of the schedule; its node faults are {', '.join(sorted(known)) or 'none'}"
            )
        truth = []
        for fault in self.node_faults:
            shown_s = detectable_from[fault.instance_id]
            if shown_s is not None:
                if isinstance(shown_s, bool) or not math.isfinite(shown_s):
                    raise ValueError(
                        f"{fault.instance_id} is said to show at {shown_s!r}, which is not a "
                        "finite number of seconds"
                    )
                if shown_s < fault.onset_s:
                    raise ValueError(
                        f"{fault.instance_id} is said to show at {shown_s:g} s, before its "
                        f"onset at {fault.onset_s:g} s"
                    )
            truth.append(
                FaultGroundTruth(
                    fault_id=fault.catalog_id,
                    instance_id=fault.instance_id,
                    device_id=fault.edge_node_id,
                    channel_id=None,
                    mode_id=fault.mode_id,
                    catalog_id=fault.catalog_id,
                    params=tuple(sorted(fault.params)),
                    inject_sim_ts=fault.onset_s,
                    detectable_from_sim_ts=None if shown_s is None else float(shown_s),
                    clear_sim_ts=fault.clear_s,
                    schedule_source=fault.source,
                )
            )
        return tuple(truth)

    def to_json(self) -> str:
        """The schedule as the artifact: one line of JSON with sorted keys."""
        document: dict[str, Any] = {
            "format": FAULT_SCHEDULE_FORMAT,
            "faults_in_baseline": self.faults_in_baseline,
            "faults": [_record(fault) for fault in self.faults],
        }
        if self.node_faults:
            document["node_faults"] = [_node_record(fault) for fault in self.node_faults]
        return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"

    def digest(self) -> str:
        """The SHA-256 of the artifact, in hexadecimal."""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()


def load_fault_schedule(
    path: str | Path,
    catalog: SensorCatalog,
    *,
    devices: Mapping[str, str] | None = None,
    edge_nodes: Collection[str] | None = None,
    baseline_until_s: float | None = None,
    schemas_root: Path | None = None,
    registry: FaultTransformRegistry = FAULT_TRANSFORMS,
) -> SensorFaultSchedule:
    """Read an explicit schedule, or an artifact, and hold it against the catalog.

    `devices` maps a device id to the `type_id` of its entry. When given, an
    instance on a device it does not hold is refused. `edge_nodes` holds the
    edge node ids of the fleet. When given, a node fault on another is
    refused. `baseline_until_s` is the end of the baseline window. When
    given, an earlier onset is refused unless the file opts in.

    Raises `twinflow.config.ConfigError` with every finding when the file
    fails its schema or a rule.
    """
    path = Path(path)
    display = path.as_posix()
    sources: dict[str, list[str]] = {}
    diagnostics: list[Diagnostic] = []
    document = _read(
        path, _schemas_root(schemas_root) / FAULT_SCHEDULE_SCHEMA, sources, diagnostics
    )
    faults: list[ScheduledFault] = []
    node_faults: list[ScheduledNodeFault] = []
    opted_in = False
    if document is not None:
        opted_in = bool(document.get("faults_in_baseline", False))
        window_end_s = None if opted_in else baseline_until_s
        seen: dict[str, int] = {}

        def twice(node: Any, at: tuple[int, int]) -> list[Diagnostic]:
            """TF-C520 for one listed instance, of either list."""
            instance_id = str(node["instance_id"])
            if instance_id not in seen:
                seen[instance_id] = at[0]
                return []
            return [
                _finding(
                    "TF-C520",
                    f"two faults are named {instance_id}",
                    display,
                    _mark(node, "instance_id"),
                    "give each instance its own serial",
                    f"the first is on line {seen[instance_id]}",
                )
            ]

        nodes = document["faults"]
        for index, node in enumerate(nodes):
            found = _check_fault(
                node,
                display,
                catalog=catalog,
                devices=devices,
                baseline_until_s=window_end_s,
                registry=registry,
            )
            found += twice(node, _mark_item(nodes, index))
            diagnostics += found
            if not found:
                faults.append(_scheduled(node, catalog))

        nodes = document.get("node_faults", [])
        listed: list[tuple[ScheduledNodeFault, Any]] = []
        for index, node in enumerate(nodes):
            found = _check_node_fault(
                node, display, edge_nodes=edge_nodes, baseline_until_s=window_end_s
            )
            found += twice(node, _mark_item(nodes, index))
            diagnostics += found
            if not found:
                listed.append((_scheduled_node(node), node))
        diagnostics += _check_one_at_a_time(listed, display)
        node_faults = [fault for fault, _ in listed]
    if diagnostics:
        rendered = "\n\n".join(d.render(sources.get(d.path)) for d in diagnostics)
        raise ConfigError(diagnostics, rendered)
    return SensorFaultSchedule(tuple(faults), opted_in, tuple(node_faults))


def materialize_fault_schedule(
    catalog: SensorCatalog,
    devices: Mapping[str, str],
    rng: Any,
    *,
    horizon_s: float,
    start_s: float = 0.0,
) -> SensorFaultSchedule:
    """Sample the fault instances of a run from the hazards the catalog declares.

    `devices` maps a device id to the `type_id` of its entry. `rng` is the
    generator of `FAULT_SCHEDULE_STREAM`. A sampled onset is in
    `[start_s, horizon_s)`.
    """
    if not (math.isfinite(start_s) and math.isfinite(horizon_s) and horizon_s > start_s):
        raise FaultTransformError(
            f"a schedule is sampled over a horizon after its start, and was given "
            f"start_s={start_s:g} and horizon_s={horizon_s:g}"
        )
    arrivals: list[tuple[float, str, int, str, CatalogFailureMode]] = []
    for device_id in sorted(devices):
        entry = catalog.entry(devices[device_id])
        for order, mode in enumerate(entry.failure_modes):
            if mode.hazard is None:
                continue
            onset_s = start_s + _time_to_onset_h(mode, entry.type_id, rng) * _HOUR_S
            if onset_s < horizon_s:
                arrivals.append((onset_s, device_id, order, entry.type_id, mode))
    arrivals.sort(key=lambda arrival: arrival[:3])
    serials: dict[str, int] = {}
    faults = []
    for onset_s, device_id, _, type_id, mode in arrivals:
        serials[mode.catalog_id] = serials.get(mode.catalog_id, 0) + 1
        faults.append(
            ScheduledFault(
                instance_id=f"{mode.catalog_id}.{serials[mode.catalog_id]:04d}",
                device_id=device_id,
                type_id=type_id,
                mode_id=mode.mode_id,
                catalog_id=mode.catalog_id,
                channel_id=mode.target_channel,
                onset_s=onset_s,
                source="stochastic",
            )
        )
    return SensorFaultSchedule(tuple(faults))


def _time_to_onset_h(mode: CatalogFailureMode, type_id: str, rng: Any) -> float:
    """One draw of the hours from the start to the onset, from the hazard of a mode."""
    hazard = mode.hazard
    assert hazard is not None
    owner = f"the hazard of {type_id} {mode.mode_id}"

    def positive(name: str) -> float:
        value = hazard.get(name)
        if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
            raise FaultTransformError(f"{owner} needs a {name} above zero, and has {value!r}")
        if not math.isfinite(value):
            raise FaultTransformError(f"{owner} needs a finite {name}, and has {value!r}")
        return float(value)

    def only(*names: str) -> None:
        unread = [key for key, _ in hazard.params if key not in names]
        if unread:
            raise FaultTransformError(
                f"{owner} is of kind {hazard.kind!r}, which reads {', '.join(names)} "
                f"and not {', '.join(unread)}"
            )

    if hazard.kind == "exponential":
        only("mtbf_hours")
        return float(rng.exponential(positive("mtbf_hours")))
    if hazard.kind == "weibull":
        only("shape", "scale_hours")
        shape, scale_hours = positive("shape"), positive("scale_hours")
        return scale_hours * float(rng.weibull(shape))
    raise FaultTransformError(
        f"{owner} is of kind {hazard.kind!r}; the kinds a schedule samples are "
        "exponential and weibull"
    )


def _record(fault: ScheduledFault) -> dict[str, Any]:
    record: dict[str, Any] = {
        "instance_id": fault.instance_id,
        "device_id": fault.device_id,
        "type_id": fault.type_id,
        "mode_id": fault.mode_id,
        "onset_s": fault.onset_s,
        "schedule_source": fault.source,
    }
    if fault.clear_s is not None:
        record["clear_s"] = fault.clear_s
    if fault.params:
        record["params"] = dict(fault.params)
    return record


def _node_record(fault: ScheduledNodeFault) -> dict[str, Any]:
    record: dict[str, Any] = {
        "instance_id": fault.instance_id,
        "edge_node_id": fault.edge_node_id,
        "mode_id": fault.mode_id,
        "onset_s": fault.onset_s,
        "schedule_source": fault.source,
    }
    if fault.clear_s is not None:
        record["clear_s"] = fault.clear_s
    if fault.params:
        record["params"] = dict(fault.params)
    return record


def _scheduled_node(node: Any) -> ScheduledNodeFault:
    mode = node_fault_mode(str(node["mode_id"]))
    assert mode is not None
    return ScheduledNodeFault(
        instance_id=str(node["instance_id"]),
        edge_node_id=str(node["edge_node_id"]),
        mode_id=mode.mode_id,
        catalog_id=mode.fault_id,
        onset_s=float(node["onset_s"]),
        clear_s=float(node["clear_s"]) if "clear_s" in node else None,
        params=_pairs(node.get("params", {})),
        source=str(node.get("schedule_source", _SOURCES[0])),
    )


def _scheduled(node: Any, catalog: SensorCatalog) -> ScheduledFault:
    entry = catalog.entry(str(node["type_id"]))
    mode = _mode(entry.failure_modes, str(node["mode_id"]))
    assert mode is not None
    return ScheduledFault(
        instance_id=str(node["instance_id"]),
        device_id=str(node["device_id"]),
        type_id=entry.type_id,
        mode_id=mode.mode_id,
        catalog_id=mode.catalog_id,
        channel_id=mode.target_channel,
        onset_s=float(node["onset_s"]),
        clear_s=float(node["clear_s"]) if "clear_s" in node else None,
        params=_pairs(node.get("params", {})),
        source=str(node.get("schedule_source", _SOURCES[0])),
    )


def _check_times(
    node: Any, path: str, baseline_until_s: float | None
) -> tuple[list[Diagnostic], bool]:
    """TF-C524 and TF-C526 for one listed instance, and whether its times are finite."""
    found: list[Diagnostic] = []
    instance_id = str(node["instance_id"])
    onset_s = float(node["onset_s"])
    clear_s = float(node["clear_s"]) if "clear_s" in node else None

    if not math.isfinite(onset_s) or (clear_s is not None and not math.isfinite(clear_s)):
        found.append(
            _finding(
                "TF-C524",
                f"{instance_id} has a time that is not a finite number of seconds",
                path,
                _mark(node, "onset_s"),
                "leave clear_s out for a fault that does not clear",
            )
        )
        return found, False
    if clear_s is not None and not clear_s > onset_s:
        found.append(
            _finding(
                "TF-C524",
                f"{instance_id} clears at {clear_s:g} s, which is not after its onset "
                f"at {onset_s:g} s",
                path,
                _mark(node, "clear_s"),
                "set clear_s after onset_s, or leave it out for a fault that does not clear",
            )
        )
    if baseline_until_s is not None and onset_s < baseline_until_s:
        found.append(
            _finding(
                "TF-C526",
                f"{instance_id} starts at {onset_s:g} s, inside the baseline window "
                f"that ends at {baseline_until_s:g} s",
                path,
                _mark(node, "onset_s"),
                "move the onset past the window, or set faults_in_baseline: true",
                "a chart fitted on a window that holds a fault has limits the fault widened",
            )
        )
    return found, True


def _check_node_fault(
    node: Any,
    path: str,
    *,
    edge_nodes: Collection[str] | None,
    baseline_until_s: float | None,
) -> list[Diagnostic]:
    """The rules one listed node fault has to meet, apart from the two that read the list."""
    instance_id = str(node["instance_id"])
    edge_node_id = str(node["edge_node_id"])
    mode_id = str(node["mode_id"])
    onset_s = float(node["onset_s"])
    clear_s = float(node["clear_s"]) if "clear_s" in node else None

    found, finite = _check_times(node, path, baseline_until_s)
    if not finite:
        return found
    if edge_nodes is not None and edge_node_id not in edge_nodes:
        hint = nearest(edge_node_id, sorted(edge_nodes))
        found.append(
            _finding(
                "TF-C530",
                f"{instance_id} is on edge node {edge_node_id!r}, which is not in the fleet",
                path,
                _mark(node, "edge_node_id"),
                f"did you mean {hint}?" if hint else "name an edge node of the fleet",
            )
        )
    mode = node_fault_mode(mode_id)
    if mode is None:
        modes = [built.mode_id for built in NODE_FAULT_MODES]
        hint = nearest(mode_id, modes)
        found.append(
            _finding(
                "TF-C528",
                f"{instance_id} is of mode {mode_id!r}, which is not a node fault mode "
                "that is built",
                path,
                _mark(node, "mode_id"),
                f"did you mean {hint}?" if hint else f"the modes are {', '.join(modes)}",
                "a fault on one channel of a device is listed under faults",
            )
        )
        return found

    prefix = f"{mode.fault_id}."
    if not (instance_id.startswith(prefix) and _SERIAL.match(instance_id[len(prefix) :])):
        found.append(
            _finding(
                "TF-C523",
                f"{instance_id} is an instance of {mode.fault_id}, and its id does not say so",
                path,
                _mark(node, "instance_id"),
                f"name it {prefix}0001, with a serial of four digits or more",
                "the stream an instance draws from is named from the class id and the serial",
            )
        )
    if clear_s is None or clear_s > onset_s:
        instance = FaultInstance(
            instance_id, mode_id, onset_s, clear_s, _pairs(node.get("params", {}))
        )
        try:
            mode.check(instance)
        except ValueError as error:
            found.append(
                _finding(
                    "TF-C529",
                    str(error),
                    path,
                    _mark(node, "params" if "params" in node else "mode_id"),
                    f"give the parameters a {mode_id} instance takes",
                )
            )
    return found


def _check_one_at_a_time(
    listed: list[tuple[ScheduledNodeFault, Any]], path: str
) -> list[Diagnostic]:
    """TF-C531 over the node faults that met every other rule."""
    found: list[Diagnostic] = []
    parts: dict[tuple[str, str], list[tuple[ScheduledNodeFault, Any]]] = {}
    for fault, node in listed:
        mode = node_fault_mode(fault.mode_id)
        assert mode is not None
        parts.setdefault((fault.edge_node_id, mode.acts_on), []).append((fault, node))
    for edge_node_id, acts_on in sorted(parts):
        ordered = sorted(
            parts[(edge_node_id, acts_on)],
            key=lambda pair: (pair[0].onset_s, pair[0].instance_id),
        )
        for (earlier, _), (later, node) in zip(ordered, ordered[1:], strict=False):
            if earlier.clear_s is None or later.onset_s < earlier.clear_s:
                until = (
                    "does not clear"
                    if earlier.clear_s is None
                    else (f"clears at {earlier.clear_s:g} s")
                )
                found.append(
                    _finding(
                        "TF-C531",
                        f"{later.instance_id} starts at {later.onset_s:g} s on the {acts_on} "
                        f"of {edge_node_id}, and {earlier.instance_id} acts on it and {until}",
                        path,
                        _mark(node, "onset_s"),
                        f"start it at or after the clear of {earlier.instance_id}",
                        f"one fault at a time acts on the {acts_on} of an edge node",
                    )
                )
    return found


def _mode(modes: tuple[CatalogFailureMode, ...], mode_id: str) -> CatalogFailureMode | None:
    for mode in modes:
        if mode.mode_id == mode_id:
            return mode
    return None


def _check_fault(
    node: Any,
    path: str,
    *,
    catalog: SensorCatalog,
    devices: Mapping[str, str] | None,
    baseline_until_s: float | None,
    registry: FaultTransformRegistry,
) -> list[Diagnostic]:
    """The rules one listed instance has to meet, apart from a unique id."""
    instance_id = str(node["instance_id"])
    device_id = str(node["device_id"])
    type_id = str(node["type_id"])
    mode_id = str(node["mode_id"])
    onset_s = float(node["onset_s"])
    clear_s = float(node["clear_s"]) if "clear_s" in node else None

    found, finite = _check_times(node, path, baseline_until_s)
    if not finite:
        return found
    if devices is not None:
        if device_id not in devices:
            hint = nearest(device_id, sorted(devices))
            found.append(
                _finding(
                    "TF-C527",
                    f"{instance_id} is on device {device_id!r}, which is not in the fleet",
                    path,
                    _mark(node, "device_id"),
                    f"did you mean {hint}?" if hint else "name a device of the fleet",
                )
            )
        elif devices[device_id] != type_id:
            found.append(
                _finding(
                    "TF-C527",
                    f"{instance_id} states {device_id} is a {type_id}, and the fleet "
                    f"has it as a {devices[device_id]}",
                    path,
                    _mark(node, "type_id"),
                    f"set type_id to {devices[device_id]}",
                )
            )

    types = [entry.type_id for entry in catalog.entries]
    if type_id not in types:
        hint = nearest(type_id, types)
        found.append(
            _finding(
                "TF-C521",
                f"{instance_id} is on a {type_id!r}, which is not an entry of the catalog",
                path,
                _mark(node, "type_id"),
                f"did you mean {hint}?" if hint else "name a type_id of the sensor catalog",
            )
        )
        return found
    entry = catalog.entry(type_id)
    mode = _mode(entry.failure_modes, mode_id)
    if mode is None:
        modes = [declared.mode_id for declared in entry.failure_modes]
        hint = nearest(mode_id, modes)
        found.append(
            _finding(
                "TF-C522",
                f"{instance_id} is of mode {mode_id!r}, which {type_id} does not declare",
                path,
                _mark(node, "mode_id"),
                f"did you mean {hint}?" if hint else f"its modes are {', '.join(modes) or 'none'}",
            )
        )
        return found

    prefix = f"{mode.catalog_id}."
    if not (instance_id.startswith(prefix) and _SERIAL.match(instance_id[len(prefix) :])):
        found.append(
            _finding(
                "TF-C523",
                f"{instance_id} is an instance of {mode.catalog_id}, and its id does not say so",
                path,
                _mark(node, "instance_id"),
                f"name it {prefix}0001, with a serial of four digits or more",
                "the stream an instance draws from is named from the class id and the serial",
            )
        )
    if clear_s is None or clear_s > onset_s:
        instance = FaultInstance(
            instance_id, mode_id, onset_s, clear_s, _pairs(node.get("params", {}))
        )
        owner = f"{type_id}.{mode.target_channel} {mode_id} ({instance_id})"
        params = {**dict(mode.params), **dict(instance.params)}
        try:
            channel = entry.channel(mode.target_channel)
            registry.build(FaultContext(mode, instance, channel, owner, params))
        except FaultTransformError as error:
            found.append(
                _finding(
                    "TF-C525",
                    str(error),
                    path,
                    _mark(node, "params" if "params" in node else "mode_id"),
                    "give the parameters the transform of the kind reads",
                )
            )
    return found
