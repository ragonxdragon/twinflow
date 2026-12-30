"""QoS 1 redelivery of the mirror, and the reader that takes each record once.

WP-P3-04, docs/design/iot-fleet.md 5.4 and 5.12, and
docs/design/variability-and-faults.md C.4. The fault mapping table of 5.12
lists `mqtt_redelivery` as the mode of fault class F-NET-REDELIVER, and C.4
gives the class one parameter, `redeliver_fraction`, a step at a reconnect,
and an answer key of the instance plus the ids of the redelivered messages.

QoS 1 is at least once. A sender keeps a PUBLISH until its PUBACK comes back,
and when the connection goes first it cannot know whether the PUBLISH or the
PUBACK was lost. After the reconnect it sends the PUBLISH again, with the DUP
flag set and the packet identifier it had, and a receiver that had already
taken the first copy is handed the message twice.

The mirror is the QoS 1 traffic of this package. An edge node publishes every
birth and data message at QoS 0, which the Sparkplug specification fixes, and
it opens a clean session, which leaves a server nothing to send again. So a
`RedeliveryPath` stands between the site gateway and a subscriber of the
mirror, and takes the records of `NamespaceMirror`.

`send` delivers a record as it is published. `reconnect` is the instant the
publisher is back on a session the server kept, and returns what is sent
again: nothing while no fault acts, and the last `redeliver_fraction` of the
messages in flight while one does. They go in the order they were first sent,
which MQTT-4.6.0-1 asks of a sender. The last ones, because MQTT-4.6.0-2 has
a receiver acknowledge in the order it received, so the messages with no
PUBACK are always the end of what is in flight. A retained topic therefore
ends a reconnect holding the record it held before it.

A `MirrorReader` is the other side: the duplicate-id counter C.4 names, and
the consumer that removes duplicates. It keeps the last `window` records it
took and refuses one it holds, by topic and payload. It reads neither the
packet identifier nor the DUP flag to decide. An identifier is used again
once it is acknowledged, and MQTT-4.3.2-5 has a receiver take a repeat of it
as a new message. A flag says that the sender tried before and not that the
first try arrived. A record is its own identity: it carries the instant the
gateway made it and the `seq` it came in under.

The rule ids are those of the MQTT 5.0 standard, B.13 ref 8 of
variability-and-faults.md. The text of MQTT-4.3.2-1 to MQTT-4.3.2-5,
MQTT-4.4.0-1, MQTT-4.6.0-1, and MQTT-4.6.0-2 was read in the MQTT 5.0
conformance document Solace publishes, retrieved 2026-12-30, and not in the
standard itself.

Three things here are an ASSUMPTION of this module. C.4 does not say what the
fraction is of: it is of the messages in flight at the reconnect, and a part
of a message counts as a whole one. What is in flight is the last
`max_inflight` messages sent since the reconnect before, since nothing here
gives a PUBACK a travel time. And every first copy arrives, so a redelivery
is always a repeat. A message whose first copy was lost is not modeled.

Not here: a broker, which hands a message on to each subscriber under an
identifier and a DUP flag of its own. The fault in a fault schedule file: the
file holds the faults of an edge node, and this one is on the connection of a
gateway. The `transport` block of the design that sets `max_inflight` and the
QoS of the mirror.
"""

from __future__ import annotations

import math
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.faults import FaultInstance
from twinflow.sensors.sparkplug import MirrorRecord
from twinflow.sensors.transport import TransportFaultError

__all__ = [
    "MAX_INFLIGHT",
    "MAX_PACKET_ID",
    "MirrorDelivery",
    "MirrorReader",
    "MirrorReaderCounts",
    "REDELIVER_FAULT_ID",
    "REDELIVER_MODE_ID",
    "RedeliveryPath",
]

#: The fault class of variability-and-faults.md C.4.
REDELIVER_FAULT_ID = "F-NET-REDELIVER"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
REDELIVER_MODE_ID = "mqtt_redelivery"
#: How many QoS 1 messages may be unacknowledged at once: `max_inflight` of
#: the `transport.broker` block of iot-fleet.md 6.3.
MAX_INFLIGHT = 64
#: An MQTT packet identifier is two bytes and never zero.
MAX_PACKET_ID = 65_535


