"""The path a message takes from an edge node to whoever hears it, and its two faults.

WP-P3-04, docs/design/iot-fleet.md 5.12 and docs/design/variability-and-faults.md
C.4. The fault mapping table of 5.12 lists `out_of_order_delivery` as the mode
of fault class F-NET-REORDER, and C.4 gives the class two parameters,
`reorder_p` and `max_displacement`, and an answer key of the instance plus
the ids of the reordered messages.

A `ReorderPath` stands between one edge node and its listeners. A message is
handed to `send` in the order the node publishes it, and `send` returns the
messages that arrive, in the order they arrive. While no fault acts, a
message arrives as it is sent. While a fault instance acts, one draw decides
whether the message is held, with probability `reorder_p`, and a second draw
gives a held message its displacement, a whole number from 1 to
`max_displacement`. A message held at position `p` with displacement `d`
arrives straight after the message at position `p + d` is sent. `flush`
delivers what is still held.

The mechanics are an ASSUMPTION of this module. C.4 names the two parameters
and fixes neither a distribution for the displacement nor its unit. Here the
displacement is uniform and counted in sends, so a message is late by at
most `max_displacement` arrivals whatever the traffic rate is.

The path changes order and nothing else. A delivery carries the very message
that was sent, so a fault label has no way onto the wire (R7). The answer key
is exact and is kept apart from the messages: `ground_truth` lists each
message that arrived after one sent later than it, with the instance that
held it.

Every draw comes from the stream `fault_stream("F-NET-REORDER", instance_id)`
names, through the injected `streams` (R6). A send outside every fault window
takes no draw, so adding an instance leaves the draws of every other stream
as they were (INV-DET-3).

A `ReorderMonitor` is the other side: the two detectors C.4 names for the
class, a monotone source timestamp counter and a reorder rate monitor. It
reads the arrivals a listener has and no answer key, so the two can be
scored against each other.

A `LatencyPath` gives every message a latency and keeps the order. The
latency is the lognormal of variability-and-faults.md B.1, with the median
and the `sigma_log` of the publish-to-historian row of B.3. The mapping
table lists `uplink_latency_inflation` as the mode of F-NET-LATENCY, and C.4
gives the class `median_multiplier`, `sigma_log_delta`, and `duty_cycle`.
An instance multiplies the median and adds to the `sigma_log` of the
messages it acts on.

Three things about the latency path are an ASSUMPTION of this module. A
message never arrives before one sent earlier, as on one connection, so a
slow message holds back the ones behind it. A `duty_cycle` below 1 decides
each send alone, by one draw. And the ramp C.4 gives the onset has its
length in `ramp_h`, the name the fault tables give the ramp of three other
classes and not this one, and is a straight line. At the share `s` of the
ramp gone, the median is multiplied by `1 + s * (median_multiplier - 1)`
and `s * sigma_log_delta` is added to the `sigma_log`. An instance with no
`ramp_h`, or one of 0, is a step. A send at the onset of a ramp is at a
share of 0, so the instance does not act on it.

The healthy draw of a message comes from the stream `latency_stream` names
and is taken on every send. A fault scales that draw and takes none of its
own for the latency (R6), so a run with a fault and a run without are paired
message by message (A.5). Only a `duty_cycle` below 1 draws from the stream
of the instance.

A `LatencyMonitor` is the other side of that path: the two detectors C.4
names for the class, a latency SLO chart and a percentile monitor. It reads
the instant a message arrives and the source timestamp the message carries,
and no answer key.

The two paths chain. A delivery of a `ReorderPath` is sent through a
`LatencyPath` at the instant the first released it, and each path keeps its
own answer key. A message the first holds is late by the hold, which a
listener reads as latency.

Not here: F-NET-REDELIVER, which acts on QoS 1 traffic. An edge node publishes
its messages at QoS 0, so that fault is on the mirror and in
`twinflow.sensors.redelivery`. F-NET-BROKER and F-NET-BUFOVERFLOW. A path that
keeps the order of one topic while it changes the order between topics.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right, insort
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.sparkplug import SEQUENCE_MODULUS, Message, MessageType

__all__ = [
    "DeliveredMessage",
    "INGEST_LATENCY_MEDIAN_S",
    "INGEST_LATENCY_SIGMA_LOG",
    "LATENCY_FAULT_ID",
    "LATENCY_MODE_ID",
    "LatencyAlarm",
    "LatencyCounts",
    "LatencyMonitor",
    "LatencyObservation",
    "LatencyPath",
    "REORDER_FAULT_ID",
    "REORDER_MODE_ID",
    "ReorderAlarm",
    "ReorderBasis",
    "ReorderCounts",
    "ReorderMonitor",
    "ReorderObservation",
    "ReorderPath",
    "TransportFaultError",
    "latency_stream",
]

#: The fault class of variability-and-faults.md C.4.
REORDER_FAULT_ID = "F-NET-REORDER"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
REORDER_MODE_ID = "out_of_order_delivery"

_PARAMS = frozenset({"reorder_p", "max_displacement"})

#: The fault class of variability-and-faults.md C.4.
LATENCY_FAULT_ID = "F-NET-LATENCY"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
LATENCY_MODE_ID = "uplink_latency_inflation"
#: The median of the publish-to-historian latency, seconds: 15 ms, the row of
#: variability-and-faults.md B.3 with the key `variability.telemetry.ingest_latency`.
INGEST_LATENCY_MEDIAN_S = 0.015
#: The `sigma_log` of the same row.
INGEST_LATENCY_SIGMA_LOG = 0.7

_LATENCY_NEEDED = frozenset({"median_multiplier", "sigma_log_delta"})
_LATENCY_PARAMS = _LATENCY_NEEDED | {"duty_cycle", "ramp_h"}
_HOUR_S = 3600.0


class TransportFaultError(ValueError):
    """A transport fault instance, or a send, that the path refuses."""


@dataclass(frozen=True, slots=True)
class DeliveredMessage:
    """One message as it arrives: where it was in the send order and where it came out."""

    #: Place in the order the edge node sent it, from zero.
    position: int
    #: Place in the order it arrived, from zero.
    arrival: int
    #: Sim time of the send, seconds.
    sent_s: float
    #: Sim time of the arrival, seconds. On a reorder path it is the instant
    #: of the send that released the message, or of the flush. On a latency
    #: path it is the send plus the latency of the message.
    arrived_s: float
    #: The message that was sent, unchanged.
    message: Message
    #: The fault instance that acted on the message, or None.
    instance_id: str | None
    #: Whether a message sent later arrived before this one.
    late: bool


@dataclass(frozen=True, slots=True)
class _Reorder:
    instance: FaultInstance
    reorder_p: float
    max_displacement: int


@dataclass(frozen=True, slots=True)
class _Held:
    release: int
    position: int
    sent_s: float
    message: Message
    instance_id: str


class ReorderPath:
    """The delivery path of one edge node under its out-of-order delivery faults.

    `faults` are the F-NET-REORDER instances of the path. Each has the mode
    id `out_of_order_delivery` and the parameters `reorder_p`, a probability
    above 0 and at most 1, and `max_displacement`, a whole number of 1 or
    more. Two instances whose windows overlap are refused, so one instance
    at most acts on a send.

    `streams` returns the generator of a named stream. The path asks for the
    stream of an instance at the first send the instance acts on.
    """

    def __init__(
        self,
        faults: Sequence[FaultInstance] = (),
        streams: Callable[[str], Any] | None = None,
    ) -> None:
        reorders = sorted((_reorder(fault) for fault in faults), key=_window_start)
        seen: set[str] = set()
        for reorder in reorders:
            if reorder.instance.instance_id in seen:
                raise TransportFaultError(
                    f"two faults of the path have the instance id {reorder.instance.instance_id}"
                )
            seen.add(reorder.instance.instance_id)
        for earlier, later in zip(reorders, reorders[1:], strict=False):
            clear_s = earlier.instance.clear_s
            if clear_s is None or later.instance.onset_s < clear_s:
                raise TransportFaultError(
                    f"{earlier.instance.instance_id} and {later.instance.instance_id} act at "
                    "the same time; one reorder fault acts on a path at a time"
                )
        if reorders and streams is None:
            raise TransportFaultError(
                "a path with a reorder fault draws, and was given no streams to draw from"
            )
        self._reorders = tuple(reorders)
        self._streams = streams
        self._generators: dict[str, Any] = {}
        self._held: list[_Held] = []
        self._truth: list[DeliveredMessage] = []
        self._last_s: float | None = None
        self._front = -1
        #: How many messages the path was handed.
        self.sent = 0
        #: How many messages have arrived.
        self.delivered = 0
        #: How many messages arrived after one sent later than them.
        self.reordered = 0

    @property
    def faults(self) -> tuple[FaultInstance, ...]:
        """The instances of the path, in order of onset."""
        return tuple(reorder.instance for reorder in self._reorders)

    @property
    def held(self) -> int:
        """How many messages are sent and have not arrived."""
        return len(self._held)

    def send(self, at_s: float, message: Message) -> tuple[DeliveredMessage, ...]:
        """Hand the path the next message of the node, and return what arrives.

        The arrivals are in arrival order. They are this message unless it
        is held, and then every held message whose turn has come. A send at
        an instant before the last one is refused before any draw.
        """
        if not math.isfinite(at_s):
            raise TransportFaultError(f"a message is sent at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"a message sent at {at_s:g} s follows one sent at {self._last_s:g} s; "
                "a path takes its messages in time order"
            )
        self._last_s = at_s
        position = self.sent
        self.sent += 1

        arrivals: list[DeliveredMessage] = []
        reorder = self._acting(at_s)
        displacement = 0 if reorder is None else self._displacement(reorder)
        if reorder is None or displacement == 0:
            arrivals.append(self._arrive(position, at_s, at_s, message, None))
        else:
            self._held.append(
                _Held(
                    position + displacement, position, at_s, message, reorder.instance.instance_id
                )
            )
        due = sorted(
            (held for held in self._held if held.release <= position),
            key=lambda held: (held.release, held.position),
        )
        self._held = [held for held in self._held if held.release > position]
        arrivals.extend(self._release(held, at_s) for held in due)
        return tuple(arrivals)

    def flush(self, at_s: float | None = None) -> tuple[DeliveredMessage, ...]:
        """Deliver every message still held, in the order their turns would have come.

        `at_s` is the instant they arrive, and the instant of the last send
        when none is given. An instant before the last send is refused.
        """
        if at_s is None:
            at_s = 0.0 if self._last_s is None else self._last_s
        if not math.isfinite(at_s):
            raise TransportFaultError(f"a flush is at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"a flush at {at_s:g} s follows a send at {self._last_s:g} s; "
                "a path takes its messages in time order"
            )
        self._last_s = at_s
        due = sorted(self._held, key=lambda held: (held.release, held.position))
        self._held = []
        return tuple(self._release(held, at_s) for held in due)

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """The answer key of the path: one record a message that arrived out of order.

        A record names the fault class, the mode, and the instance that held
        the message, and identifies the message by its place in the send
        order, its topic, and its Sparkplug `seq`. A held message that no
        later message overtook arrived in order and has no record.
        """
        return tuple(
            {
                "fault_id": REORDER_FAULT_ID,
                "mode_id": REORDER_MODE_ID,
                "instance_id": delivery.instance_id,
                "position": delivery.position,
                "arrival": delivery.arrival,
                "sent_s": delivery.sent_s,
                "arrived_s": delivery.arrived_s,
                "topic": delivery.message.topic,
                "seq": delivery.message.payload.seq,
            }
            for delivery in self._truth
        )

    def _acting(self, at_s: float) -> _Reorder | None:
        for reorder in self._reorders:
            if reorder.instance.active(at_s):
                return reorder
        return None

    def _displacement(self, reorder: _Reorder) -> int:
        """Zero for a message that is not held, or how many sends a held one waits."""
        instance_id = reorder.instance.instance_id
        rng = self._generators.get(instance_id)
        if rng is None:
            if self._streams is None:  # pragma: no cover - refused at construction
                raise TransportFaultError("the path was given no streams to draw from")
            rng = self._streams(fault_stream(REORDER_FAULT_ID, instance_id))
            self._generators[instance_id] = rng
        if not float(rng.random()) < reorder.reorder_p:
            return 0
        return int(rng.integers(1, reorder.max_displacement + 1))

    def _release(self, held: _Held, at_s: float) -> DeliveredMessage:
        return self._arrive(held.position, held.sent_s, at_s, held.message, held.instance_id)

    def _arrive(
        self,
        position: int,
        sent_s: float,
        arrived_s: float,
        message: Message,
        instance_id: str | None,
    ) -> DeliveredMessage:
        late = position < self._front
        self._front = max(self._front, position)
        delivery = DeliveredMessage(
            position, self.delivered, sent_s, arrived_s, message, instance_id, late
        )
        self.delivered += 1
        if late:
            self.reordered += 1
            self._truth.append(delivery)
        return delivery


def _window_start(reorder: _Reorder) -> tuple[float, str]:
    return (reorder.instance.onset_s, reorder.instance.instance_id)


def _reorder(fault: FaultInstance) -> _Reorder:
    """Check one instance and read its two parameters."""
    if fault.mode_id != REORDER_MODE_ID:
        raise TransportFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a reorder path takes "
            f"{REORDER_MODE_ID!r} and no other"
        )
    params = dict(fault.params)
    unknown = sorted(set(params) - _PARAMS)
    missing = sorted(_PARAMS - set(params))
    if unknown or missing:
        raise TransportFaultError(
            f"{fault.instance_id} takes the parameters reorder_p and max_displacement; "
            f"missing {missing}, not known {unknown}"
        )
    reorder_p = params["reorder_p"]
    if (
        isinstance(reorder_p, bool)
        or not isinstance(reorder_p, int | float)
        or not 0.0 < reorder_p <= 1.0
    ):
        raise TransportFaultError(
            f"{fault.instance_id} has a reorder_p of {reorder_p!r}; it is a probability "
            "above 0 and at most 1"
        )
    max_displacement = params["max_displacement"]
    if (
        isinstance(max_displacement, bool)
        or not isinstance(max_displacement, int)
        or max_displacement < 1
    ):
        raise TransportFaultError(
            f"{fault.instance_id} has a max_displacement of {max_displacement!r}; it is a "
            "whole number of 1 or more"
        )
    return _Reorder(fault, float(reorder_p), max_displacement)


# What a listener can tell from the arrivals alone.


class ReorderBasis(StrEnum):
    """What tells a monitor that a message arrived out of order."""

    #: The Sparkplug `seq` is behind one already taken from the edge node.
    SEQ = "seq"
    #: The source timestamp is before one already taken from the edge node.
    SOURCE_TIMESTAMP = "source_timestamp"


@dataclass(frozen=True, slots=True)
class ReorderAlarm:
    """The reorder rate of one edge node reached the limit of its monitor."""

    #: Sim time of the arrival that took the rate to the limit, seconds.
    at_s: float
    group_id: str
    edge_node_id: str
    #: The share of the window that arrived out of order.
    rate: float
    #: How many arrivals the window holds.
    window: int
    basis: ReorderBasis
    #: Sim time of the oldest arrival of the window, seconds.
    since_s: float


@dataclass(frozen=True, slots=True)
class ReorderObservation:
    """What a monitor made of one arrival."""

    #: Place of the arrival among those observed from its edge node, from zero.
    arrival: int
    at_s: float
    group_id: str
    edge_node_id: str
    #: Whether the `seq` is behind one already taken since the last NBIRTH.
    behind_seq: bool
    #: Whether the source timestamp is before one already taken.
    behind_timestamp: bool
    #: The alarm this arrival raised. None for an arrival that raised none.
    alarm: ReorderAlarm | None


@dataclass(frozen=True, slots=True)
class ReorderCounts:
    """What a monitor has counted for one edge node."""

    arrivals: int
    #: Arrivals whose `seq` was behind. The count C.4 has no name for.
    behind_seq: int
    #: Arrivals whose source timestamp went backwards. The monotone source
    #: timestamp counter of C.4.
    behind_timestamp: int
    alarms: int
    in_alarm: bool


class _Watched:
    __slots__ = (
        "alarms",
        "arrivals",
        "behind_seq",
        "behind_timestamp",
        "front_seq",
        "in_alarm",
        "latest_timestamp",
        "times",
        "window",
    )

    def __init__(self, window: int) -> None:
        self.arrivals = 0
        self.behind_seq = 0
        self.behind_timestamp = 0
        self.alarms = 0
        self.in_alarm = False
        self.front_seq: int | None = None
        self.latest_timestamp: int | None = None
        self.window: deque[bool] = deque(maxlen=window)
        #: The instants of the arrivals of the window.
        self.times: deque[float] = deque(maxlen=window)


class ReorderMonitor:
    """The two detectors C.4 names for F-NET-REORDER, on the arrivals of one listener.

    The monitor reads what a listener has: the topic, the `seq`, and the
    source timestamp of each message, in the order they arrive. It reads no
    answer key. For each edge node it keeps two counts and one rate.

    The monotone source timestamp counter counts the arrivals whose source
    timestamp is before one already taken from the node. It cannot see two
    messages change places when both carry one timestamp, which is every
    pair an edge node publishes at one instant.

    The second count is of arrivals whose `seq` is behind one already taken
    since the node's last NBIRTH. `seq` counts from 0 to 255 and starts again,
    so a message is behind when it is the nearer way round to call it so:
    fewer than 128 behind. An NDEATH ends the count, and the next NBIRTH
    starts it.

    The reorder rate monitor is the share of the last `window` arrivals of a
    node that `basis` calls out of order. Once a window is full, an alarm is
    raised when the share reaches `alarm_rate`, and no other is raised until
    the share has fallen below it. C.4 names the monitor and gives it no
    window and no limit, so the caller gives both.
    """

    def __init__(self, *, basis: ReorderBasis, window: int, alarm_rate: float) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise TransportFaultError(
                f"a reorder monitor has a window of 1 arrival or more, and got {window!r}"
            )
        if (
            isinstance(alarm_rate, bool)
            or not isinstance(alarm_rate, int | float)
            or not 0.0 < alarm_rate <= 1.0
        ):
            raise TransportFaultError(
                f"a reorder monitor alarms at a share above 0 and at most 1, and got {alarm_rate!r}"
            )
        self._basis = ReorderBasis(basis)
        self._window = window
        self._alarm_rate = float(alarm_rate)
        self._nodes: dict[tuple[str, str], _Watched] = {}
        self._last_s: float | None = None

    @property
    def basis(self) -> ReorderBasis:
        return self._basis

    def observe(self, at_s: float, message: Message) -> ReorderObservation | None:
        """Take one arrival, and say what it shows.

        None for a message that is not judged: a STATE message or a command,
        which no edge node sends, and an NDEATH, which a server may publish
        on a node's behalf long after the node composed it.
        """
        if not math.isfinite(at_s):
            raise TransportFaultError(f"an arrival is at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"an arrival at {at_s:g} s follows one at {self._last_s:g} s; a monitor takes "
                "its arrivals in time order"
            )
        self._last_s = at_s
        kind = message.message_type
        if kind in (MessageType.STATE, MessageType.NCMD, MessageType.DCMD):
            return None
        parts = message.topic.split("/")
        if len(parts) < 4:
            raise TransportFaultError(f"{message.topic!r} is not the topic of a {kind}")
        key = (parts[1], parts[3])
        node = self._nodes.setdefault(key, _Watched(self._window))
        if kind is MessageType.NDEATH:
            node.front_seq = None
            return None

        behind_seq = self._behind_seq(node, kind, message.payload.seq)
        timestamp = message.payload.timestamp
        behind_timestamp = node.latest_timestamp is not None and timestamp < node.latest_timestamp
        if not behind_timestamp:
            node.latest_timestamp = timestamp
        arrival = node.arrivals
        node.arrivals += 1
        node.behind_seq += behind_seq
        node.behind_timestamp += behind_timestamp
        node.window.append(behind_seq if self._basis is ReorderBasis.SEQ else behind_timestamp)
        node.times.append(at_s)
        return ReorderObservation(
            arrival=arrival,
            at_s=at_s,
            group_id=key[0],
            edge_node_id=key[1],
            behind_seq=behind_seq,
            behind_timestamp=behind_timestamp,
            alarm=self._alarm(node, key, at_s),
        )

    def counts(self, group_id: str, edge_node_id: str) -> ReorderCounts:
        """What the monitor has counted for one edge node, all zero for one it has not heard."""
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            return ReorderCounts(0, 0, 0, 0, False)
        return ReorderCounts(
            node.arrivals, node.behind_seq, node.behind_timestamp, node.alarms, node.in_alarm
        )

    def _behind_seq(self, node: _Watched, kind: MessageType, seq: int | None) -> bool:
        if seq is None:
            return False
        if kind is MessageType.NBIRTH or node.front_seq is None:
            node.front_seq = seq
            return False
        ahead = (seq - node.front_seq) % SEQUENCE_MODULUS
        if ahead >= SEQUENCE_MODULUS // 2:
            return True
        node.front_seq = seq
        return False

    def _alarm(self, node: _Watched, key: tuple[str, str], at_s: float) -> ReorderAlarm | None:
        if len(node.window) < self._window:
            return None
        rate = sum(node.window) / self._window
        if rate < self._alarm_rate:
            node.in_alarm = False
            return None
        if node.in_alarm:
            return None
        node.in_alarm = True
        node.alarms += 1
        return ReorderAlarm(at_s, key[0], key[1], rate, self._window, self._basis, node.times[0])


# The latency of the path, and the fault that inflates it.


@dataclass(frozen=True, slots=True)
class _Inflation:
    instance: FaultInstance
    median_multiplier: float
    sigma_log_delta: float
    duty_cycle: float
    ramp_s: float

    def share(self, at_s: float) -> float:
        """The share of the ramp gone at an instant: 1 with no ramp, and past its end."""
        if self.ramp_s == 0.0:
            return 1.0
        return min(1.0, (at_s - self.instance.onset_s) / self.ramp_s)


def latency_stream(entity_id: str) -> str:
    """The stream the healthy latency of one path is drawn from.

    It is `telemetry.ingest.<entity_id>.latency`, a per-entity name of the
    grammar of variability-and-faults.md A.2.
    """
    if not entity_id or "." in entity_id or entity_id != entity_id.strip():
        raise TransportFaultError(
            f"a path is named by an entity id with no dot and no space around it, "
            f"and got {entity_id!r}"
        )
    return f"telemetry.ingest.{entity_id}.latency"


class LatencyPath:
    """The delivery path of one edge node, with a latency on every message.

    The latency of a message is `median_s * exp(sigma_log * Z)` for one
    standard normal draw `Z`, the lognormal of variability-and-faults.md
    B.1. The defaults are the publish-to-historian row of B.3. A message
    never arrives before one sent earlier, so a slow message holds back the
    ones behind it.

    `faults` are the F-NET-LATENCY instances of the path. Each has the mode
    id `uplink_latency_inflation` and the parameters `median_multiplier`, at
    least 1, and `sigma_log_delta`, at least 0, of which one is above its
    floor, and may give `duty_cycle`, the share of its sends it acts on,
    above 0 and at most 1. The latency of a message an instance acts on is
    `median_s * median_multiplier * exp((sigma_log + sigma_log_delta) * Z)`,
    with the draw `Z` the message has with no fault. Two instances whose
    windows overlap are refused.

    An instance may also give `ramp_h`, the hours its onset takes, of 0 or
    more. At the share `s` of the ramp gone the multiplier is
    `1 + s * (median_multiplier - 1)` and the addition `s * sigma_log_delta`,
    and from the end of the ramp they are the two parameters. The instance
    acts on no send at a share of 0. A `ramp_h` of 0 is a step.

    `streams` returns the generator of a named stream. `entity_id` names the
    path in the stream its latency is drawn from.

    Rule R6 of variability-and-faults.md C.1 has a fault leave the draws of
    every stream but its own as they are. Two calls keep the stream of the
    path to that when a fault changes which messages the node sends. `skip`
    takes the draw of a message the node did not send. And a `send` that
    names a `stream` takes the draw of its message from that stream, which
    is how a message that only a fault causes, a will or a rebirth, is
    carried.
    """

    def __init__(
        self,
        entity_id: str,
        streams: Callable[[str], Any],
        *,
        median_s: float = INGEST_LATENCY_MEDIAN_S,
        sigma_log: float = INGEST_LATENCY_SIGMA_LOG,
        faults: Sequence[FaultInstance] = (),
    ) -> None:
        self._stream = latency_stream(entity_id)
        if isinstance(median_s, bool) or not math.isfinite(median_s) or median_s <= 0:
            raise TransportFaultError(
                f"a median latency is a finite number of seconds above zero, and got {median_s!r}"
            )
        if isinstance(sigma_log, bool) or not math.isfinite(sigma_log) or sigma_log < 0:
            raise TransportFaultError(
                f"a sigma_log is a finite number of at least zero, and got {sigma_log!r}"
            )
        inflations = sorted((_inflation(fault) for fault in faults), key=_inflation_start)
        seen: set[str] = set()
        for inflation in inflations:
            if inflation.instance.instance_id in seen:
                raise TransportFaultError(
                    f"two faults of the path have the instance id {inflation.instance.instance_id}"
                )
            seen.add(inflation.instance.instance_id)
        for earlier, later in zip(inflations, inflations[1:], strict=False):
            clear_s = earlier.instance.clear_s
            if clear_s is None or later.instance.onset_s < clear_s:
                raise TransportFaultError(
                    f"{earlier.instance.instance_id} and {later.instance.instance_id} act at "
                    "the same time; one latency fault acts on a path at a time"
                )
        self._median_s = float(median_s)
        self._sigma_log = float(sigma_log)
        self._inflations = tuple(inflations)
        self._streams = streams
        self._rng: Any = None
        self._generators: dict[str, Any] = {}
        self._acted: dict[str, list[int]] = {
            inflation.instance.instance_id: [] for inflation in inflations
        }
        self._last_s: float | None = None
        self._last_arrival_s = -math.inf
        #: How many messages the path was handed. Each one has arrived.
        self.sent = 0
        #: How many messages a fault instance acted on.
        self.inflated = 0
        #: How many draws were taken for a message the node did not send.
        self.skipped = 0

    @property
    def stream(self) -> str:
        """The stream the healthy latency of the path is drawn from."""
        return self._stream

    @property
    def faults(self) -> tuple[FaultInstance, ...]:
        """The instances of the path, in order of onset."""
        return tuple(inflation.instance for inflation in self._inflations)

    def send(self, at_s: float, message: Message, *, stream: str | None = None) -> DeliveredMessage:
        """Hand the path the next message of the node, and return its arrival.

        Every send takes one draw from the stream of the path, with a fault
        or without one, so a run with a fault and a run without have the
        same draw for the same message. A send an instance with a
        `duty_cycle` below 1 is active on takes one more, from the stream of
        the instance, at any share of its ramp. A send at an instant before
        the last one is refused before any draw.

        `stream` names the stream the draw of this message comes from, in
        place of the stream of the path. It is the stream of the fault
        instance for a message that instance caused.
        """
        if not math.isfinite(at_s):
            raise TransportFaultError(f"a message is sent at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"a message sent at {at_s:g} s follows one sent at {self._last_s:g} s; "
                "a path takes its messages in time order"
            )
        self._last_s = at_s
        position = self.sent
        self.sent += 1

        draw = float(self._generator(stream).normal(0.0, 1.0))
        median_s, sigma_log = self._median_s, self._sigma_log
        inflation = self._acting(at_s)
        instance_id: str | None = None
        share = 0.0
        if inflation is not None and self._acts(inflation):
            share = inflation.share(at_s)
        if inflation is not None and share > 0.0:
            instance_id = inflation.instance.instance_id
            if share < 1.0:
                median_s *= 1.0 + share * (inflation.median_multiplier - 1.0)
                sigma_log += share * inflation.sigma_log_delta
            else:
                median_s *= inflation.median_multiplier
                sigma_log += inflation.sigma_log_delta
            self._acted[instance_id].append(position)
            self.inflated += 1
        arrived_s = max(at_s + median_s * math.exp(sigma_log * draw), self._last_arrival_s)
        self._last_arrival_s = arrived_s
        return DeliveredMessage(position, position, at_s, arrived_s, message, instance_id, False)

    def skip(self, count: int = 1) -> None:
        """Take the draws of `count` messages the node did not send.

        Nothing arrives. The stream of the path is then where it is on a
        run whose node sent them.
        """
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise TransportFaultError(
                f"a path skips a whole number of messages of 0 or more, and got {count!r}"
            )
        for _ in range(count):
            self._generator(None).normal(0.0, 1.0)
        self.skipped += count

    def _generator(self, stream: str | None) -> Any:
        if stream is None:
            if self._rng is None:
                self._rng = self._streams(self._stream)
            return self._rng
        rng = self._generators.get(stream)
        if rng is None:
            rng = self._streams(stream)
            self._generators[stream] = rng
        return rng

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """The answer key of the path: one record an instance, in order of onset.

        A record names the fault class, the mode, and the instance, gives
        its window, its parameters and the hours of its ramp, and lists the
        place in the send order of each message it acted on. `median_s` and
        `sigma_log` are the latency parameters from the end of the ramp.
        """
        return tuple(
            {
                "fault_id": LATENCY_FAULT_ID,
                "mode_id": LATENCY_MODE_ID,
                "instance_id": inflation.instance.instance_id,
                "onset_s": inflation.instance.onset_s,
                "clear_s": inflation.instance.clear_s,
                "median_multiplier": inflation.median_multiplier,
                "sigma_log_delta": inflation.sigma_log_delta,
                "duty_cycle": inflation.duty_cycle,
                "ramp_h": inflation.ramp_s / _HOUR_S,
                "median_s": self._median_s * inflation.median_multiplier,
                "sigma_log": self._sigma_log + inflation.sigma_log_delta,
                "positions": tuple(self._acted[inflation.instance.instance_id]),
            }
            for inflation in self._inflations
        )

    def _acting(self, at_s: float) -> _Inflation | None:
        for inflation in self._inflations:
            if inflation.instance.active(at_s):
                return inflation
        return None

    def _acts(self, inflation: _Inflation) -> bool:
        """Whether an active instance acts on this send: always, at a duty cycle of 1."""
        if inflation.duty_cycle >= 1.0:
            return True
        instance_id = inflation.instance.instance_id
        rng = self._generators.get(instance_id)
        if rng is None:
            rng = self._streams(fault_stream(LATENCY_FAULT_ID, instance_id))
            self._generators[instance_id] = rng
        return float(rng.random()) < inflation.duty_cycle


def _inflation_start(inflation: _Inflation) -> tuple[float, str]:
    return (inflation.instance.onset_s, inflation.instance.instance_id)


def _real(fault: FaultInstance, name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise TransportFaultError(
            f"{fault.instance_id} has a {name} of {value!r}; it is a finite number"
        )
    return float(value)


def _inflation(fault: FaultInstance) -> _Inflation:
    """Check one instance and read its parameters."""
    if fault.mode_id != LATENCY_MODE_ID:
        raise TransportFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a latency path takes "
            f"{LATENCY_MODE_ID!r} and no other"
        )
    params = dict(fault.params)
    unknown = sorted(set(params) - _LATENCY_PARAMS)
    missing = sorted(_LATENCY_NEEDED - set(params))
    if unknown or missing:
        raise TransportFaultError(
            f"{fault.instance_id} takes the parameters median_multiplier and "
            f"sigma_log_delta, and may give duty_cycle and ramp_h; missing {missing}, "
            f"not known {unknown}"
        )
    median_multiplier = _real(fault, "median_multiplier", params["median_multiplier"])
    sigma_log_delta = _real(fault, "sigma_log_delta", params["sigma_log_delta"])
    duty_cycle = _real(fault, "duty_cycle", params.get("duty_cycle", 1.0))
    ramp_h = _real(fault, "ramp_h", params.get("ramp_h", 0.0))
    if median_multiplier < 1.0:
        raise TransportFaultError(
            f"{fault.instance_id} has a median_multiplier of {median_multiplier:g}; the "
            "fault inflates latency, so it is at least 1"
        )
    if sigma_log_delta < 0.0:
        raise TransportFaultError(
            f"{fault.instance_id} has a sigma_log_delta of {sigma_log_delta:g}; the fault "
            "makes the tail heavier, so it is at least 0"
        )
    if median_multiplier == 1.0 and sigma_log_delta == 0.0:
        raise TransportFaultError(
            f"{fault.instance_id} has a median_multiplier of 1 and a sigma_log_delta of 0, "
            "which changes no latency"
        )
    if not 0.0 < duty_cycle <= 1.0:
        raise TransportFaultError(
            f"{fault.instance_id} has a duty_cycle of {duty_cycle:g}; it is a share above 0 "
            "and at most 1"
        )
    if ramp_h < 0.0:
        raise TransportFaultError(
            f"{fault.instance_id} has a ramp_h of {ramp_h:g}; a ramp takes 0 hours or more"
        )
    return _Inflation(fault, median_multiplier, sigma_log_delta, duty_cycle, ramp_h * _HOUR_S)


# The detectors of the latency fault.


@dataclass(frozen=True, slots=True)
class LatencyAlarm:
    """The latency percentile of one edge node went over the limit of its monitor."""

    #: Sim time of the arrival that took the percentile over the limit, seconds.
    at_s: float
    group_id: str
    edge_node_id: str
    #: The percentile of the window, seconds.
    percentile_s: float
    #: The share of the window that arrived within the limit.
    within: float
    #: How many arrivals the window holds.
    window: int
    quantile: float
    limit_s: float
    #: Sim time of the oldest arrival of the window, seconds.
    since_s: float


@dataclass(frozen=True, slots=True)
class LatencyObservation:
    """What a monitor made of one arrival."""

    #: Place of the arrival among those observed from its edge node, from zero.
    arrival: int
    at_s: float
    group_id: str
    edge_node_id: str
    #: The instant of the arrival less the source timestamp, seconds.
    latency_s: float
    #: The percentile of the latencies the window holds, this one among them.
    #: The point the percentile monitor plots.
    percentile_s: float
    #: The share of those latencies at or under the limit. The point the
    #: latency SLO chart plots.
    within: float
    #: The alarm this arrival raised. None for an arrival that raised none.
    alarm: LatencyAlarm | None


@dataclass(frozen=True, slots=True)
class LatencyCounts:
    """What a monitor has counted for one edge node."""

    arrivals: int
    #: Arrivals whose own latency was over the limit.
    over_limit: int
    alarms: int
    in_alarm: bool


class _Timed:
    __slots__ = ("alarms", "arrivals", "in_alarm", "ordered", "over_limit", "times", "window")

    def __init__(self, window: int) -> None:
        self.arrivals = 0
        self.over_limit = 0
        self.alarms = 0
        self.in_alarm = False
        #: The latencies of the window in the order they arrived.
        self.window: deque[float] = deque(maxlen=window)
        #: The same latencies, least first.
        self.ordered: list[float] = []
        #: The instants of the arrivals of the window.
        self.times: deque[float] = deque(maxlen=window)


def nearest_rank(quantile: float, count: int) -> int:
    """The nearest rank of a quantile among `count` values.

    It is the least `r` for which `r / count` is at least `quantile`, by the
    division the share within the limit is found with, so the percentile and
    that share never disagree about an alarm.
    """
    rank = max(1, math.ceil(quantile * count))
    while rank > 1 and (rank - 1) / count >= quantile:
        rank -= 1
    while rank / count < quantile:
        rank += 1
    return rank


class LatencyMonitor:
    """The two detectors C.4 names for F-NET-LATENCY, on the arrivals of one listener.

    The monitor reads what a listener has: the topic and the source timestamp
    of each message, and the instant it arrives. It reads no answer key. The
    latency of an arrival is that instant less the source timestamp. A source
    timestamp is a whole number of milliseconds, so the latency is exact to
    the millisecond the edge node stamped.

    For each edge node the monitor keeps the last `window` latencies and
    reads them two ways. The percentile monitor reads their `quantile` by
    nearest rank: the least of them that a share `quantile` of the window is
    at or under, so a `quantile` of 0.99 gives the 99th percentile. The
    latency SLO chart reads the share of them at or under `limit_s`. Both
    hold the window to one objective: a share `quantile` of the arrivals have
    a latency of at most `limit_s`. The percentile is over the limit exactly
    when the share within the limit is below `quantile`, so the two raise one
    alarm.

    Once a window is full, an alarm is raised when the percentile goes over
    `limit_s`, and no other is raised until the percentile is back at or
    under it. C.4 names the two detectors and gives no window, no percentile,
    and no limit, so the caller gives all three.

    `epoch_ms` is the wall clock time of sim time zero, in milliseconds, as
    the edge node has it. A source timestamp after the arrival gives a
    latency below zero, which the monitor keeps as it reads.

    The edge node and the listener are taken to read one clock, as they do
    in the simulator. That is an ASSUMPTION of this class: a source clock
    that is off moves every latency by the offset.
    """

    def __init__(self, *, window: int, quantile: float, limit_s: float, epoch_ms: int = 0) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise TransportFaultError(
                f"a latency monitor has a window of 1 arrival or more, and got {window!r}"
            )
        if (
            isinstance(quantile, bool)
            or not isinstance(quantile, int | float)
            or not 0.0 < quantile <= 1.0
        ):
            raise TransportFaultError(
                f"a latency monitor reads a quantile above 0 and at most 1, and got {quantile!r}"
            )
        if (
            isinstance(limit_s, bool)
            or not isinstance(limit_s, int | float)
            or not math.isfinite(limit_s)
            or limit_s <= 0.0
        ):
            raise TransportFaultError(
                f"a latency monitor has a finite limit above 0 seconds, and got {limit_s!r}"
            )
        if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, int):
            raise TransportFaultError(
                f"an epoch is a whole number of milliseconds, and got {epoch_ms!r}"
            )
        self._window = window
        self._quantile = float(quantile)
        self._limit_s = float(limit_s)
        self._epoch_ms = epoch_ms
        self._full_rank = nearest_rank(self._quantile, window)
        self._nodes: dict[tuple[str, str], _Timed] = {}
        self._last_s: float | None = None

    @property
    def window(self) -> int:
        return self._window

    @property
    def quantile(self) -> float:
        return self._quantile

    @property
    def limit_s(self) -> float:
        return self._limit_s

    def observe(self, at_s: float, message: Message) -> LatencyObservation | None:
        """Take one arrival, and say what it shows.

        None for a message that is not judged: a STATE message or a command,
        which no edge node sends, and an NDEATH, which a server may publish
        on a node's behalf long after the node composed it.
        """
        if not math.isfinite(at_s):
            raise TransportFaultError(f"an arrival is at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"an arrival at {at_s:g} s follows one at {self._last_s:g} s; a monitor takes "
                "its arrivals in time order"
            )
        self._last_s = at_s
        kind = message.message_type
        if kind in (MessageType.STATE, MessageType.NCMD, MessageType.DCMD):
            return None
        parts = message.topic.split("/")
        if len(parts) < 4:
            raise TransportFaultError(f"{message.topic!r} is not the topic of a {kind}")
        if kind is MessageType.NDEATH:
            return None
        key = (parts[1], parts[3])
        node = self._nodes.setdefault(key, _Timed(self._window))

        latency_s = at_s - (message.payload.timestamp - self._epoch_ms) / 1_000
        if len(node.window) == self._window:
            del node.ordered[bisect_left(node.ordered, node.window[0])]
        node.window.append(latency_s)
        node.times.append(at_s)
        insort(node.ordered, latency_s)
        held = len(node.ordered)
        rank = self._full_rank if held == self._window else nearest_rank(self._quantile, held)
        percentile_s = node.ordered[rank - 1]
        within = bisect_right(node.ordered, self._limit_s) / held
        arrival = node.arrivals
        node.arrivals += 1
        node.over_limit += latency_s > self._limit_s
        return LatencyObservation(
            arrival=arrival,
            at_s=at_s,
            group_id=key[0],
            edge_node_id=key[1],
            latency_s=latency_s,
            percentile_s=percentile_s,
            within=within,
            alarm=self._alarm(node, key, at_s, percentile_s, within),
        )

    def counts(self, group_id: str, edge_node_id: str) -> LatencyCounts:
        """What the monitor has counted for one edge node, all zero for one it has not heard."""
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            return LatencyCounts(0, 0, 0, False)
        return LatencyCounts(node.arrivals, node.over_limit, node.alarms, node.in_alarm)

    def _alarm(
        self, node: _Timed, key: tuple[str, str], at_s: float, percentile_s: float, within: float
    ) -> LatencyAlarm | None:
        if len(node.window) < self._window:
            return None
        if percentile_s <= self._limit_s:
            node.in_alarm = False
            return None
        if node.in_alarm:
            return None
        node.in_alarm = True
        node.alarms += 1
        return LatencyAlarm(
            at_s,
            key[0],
            key[1],
            percentile_s,
            within,
            self._window,
            self._quantile,
            self._limit_s,
            node.times[0],
        )
