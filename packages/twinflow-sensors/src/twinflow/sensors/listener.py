"""One listener of a fleet: the node monitors, and a detection for each alarm.

WP-P3-04, docs/design/iot-fleet.md 4.6 and 5.12, and
docs/design/variability-and-faults.md C.4. C.4 names the detectors of each
fault class that acts on an edge node. Six that are built read the arrivals
of a listener, each in the module of its class:

    reorder_rate_monitor        F-NET-REORDER     transport.ReorderMonitor
    latency_percentile_monitor  F-NET-LATENCY     transport.LatencyMonitor
    timestamp_delta_chart       F-DEV-CLOCKDRIFT  device_clock.TimestampDeltaMonitor
    timestamp_order_invariant   F-DEV-CLOCKDRIFT  device_clock.TimestampOrderMonitor
    message_gap_monitor         F-DEV-DROP        connection.MessageGapMonitor
    births_per_hour_chart       F-DEV-CRASHLOOP   connection.BirthRateMonitor

A `NodeListener` holds one set of the six for each edge node it hears, with
the limits the caller gives for that node. It takes each arrival once and
hands it to the six in the order above, and it asks the gap monitors for a
silence when the caller says time has passed. Every alarm comes back as a
`NodeDetection`, whose `record` carries the key fields 4.6 lists for
`fleet.fault.detected.v1`.

A seventh detector of C.4 reads no arrival. It reads the boot record
docs/design/iot-fleet.md 5.9 has a device report at every boot:

    uptime_monitor              F-DEV-CRASHLOOP   boot.UptimeMonitor

A node has one when its limits give `uptime_limit_s`, and the caller hands
its boot records over with `observe_boot`.

A listener reads what any listener has: the topic, the payload, and the
instant of each arrival, and what a device reports of its own boots. It
reads no answer key, and a detection holds none. `mode_id_guess` is the one
mode the detector is built for, which is a fact about the detector and not
about the run.

Six things here are an ASSUMPTION of this module. A boot record reaches
the listener at the instant of its boot, since no path of this package
carries one. 4.6 names
`evidence_window` and gives it no shape: it is the sim time of the oldest
observation the alarm rests on and the sim time of the alarm. 4.6 names
`confidence` and no rule for it: a limit that was crossed gives none, and
the field is null. The `device_id` of a detection is the edge node, as it
is in the answer-key record of a node fault, and `channel_id` is null. A
detector id carries the setting that tells two of one kind apart, the
basis of a reorder monitor and the percentile of a latency monitor. And a
detector guesses one mode where its fault class has several: the two clock
detectors guess `clock_drift_ppm`, so a caller that scores them says which
modes that guess stands for. `node_mode_compatibility` of
`twinflow.sensors.node_faults` is the rule this package gives for that.

Not here: the event envelope and its id, which nothing at this layer
makes, so a detection has its place among the detections of its listener
and no `event_id`. A registered schema for the subject. The detectors of
C.4 that are not built: the fleet-health heartbeat timeout, the
configuration compliance audit, the auth-failure rate chart, and the
latency SLO chart as an alarm of its own.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from twinflow.sensors.boot import BootRecord, UptimeAlarm, UptimeMonitor
from twinflow.sensors.connection import (
    LINK_FLAP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    BirthRateAlarm,
    BirthRateMonitor,
    MessageGapAlarm,
    MessageGapMonitor,
)
from twinflow.sensors.device_clock import (
    CLOCK_DRIFT_MODE_ID,
    TimestampDeltaAlarm,
    TimestampDeltaMonitor,
    TimestampOrderAlarm,
    TimestampOrderMonitor,
)
from twinflow.sensors.sparkplug import Message, MessageType
from twinflow.sensors.transport import (
    LATENCY_MODE_ID,
    REORDER_MODE_ID,
    LatencyAlarm,
    LatencyMonitor,
    ReorderAlarm,
    ReorderBasis,
    ReorderMonitor,
    nearest_rank,
)

__all__ = [
    "BIRTHS_DETECTOR",
    "DETECTOR_MODE_GUESS",
    "GAP_DETECTOR",
    "LATENCY_DETECTOR",
    "ORDER_DETECTOR",
    "REORDER_DETECTOR",
    "TIMESTAMP_DELTA_DETECTOR",
    "UPTIME_DETECTOR",
    "ListenerError",
    "ListenerLimits",
    "NodeAlarm",
    "NodeDetection",
    "NodeListener",
    "NodeMonitors",
]

REORDER_DETECTOR = "reorder_rate_monitor"
LATENCY_DETECTOR = "latency_percentile_monitor"
TIMESTAMP_DELTA_DETECTOR = "timestamp_delta_chart"
ORDER_DETECTOR = "timestamp_order_invariant"
GAP_DETECTOR = "message_gap_monitor"
BIRTHS_DETECTOR = "births_per_hour_chart"
UPTIME_DETECTOR = "uptime_monitor"

#: The mode each detector guesses. The first six are in the order a
#: listener asks them about an arrival, and the last reads boot records.
DETECTOR_MODE_GUESS: Mapping[str, str] = MappingProxyType(
    {
        REORDER_DETECTOR: REORDER_MODE_ID,
        LATENCY_DETECTOR: LATENCY_MODE_ID,
        TIMESTAMP_DELTA_DETECTOR: CLOCK_DRIFT_MODE_ID,
        ORDER_DETECTOR: CLOCK_DRIFT_MODE_ID,
        GAP_DETECTOR: LINK_FLAP_MODE_ID,
        BIRTHS_DETECTOR: WATCHDOG_RESET_MODE_ID,
        UPTIME_DETECTOR: WATCHDOG_RESET_MODE_ID,
    }
)

#: An alarm of one of the node monitors.
NodeAlarm = (
    ReorderAlarm
    | LatencyAlarm
    | TimestampDeltaAlarm
    | TimestampOrderAlarm
    | MessageGapAlarm
    | BirthRateAlarm
    | UptimeAlarm
)


#: An alarm of a monitor that reads arrivals, which names its group and node.
_ArrivalAlarm = (
    ReorderAlarm
    | LatencyAlarm
    | TimestampDeltaAlarm
    | TimestampOrderAlarm
    | MessageGapAlarm
    | BirthRateAlarm
)


class ListenerError(ValueError):
    """A listener, or a call on one, that `NodeListener` refuses."""


@dataclass(frozen=True, slots=True)
class ListenerLimits:
    """The limits of the monitors of one edge node.

    C.4 names the detectors and gives none of them a limit, so the caller
    gives each. The monitor a limit goes to checks it. The uptime monitor
    is the one a node may go without: it reads boot records, and a caller
    with none to hand over leaves `uptime_limit_s` out.
    """

    #: How many arrivals the reorder rate is taken over.
    reorder_window: int
    #: The share of that window out of order that raises the alarm.
    reorder_rate: float
    #: How many arrivals the latency percentile is taken over.
    latency_window: int
    #: The percentile, as a share above 0 and below 1.
    latency_quantile: float
    #: The latency the percentile is held to, seconds.
    latency_limit_s: float
    #: The two limits of the timestamp-delta chart, seconds.
    delta_lower_s: float
    delta_upper_s: float
    #: The silence that raises the gap alarm, seconds.
    gap_limit_s: float
    #: The count of NBIRTH messages in the births window that is still in control.
    births_limit: int
    births_window_s: float = 3_600.0
    reorder_basis: ReorderBasis = ReorderBasis.SEQ
    #: The uptime a boot reports that is still in control, seconds. None
    #: for a node with no uptime monitor.
    uptime_limit_s: float | None = None
    #: How many arrivals the timestamp-delta chart takes its smallest delta over.
    delta_window: int = 1

    def for_step(self, step_messages: int) -> ListenerLimits:
        """These limits, with two windows sized for a node that sends that many at once.

        The messages of a step leave together, and one slow message holds
        back those behind it, so a whole step can be late with nothing
        wrong. The timestamp-delta chart gets a window one longer than a
        step. The latency monitor gets the shortest window whose percentile
        lets a whole step be late. The other limits stay as they are.

        Both windows trade speed for quiet: a clock that runs slow and an
        uplink that slows are found later than with a shorter one.
        """
        if (
            isinstance(step_messages, bool)
            or not isinstance(step_messages, int)
            or step_messages < 1
        ):
            raise ListenerError(f"a step has 1 message or more, and got {step_messages!r}")
        quantile = self.latency_quantile
        if not 0.0 < quantile < 1.0:
            raise ListenerError(
                "a latency window can let a step be late for a latency_quantile above 0 "
                f"and below 1, and got {quantile!r}"
            )
        window = step_messages + 1
        while window - nearest_rank(quantile, window) < step_messages:
            window += 1
        return replace(self, delta_window=step_messages + 1, latency_window=window)


@dataclass(frozen=True, slots=True)
class NodeMonitors:
    """The monitors a listener holds for one edge node."""

    reorder: ReorderMonitor
    latency: LatencyMonitor
    delta: TimestampDeltaMonitor
    order: TimestampOrderMonitor
    gap: MessageGapMonitor
    births: BirthRateMonitor
    #: None when the limits of the node give no `uptime_limit_s`.
    uptime: UptimeMonitor | None = None


@dataclass(frozen=True, slots=True)
class NodeDetection:
    """One alarm of a node monitor, as a detection a scorer reads."""

    #: Place among the detections of its listener, from zero.
    sequence: int
    detector_id: str
    group_id: str
    edge_node_id: str
    #: The mode the detector is built for.
    mode_id_guess: str
    #: Sim time of the oldest observation the alarm rests on, seconds.
    since_s: float
    #: Sim time of the alarm, seconds.
    at_s: float
    alarm: NodeAlarm

    def record(self) -> dict[str, Any]:
        """The key fields docs/design/iot-fleet.md 4.6 lists for `fleet.fault.detected.v1`."""
        return {
            "detector_id": self.detector_id,
            "device_id": self.edge_node_id,
            "channel_id": None,
            "mode_id_guess": self.mode_id_guess,
            "evidence_window": {"start_sim_ts": self.since_s, "end_sim_ts": self.at_s},
            "detect_sim_ts": self.at_s,
            "confidence": None,
        }


class NodeListener:
    """The node monitors for each edge node a listener hears.

    `limits` is one `ListenerLimits` for every edge node, or a mapping from
    edge node id to the limits of that node. Under a mapping a message of
    an edge node it does not name is refused. `epoch_ms` is the wall clock
    time of sim time zero, in milliseconds, as the edge nodes have it.

    The caller hands over every arrival in time order with `observe`, and
    calls `check` on its own schedule to find a node that has gone silent.
    A silence is found as late as that schedule makes it. A boot record of
    a node goes to `observe_boot`, in the same time order.
    """

    def __init__(
        self, limits: ListenerLimits | Mapping[str, ListenerLimits], *, epoch_ms: int = 0
    ) -> None:
        if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, int):
            raise ListenerError(
                f"a listener has a whole epoch in milliseconds, and got {epoch_ms!r}"
            )
        self._epoch_ms = epoch_ms
        self._shared: ListenerLimits | None = None
        self._limits: dict[str, ListenerLimits] = {}
        self._nodes: dict[str, NodeMonitors] = {}
        if isinstance(limits, ListenerLimits):
            self._shared = limits
            _monitors(limits, epoch_ms)
        elif isinstance(limits, Mapping):
            if not limits:
                raise ListenerError("a listener has the limits of one edge node or more")
            for edge_node_id, one in limits.items():
                if not isinstance(edge_node_id, str) or not edge_node_id:
                    raise ListenerError(
                        f"limits are given for an edge node id, and got {edge_node_id!r}"
                    )
                if not isinstance(one, ListenerLimits):
                    raise ListenerError(
                        f"the limits of edge node {edge_node_id!r} are a ListenerLimits, "
                        f"and got {type(one).__name__}"
                    )
                self._limits[edge_node_id] = one
            # Each node has its monitors from the start, so a limit a
            # monitor refuses is refused here and not at the first arrival.
            for edge_node_id in sorted(self._limits):
                self._nodes[edge_node_id] = _monitors(self._limits[edge_node_id], epoch_ms)
        else:
            raise ListenerError(
                "a listener takes one ListenerLimits or a mapping from edge node id to one, "
                f"and got {type(limits).__name__}"
            )
        self._last_s: float | None = None
        self._detections: list[NodeDetection] = []

    @property
    def epoch_ms(self) -> int:
        return self._epoch_ms

    @property
    def edge_node_ids(self) -> tuple[str, ...]:
        """The edge nodes the listener holds monitors for, in order of id."""
        return tuple(sorted(self._nodes))

    @property
    def detections(self) -> tuple[NodeDetection, ...]:
        """Every detection so far, in the order raised."""
        return tuple(self._detections)

    def limits(self, edge_node_id: str) -> ListenerLimits:
        """The limits the monitors of one edge node are held to."""
        if self._shared is not None:
            return self._shared
        if edge_node_id not in self._limits:
            raise ListenerError(
                f"the listener has no limits for edge node {edge_node_id!r}; "
                f"it has them for {sorted(self._limits)}"
            )
        return self._limits[edge_node_id]

    def monitors(self, edge_node_id: str) -> NodeMonitors:
        """The monitors of one edge node, whose counts say what each has seen."""
        node = self._nodes.get(edge_node_id)
        if node is None:
            node = _monitors(self.limits(edge_node_id), self._epoch_ms)
            self._nodes[edge_node_id] = node
        return node

    def observe(self, at_s: float, message: Message) -> tuple[NodeDetection, ...]:
        """Take one arrival, and return the detection of each alarm it raises.

        The six monitors of the edge node that read arrivals are asked in
        the order of `DETECTOR_MODE_GUESS`. A STATE message is of no edge
        node and raises nothing.
        """
        self._take(at_s)
        if message.message_type is MessageType.STATE:
            return ()
        parts = message.topic.split("/")
        if len(parts) < 4:
            raise ListenerError(f"{message.topic!r} is not the topic of a {message.message_type}")
        node = self.monitors(parts[3])
        limits = self.limits(parts[3])
        raised: list[tuple[str, _ArrivalAlarm]] = []
        ordered = node.reorder.observe(at_s, message)
        if ordered is not None and ordered.alarm is not None:
            raised.append((f"{REORDER_DETECTOR}.{limits.reorder_basis}", ordered.alarm))
        timed = node.latency.observe(at_s, message)
        if timed is not None and timed.alarm is not None:
            raised.append((_latency_detector(limits.latency_quantile), timed.alarm))
        charted = node.delta.observe(at_s, message)
        if charted is not None and charted.alarm is not None:
            raised.append((TIMESTAMP_DELTA_DETECTOR, charted.alarm))
        back = node.order.observe(at_s, message)
        if back is not None:
            raised.append((ORDER_DETECTOR, back))
        silent = node.gap.observe(at_s, message)
        if silent is not None:
            raised.append((GAP_DETECTOR, silent))
        born = node.births.observe(at_s, message)
        if born is not None and born.alarm is not None:
            raised.append((BIRTHS_DETECTOR, born.alarm))
        return self._detected(raised)

    def observe_boot(self, record: BootRecord, *, group_id: str) -> tuple[NodeDetection, ...]:
        """Take one boot record of an edge node, and return the detection it raises.

        The `device_id` of the record is the edge node id. A boot record
        has no topic, so the caller names the group of the node. A node
        whose limits give no `uptime_limit_s` has no monitor to take it,
        and the record is refused.
        """
        if not isinstance(record, BootRecord):
            raise ListenerError(f"a listener takes a BootRecord, and got {type(record).__name__}")
        if not isinstance(group_id, str) or not group_id:
            raise ListenerError(f"a boot record is of a node in a group, and got {group_id!r}")
        monitor = self.monitors(record.device_id).uptime
        if monitor is None:
            raise ListenerError(
                f"edge node {record.device_id!r} has no uptime monitor; give its limits "
                "an uptime_limit_s"
            )
        self._take(record.at_s)
        alarm = monitor.observe(record).alarm
        if alarm is None:
            return ()
        detection = NodeDetection(
            sequence=len(self._detections),
            detector_id=UPTIME_DETECTOR,
            group_id=group_id,
            edge_node_id=alarm.device_id,
            mode_id_guess=DETECTOR_MODE_GUESS[UPTIME_DETECTOR],
            since_s=alarm.since_s,
            at_s=alarm.at_s,
            alarm=alarm,
        )
        self._detections.append(detection)
        return (detection,)

    def check(self, at_s: float) -> tuple[NodeDetection, ...]:
        """The detection of each edge node that has been silent too long at `at_s`.

        In order of edge node id. A node the listener has never heard is
        not watched.
        """
        self._take(at_s)
        raised: list[tuple[str, _ArrivalAlarm]] = []
        for edge_node_id in sorted(self._nodes):
            raised.extend(
                (GAP_DETECTOR, alarm) for alarm in self._nodes[edge_node_id].gap.check(at_s)
            )
        return self._detected(raised)

    def _take(self, at_s: float) -> None:
        if isinstance(at_s, bool) or not isinstance(at_s, int | float) or not math.isfinite(at_s):
            raise ListenerError(f"a listener is called at a finite instant, and got {at_s!r}")
        if self._last_s is not None and at_s < self._last_s:
            raise ListenerError(
                f"a call at {at_s:g} s follows one at {self._last_s:g} s; a listener takes "
                "its arrivals and its checks in time order"
            )
        self._last_s = float(at_s)

    def _detected(self, raised: list[tuple[str, _ArrivalAlarm]]) -> tuple[NodeDetection, ...]:
        found = []
        for detector_id, alarm in raised:
            detection = NodeDetection(
                sequence=len(self._detections),
                detector_id=detector_id,
                group_id=alarm.group_id,
                edge_node_id=alarm.edge_node_id,
                mode_id_guess=DETECTOR_MODE_GUESS[detector_id.split(".", 1)[0]],
                since_s=alarm.since_s,
                at_s=alarm.at_s,
                alarm=alarm,
            )
            self._detections.append(detection)
            found.append(detection)
        return tuple(found)


def _latency_detector(quantile: float) -> str:
    """The id of a latency monitor: its name and its percentile, as `p90` or `p99.9`."""
    return f"{LATENCY_DETECTOR}.p{round(100 * quantile, 6):g}"


def _monitors(limits: ListenerLimits, epoch_ms: int) -> NodeMonitors:
    return NodeMonitors(
        reorder=ReorderMonitor(
            basis=limits.reorder_basis,
            window=limits.reorder_window,
            alarm_rate=limits.reorder_rate,
        ),
        latency=LatencyMonitor(
            window=limits.latency_window,
            quantile=limits.latency_quantile,
            limit_s=limits.latency_limit_s,
            epoch_ms=epoch_ms,
        ),
        delta=TimestampDeltaMonitor(
            lower_s=limits.delta_lower_s,
            upper_s=limits.delta_upper_s,
            epoch_ms=epoch_ms,
            window=limits.delta_window,
        ),
        order=TimestampOrderMonitor(),
        gap=MessageGapMonitor(limit_s=limits.gap_limit_s),
        births=BirthRateMonitor(limit=limits.births_limit, window_s=limits.births_window_s),
        uptime=(
            None if limits.uptime_limit_s is None else UptimeMonitor(limit_s=limits.uptime_limit_s)
        ),
    )
