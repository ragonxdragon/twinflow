"""The QoS 1 path from a server to one subscriber of the mirror, and its redelivery fault.

WP-P3-04, docs/design/iot-fleet.md 5.12 and docs/design/variability-and-faults.md
C.4. The fault mapping table of 5.12 lists `mqtt_redelivery` as the mode of
fault class F-NET-REDELIVER. C.4 has it start at a reconnect, gives it the
one parameter `redeliver_fraction`, and has its answer key hold the instance
and the ids of the redelivered messages.

A `RedeliveryPath` carries `MirrorRecord` values to one subscriber. Each
record of QoS 1 gets a packet identifier and arrives with the DUP flag
clear. A fault instance is one reconnect, at its `onset_s`. At that instant
the server sends again each of the last `in_flight` records of QoS 1 with
probability `redeliver_fraction`, in the order it first sent them, with the
packet identifier each had and the DUP flag set. A record of QoS 0 has no
packet identifier and is never sent again.

`send` and `advance` return what arrives, and a reconnect that has come due
goes first. The path repeats records and changes nothing else: a delivery
carries the very record that was sent, so a fault label has no way onto the
wire (R7). `ground_truth` is the answer key, one row for each repeat.

Every draw comes from the stream `fault_stream("F-NET-REDELIVER",
instance_id)` names, one draw for each record in flight at the reconnect
(R6). A path with no fault takes none.

Three things here are an ASSUMPTION of this module. The records the server
may repeat are the last `in_flight`: the server does not know which of them
the subscriber took, and C.4 gives no count, so the caller gives one. Every
record arrived once before the reconnect, so each repeat is a duplicate. And
an instance has no `clear_s`, since a reconnect is an instant.

A `DuplicateMonitor` is the other side: the duplicate-id counter C.4 names.
It reads what a `MirrorReader` made of each record, and no packet identifier,
no DUP flag, and no answer key.

Not here: the idempotency assertion C.4 names for the historian writer. A
record that is lost and arrives for the first time as a repeat, though a
`MirrorReader` takes one as new. The mode in a fault schedule file and in
the node fault modes: it acts on a subscriber of a site and not on an edge
node. The behavior of a live server, which VG-VAR-09 is about.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.sparkplug import MirrorRecord
from twinflow.sensors.uns_mirror import MirrorArrival, MirrorOutcome

__all__ = [
    "MAX_PACKET_ID",
    "REDELIVER_FAULT_ID",
    "REDELIVER_MODE_ID",
    "DuplicateAlarm",
    "DuplicateMonitor",
    "MirrorDelivery",
    "RedeliveryError",
    "RedeliveryPath",
]

#: The fault class of variability-and-faults.md C.4.
REDELIVER_FAULT_ID = "F-NET-REDELIVER"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
REDELIVER_MODE_ID = "mqtt_redelivery"
#: A packet identifier is two bytes and never 0.
MAX_PACKET_ID = 65_535


class RedeliveryError(ValueError):
    """A redelivery fault, or a call on the path or the monitor, that is refused."""


@dataclass(frozen=True, slots=True)
class MirrorDelivery:
    """One record as it arrives at the subscriber."""

    #: Place in the order the records were sent, from zero. A repeat keeps it.
    position: int
    #: Place in the order of arrival, from zero.
    arrival: int
    at_s: float
    #: None for a record of QoS 0.
    packet_id: int | None
    #: The DUP flag: whether the server sent the record before.
    dup: bool
    record: MirrorRecord
    #: The fault instance that repeated the record, or None.
    instance_id: str | None


@dataclass(frozen=True, slots=True)
class _Reconnect:
    instance: FaultInstance
    fraction: float


class RedeliveryPath:
    """The delivery path of one subscriber under its redelivery faults.

    `faults` are F-NET-REDELIVER instances. Each has the mode id
    `mqtt_redelivery`, no `clear_s`, and the parameter `redeliver_fraction`,
    a probability above 0 and at most 1. Two at one instant are refused.
    `in_flight` is how many records of QoS 1 the server holds as not yet
    acknowledged. `streams` returns the generator of a named stream.
    """

    def __init__(
        self,
        faults: Sequence[FaultInstance] = (),
        streams: Callable[[str], Any] | None = None,
        *,
        in_flight: int,
    ) -> None:
        if (
            isinstance(in_flight, bool)
            or not isinstance(in_flight, int)
            or not 1 <= in_flight <= MAX_PACKET_ID
        ):
            raise RedeliveryError(
                f"a server has 1 to {MAX_PACKET_ID} records in flight, and got {in_flight!r}"
            )
        reconnects = sorted(
            (_reconnect(fault) for fault in faults),
            key=lambda one: (one.instance.onset_s, one.instance.instance_id),
        )
        ids = [one.instance.instance_id for one in reconnects]
        if len(set(ids)) != len(ids):
            raise RedeliveryError(f"two faults of the path have one instance id, in {ids}")
        for first, second in zip(reconnects, reconnects[1:], strict=False):
            if first.instance.onset_s == second.instance.onset_s:
                raise RedeliveryError(
                    f"{first.instance.instance_id} and {second.instance.instance_id} are the "
                    f"same reconnect, at {first.instance.onset_s:g} s"
                )
        if reconnects and streams is None:
            raise RedeliveryError(
                "a path with a redelivery fault draws, and was given no streams to draw from"
            )
        self._all = tuple(one.instance for one in reconnects)
        self._due = deque(reconnects)
        self._streams = streams
        self._in_flight: deque[MirrorDelivery] = deque(maxlen=in_flight)
        self._truth: list[MirrorDelivery] = []
        self._last_s: float | None = None
        self._packets = 0
        #: How many records the path was handed.
        self.sent = 0
        #: How many deliveries the subscriber has had.
        self.delivered = 0
        #: How many of them were repeats.
        self.redelivered = 0

    @property
    def faults(self) -> tuple[FaultInstance, ...]:
        """The instances of the path, in order of onset."""
        return self._all

    def send(self, at_s: float, record: MirrorRecord) -> tuple[MirrorDelivery, ...]:
        """Hand the path the next record, and return what arrives, in order."""
        if record.qos not in (0, 1):
            raise RedeliveryError(f"the path carries QoS 0 and 1, and got {record.qos!r}")
        arrivals = list(self.advance(at_s))
        packet_id = None
        if record.qos == 1:
            packet_id = self._packets % MAX_PACKET_ID + 1
            self._packets += 1
        delivery = self._arrive(self.sent, at_s, packet_id, False, record, None)
        self.sent += 1
        if packet_id is not None:
            self._in_flight.append(delivery)
        arrivals.append(delivery)
        return tuple(arrivals)

    def advance(self, at_s: float) -> tuple[MirrorDelivery, ...]:
        """What arrives by `at_s` with nothing more sent: the repeats of each reconnect."""
        if isinstance(at_s, bool) or not isinstance(at_s, int | float) or not math.isfinite(at_s):
            raise RedeliveryError(f"the path moves to a finite instant, and got {at_s!r}")
        if self._last_s is not None and at_s < self._last_s:
            raise RedeliveryError(
                f"a call at {at_s:g} s follows one at {self._last_s:g} s; the path takes its "
                "records in time order"
            )
        self._last_s = float(at_s)
        arrivals: list[MirrorDelivery] = []
        while self._due and self._due[0].instance.onset_s <= at_s:
            arrivals.extend(self._reconnected(self._due.popleft()))
        return tuple(arrivals)

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """The answer key of the path: one row for each repeat, in order of arrival.

        A row names the fault class, the mode, and the instance, and names
        the record by its topic, its `ingest_ts`, and its `seq`.
        """
        return tuple(
            {
                "fault_id": REDELIVER_FAULT_ID,
                "mode_id": REDELIVER_MODE_ID,
                "instance_id": repeat.instance_id,
                "position": repeat.position,
                "arrival": repeat.arrival,
                "at_s": repeat.at_s,
                "packet_id": repeat.packet_id,
                "topic": repeat.record.topic,
                "ingest_ts": repeat.record.payload.get("ingest_ts"),
                "seq": repeat.record.payload.get("seq"),
            }
            for repeat in self._truth
        )

    def _reconnected(self, reconnect: _Reconnect) -> list[MirrorDelivery]:
        if self._streams is None:  # pragma: no cover - refused at construction
            raise RedeliveryError("the path was given no streams to draw from")
        instance = reconnect.instance
        rng = self._streams(fault_stream(REDELIVER_FAULT_ID, instance.instance_id))
        repeats = []
        for first in self._in_flight:
            if not float(rng.random()) < reconnect.fraction:
                continue
            repeat = self._arrive(
                first.position,
                instance.onset_s,
                first.packet_id,
                True,
                first.record,
                instance.instance_id,
            )
            self.redelivered += 1
            self._truth.append(repeat)
            repeats.append(repeat)
        return repeats

    def _arrive(
        self,
        position: int,
        at_s: float,
        packet_id: int | None,
        dup: bool,
        record: MirrorRecord,
        instance_id: str | None,
    ) -> MirrorDelivery:
        delivery = MirrorDelivery(
            position, self.delivered, float(at_s), packet_id, dup, record, instance_id
        )
        self.delivered += 1
        return delivery


def _reconnect(fault: FaultInstance) -> _Reconnect:
    """Check one instance and read its parameter."""
    if fault.mode_id != REDELIVER_MODE_ID:
        raise RedeliveryError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a redelivery path takes "
            f"{REDELIVER_MODE_ID!r} and no other"
        )
    if fault.clear_s is not None:
        raise RedeliveryError(
            f"{fault.instance_id} clears at {fault.clear_s:g} s; a reconnect is an instant and "
            "has no clear_s"
        )
    params = dict(fault.params)
    if set(params) != {"redeliver_fraction"}:
        raise RedeliveryError(
            f"{fault.instance_id} takes the parameter redeliver_fraction and no other, and got "
            f"{sorted(params)}"
        )
    fraction = params["redeliver_fraction"]
    if not _share(fraction):
        raise RedeliveryError(
            f"{fault.instance_id} has a redeliver_fraction of {fraction!r}; it is a "
            "probability above 0 and at most 1"
        )
    return _Reconnect(fault, float(fraction))


def _share(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and 0.0 < value <= 1.0


# What a subscriber can tell from the records alone.


@dataclass(frozen=True, slots=True)
class DuplicateAlarm:
    """The share of duplicates reached the limit of the monitor."""

    at_s: float
    rate: float
    window: int
    #: The instant of the oldest arrival in the window, seconds.
    since_s: float


class DuplicateMonitor:
    """The duplicate-id counter C.4 names for F-NET-REDELIVER, on the arrivals of one reader.

    The rate is the share of the last `window` arrivals that were
    duplicates. Once a window is full, an alarm is raised when the rate
    reaches `alarm_rate`, and no other until it has fallen below. C.4 gives
    the counter no window and no limit, so the caller gives both.
    """

    def __init__(self, *, window: int, alarm_rate: float) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise RedeliveryError(
                f"a duplicate monitor has a window of 1 arrival or more, and got {window!r}"
            )
        if not _share(alarm_rate):
            raise RedeliveryError(
                "a duplicate monitor alarms at a share above 0 and at most 1, and got "
                f"{alarm_rate!r}"
            )
        self._window: deque[tuple[float, bool]] = deque(maxlen=window)
        self._size = window
        self._alarm_rate = float(alarm_rate)
        self._in_alarm = False
        #: How many arrivals the monitor was shown.
        self.arrivals = 0
        #: How many of them were duplicates.
        self.duplicates = 0

    def observe(self, arrival: MirrorArrival) -> DuplicateAlarm | None:
        """Take what the reader made of one record, and return the alarm it raises."""
        if self._window and arrival.at_s < self._window[-1][0]:
            raise RedeliveryError(
                f"an arrival at {arrival.at_s:g} s follows one at {self._window[-1][0]:g} s; a "
                "monitor takes its arrivals in time order"
            )
        duplicate = arrival.outcome is MirrorOutcome.DUPLICATE
        self.arrivals += 1
        self.duplicates += duplicate
        self._window.append((arrival.at_s, duplicate))
        if len(self._window) < self._size:
            return None
        rate = sum(held for _, held in self._window) / self._size
        if rate < self._alarm_rate:
            self._in_alarm = False
            return None
        if self._in_alarm:
            return None
        self._in_alarm = True
        return DuplicateAlarm(arrival.at_s, rate, self._size, self._window[0][0])