@dataclass(frozen=True, slots=True)
class MirrorDelivery:
    """One copy of one mirror record as it arrives."""

    #: Place of the record in the order it was first sent, from zero.
    position: int
    #: Place of this copy in the order copies arrived, from zero.
    arrival: int
    #: Sim time the record was first sent, seconds.
    sent_s: float
    #: Sim time this copy arrived, seconds.
    arrived_s: float
    #: The record that was sent, unchanged.
    record: MirrorRecord
    #: The MQTT packet identifier. None at QoS 0, which has none.
    packet_id: int | None
    #: The DUP flag: whether the sender sent it before.
    dup: bool
    #: The fault instance that had it sent again, or None for a first copy.
    instance_id: str | None


class RedeliveryPath:
    """The QoS 1 connection a gateway publishes the mirror on, under its redelivery faults.

    `faults` are the F-NET-REDELIVER instances of the connection. Each has the
    mode id `mqtt_redelivery` and the parameter `redeliver_fraction`, above 0
    and at most 1. Two instances whose windows overlap are refused.
    `max_inflight` is how many messages may be in flight at once.

    The path takes no draw, so a run with a fault leaves every stream as it
    was (R6 of variability-and-faults.md C.1).
    """

    def __init__(
        self, faults: Sequence[FaultInstance] = (), *, max_inflight: int = MAX_INFLIGHT
    ) -> None:
        if (
            isinstance(max_inflight, bool)
            or not isinstance(max_inflight, int)
            or not 1 <= max_inflight <= MAX_PACKET_ID
        ):
            raise TransportFaultError(
                f"max_inflight is a whole number from 1 to {MAX_PACKET_ID}, and got "
                f"{max_inflight!r}"
            )
        ordered = sorted(faults, key=lambda fault: (fault.onset_s, fault.instance_id))
        self._fractions = {fault.instance_id: _fraction(fault) for fault in ordered}
        if len(self._fractions) != len(ordered):
            raise TransportFaultError("two faults of the path have one instance id")
        for earlier, later in zip(ordered, ordered[1:], strict=False):
            if earlier.clear_s is None or later.onset_s < earlier.clear_s:
                raise TransportFaultError(
                    f"{earlier.instance_id} and {later.instance_id} act at the same time; one "
                    "redelivery fault acts on a connection at a time"
                )
        self._faults = tuple(ordered)
        self._inflight: deque[MirrorDelivery] = deque(maxlen=max_inflight)
        self._last_packet_id = 0
        self._truth: list[MirrorDelivery] = []
        self._last_s: float | None = None
        #: How many records the path was handed.
        self.sent = 0
        #: How many copies have arrived.
        self.delivered = 0
        #: How many of them were sent again after a reconnect.
        self.redelivered = 0

    @property
    def faults(self) -> tuple[FaultInstance, ...]:
        """The instances of the path, in order of onset."""
        return self._faults

    @property
    def inflight(self) -> int:
        """How many messages a reconnect now could send again."""
        return len(self._inflight)

    def send(self, at_s: float, record: MirrorRecord) -> MirrorDelivery:
        """Publish one record, and return it as it arrives.

        A record at QoS 0 has no packet identifier and is never sent again.
        """
        self._advance(at_s, "a record is sent")
        packet_id = None
        if record.qos > 0:
            packet_id = self._last_packet_id % MAX_PACKET_ID + 1
            self._last_packet_id = packet_id
        delivery = MirrorDelivery(
            self.sent, self.delivered, at_s, at_s, record, packet_id, False, None
        )
        self.sent += 1
        self.delivered += 1
        if packet_id is not None:
            self._inflight.append(delivery)
        return delivery

    def reconnect(self, at_s: float) -> tuple[MirrorDelivery, ...]:
        """Lose the connection and be back at `at_s`, and return what is sent again.

        What is not sent again was acknowledged, and is in flight no more. What
        is sent again is in flight until it is, so a second reconnect may send
        it a third time.
        """
        self._advance(at_s, "a reconnect is")
        fault = next((fault for fault in self._faults if fault.active(at_s)), None)
        if fault is None:
            self._inflight.clear()
            return ()
        # The tolerance keeps 0.28 of 25 at 7, where the product is a hair above it.
        count = math.ceil(self._fractions[fault.instance_id] * len(self._inflight) - 1e-9)
        while len(self._inflight) > count:
            self._inflight.popleft()
        copies = []
        for first in self._inflight:
            copies.append(
                MirrorDelivery(
                    first.position,
                    self.delivered,
                    first.sent_s,
                    at_s,
                    first.record,
                    first.packet_id,
                    True,
                    fault.instance_id,
                )
            )
            self.delivered += 1
            self.redelivered += 1
        self._truth.extend(copies)
        return tuple(copies)

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """The answer key of the path: one record a copy that was sent again.

        A record names the fault class, the mode, and the instance, and
        identifies the message by its place in the send order, its packet
        identifier, its topic, and its Sparkplug `seq`.
        """
        return tuple(
            {
                "fault_id": REDELIVER_FAULT_ID,
                "mode_id": REDELIVER_MODE_ID,
                "instance_id": copy.instance_id,
                "position": copy.position,
                "arrival": copy.arrival,
                "sent_s": copy.sent_s,
                "arrived_s": copy.arrived_s,
                "packet_id": copy.packet_id,
                "topic": copy.record.topic,
                "seq": copy.record.payload["seq"],
            }
            for copy in self._truth
        )

    def _advance(self, at_s: float, what: str) -> None:
        if not math.isfinite(at_s):
            raise TransportFaultError(f"{what} at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"{what} at {at_s:g} s, after {self._last_s:g} s; a path takes its calls in "
                "time order"
            )
        self._last_s = at_s


