"""The path a message takes from an edge node to whoever hears it, and its reorder fault.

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

Not here: F-NET-REDELIVER, which acts on QoS 1 traffic and needs a consumer
that removes duplicates. F-NET-LATENCY, F-NET-BROKER and F-NET-BUFOVERFLOW.
A transport fault in the fault schedule file, whose modes are the channel
modes of a catalog entry. A path that keeps the order of one topic while it
changes the order between topics.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.sparkplug import SEQUENCE_MODULUS, Message, MessageType

__all__ = [
    "DeliveredMessage",
    "REORDER_FAULT_ID",
    "REORDER_MODE_ID",
    "ReorderAlarm",
    "ReorderBasis",
    "ReorderCounts",
    "ReorderMonitor",
    "ReorderObservation",
    "ReorderPath",
    "TransportFaultError",
]

#: The fault class of variability-and-faults.md C.4.
REORDER_FAULT_ID = "F-NET-REORDER"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
REORDER_MODE_ID = "out_of_order_delivery"

_PARAMS = frozenset({"reorder_p", "max_displacement"})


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
    #: Sim time of the arrival, seconds: the instant of the send that
    #: released the message, or of the flush.
    arrived_s: float
    #: The message that was sent, unchanged.
    message: Message
    #: The fault instance that held the message. None for one that was not held.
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
        return ReorderAlarm(at_s, key[0], key[1], rate, self._window, self._basis)