def _fraction(fault: FaultInstance) -> float:
    """Check one instance and read its parameter."""
    if fault.mode_id != REDELIVER_MODE_ID:
        raise TransportFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a redelivery path takes "
            f"{REDELIVER_MODE_ID!r} and no other"
        )
    params = dict(fault.params)
    if set(params) != {"redeliver_fraction"}:
        raise TransportFaultError(
            f"{fault.instance_id} takes the parameter redeliver_fraction and no other, and has "
            f"{sorted(params)}"
        )
    fraction = params["redeliver_fraction"]
    if (
        isinstance(fraction, bool)
        or not isinstance(fraction, int | float)
        or not 0.0 < fraction <= 1.0
    ):
        raise TransportFaultError(
            f"{fault.instance_id} has a redeliver_fraction of {fraction!r}; it is above 0 and "
            "at most 1"
        )
    return float(fraction)


@dataclass(frozen=True, slots=True)
class MirrorReaderCounts:
    """What a reader has counted."""

    #: Records taken, each once.
    taken: int
    #: Copies refused as a repeat of a record taken. The duplicate-id counter of C.4.
    repeats: int
    #: Copies that came with the DUP flag, taken or refused.
    flagged: int


class MirrorReader:
    """A subscriber of the mirror that takes each record once.

    `window` is how many records it remembers. A publisher sends again only
    what was in flight, so a window of its `max_inflight` or more never takes
    a repeat, and a smaller one may.
    """

    def __init__(self, *, window: int = MAX_INFLIGHT) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ValueError(f"a mirror reader remembers 1 record or more, and got {window!r}")
        self._window = window
        self._seen: OrderedDict[tuple[str, bytes], None] = OrderedDict()
        self._taken = 0
        self._repeats = 0
        self._flagged = 0

    def take(self, topic: str, payload: bytes, *, dup: bool = False) -> bool:
        """Take one arrival, and say whether it is new.

        `dup` is the DUP flag it arrived with. It is counted and decides
        nothing.
        """
        self._flagged += dup
        key = (topic, payload)
        if key in self._seen:
            self._repeats += 1
            return False
        self._seen[key] = None
        if len(self._seen) > self._window:
            self._seen.popitem(last=False)
        self._taken += 1
        return True

    @property
    def counts(self) -> MirrorReaderCounts:
        return MirrorReaderCounts(self._taken, self._repeats, self._flagged)
