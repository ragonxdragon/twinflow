"""The namespace mirror a site gateway publishes, and a reader that counts each record once.

WP-P3-04, docs/design/iot-fleet.md 4.2 and 5.4. Sparkplug B is the wire
format of the fleet, and a client that does not speak it can read nothing.
The mirror is the same state as plain JSON, one retained topic for each
metric of each device, on the six-level path of ARCHITECTURE.md section 5.

A `MirrorPublisher` is the site gateway of 4.2, the default publisher. It
stands on a `HostAppSession`: `take` hands the session one Sparkplug message
and returns the commands the session answers with and the mirror records to
publish. The records are read from what the host then holds, so the mirror
cannot say something the host does not hold. A record is published when the
value, the unit, the quality, or the device time of a metric changed.

A device that dies takes its values with it. After a DDEATH, or an NDEATH of
its edge node, each topic of the device gets a record with a null value and
the quality `bad`. The same record goes to a topic no birth declares any
longer: an NBIRTH forgets the devices of the birth before it, so a routine
rebirth marks each device `bad` until a message gives it a value again. A
DBIRTH of an `EdgeNodeSession` carries none, so that message is a DDATA.

A `MirrorReader` is a subscriber. The mirror goes out at QoS 1, which is at
least once: a server may deliver a record again. MQTT 5.0 has a receiver
treat a repeat of an acknowledged packet identifier as a new message, so
neither the packet identifier nor the DUP flag says whether a record was
seen. The reader does not ask for either. A record is named by its topic,
its `ingest_ts`, and its `seq`, and `take` says which of three it is:

    fresh       not seen, and the newest of its topic
    late        not seen, and older than one already taken of its topic
    duplicate   already taken

`current` is the newest record of a topic, whatever order the records came in.

Six things here are an ASSUMPTION of this module. `seq` is the count of
records the publisher has put on the topic, from zero, where 4.2 gives an
example and no rule: the Sparkplug `seq` returns to a number every 256
messages and cannot name a record. `ingest_ts` is the clock of the gateway,
so a gateway that starts again counts from zero at a later time and its
records are still new. A tombstone for a dead edge node, where 4.2 names
DDEATH alone. A tombstone for a topic no birth declares. A metric the device
reports as `stale` while it is online keeps its value and says so, and so
does every metric after the host disconnects. And a reader remembers the
last `remember` records of a topic: a repeat of an older one is called late.

Several updates of one metric the host takes in one call, as when a missing
message releases the ones held behind it, make one record, of the last. The
mirror is the current value of a series and not its history.

Not here: a process that runs the gateway against a server. The `root`
prefix of 4.2, since ARCHITECTURE.md section 5 fixes a topic at six levels.
`clock_epoch_id`, which no Sparkplug message of this package carries, so a
record leaves it out. The mirror published at tier 1: the `mirror_records`
of an `EdgeNodeSession` have a time in milliseconds and no `uns_path`, and
do not meet the schema this module writes to.
"""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from twinflow.sensors.host import HostAppSession, HostDeviceState, HostMetricState, HostNodeState
from twinflow.sensors.sparkplug import (
    MIRROR_QOS,
    QUALITY_NAMES,
    Message,
    MirrorRecord,
    Quality,
    SparkplugIds,
    mirror_topic_for,
)

__all__ = [
    "DEFAULT_MIRROR_MEMORY",
    "MIRROR_SCHEMA",
    "MirrorArrival",
    "MirrorCounts",
    "MirrorError",
    "MirrorOutcome",
    "MirrorPublisher",
    "MirrorReader",
    "MirrorStep",
    "decode_mirror",
    "encode_mirror",
]

#: The published schema of a mirror record, as a path below the schemas root.
MIRROR_SCHEMA = "iot/uns_mirror/v1.json"

#: How many records of one topic a reader remembers unless told otherwise. A
#: choice of this module.
DEFAULT_MIRROR_MEMORY = 64

_BAD = QUALITY_NAMES[Quality.BAD]


class MirrorError(ValueError):
    """A mirror record, or a call on the mirror, that is refused."""


# What the gateway publishes.


@dataclass(frozen=True, slots=True)
class MirrorStep:
    """What one Sparkplug message made the gateway do."""

    #: The commands of the host session, to publish to the edge nodes.
    commands: tuple[Message, ...]
    #: The mirror records to publish, in order of topic.
    records: tuple[MirrorRecord, ...]


@dataclass(frozen=True, slots=True)
class _State:
    """What the mirror says of one metric. A change of it makes another record."""

    group_id: str
    edge_node_id: str
    device_id: str
    unit: str | None
    value: bool | int | float | str | None
    quality: str
    #: UTC milliseconds.
    device_ms: int

    @property
    def dead(self) -> bool:
        return self.value is None and self.quality == _BAD


class MirrorPublisher:
    """The mirror of every edge node one host session hears.

    `host` is the session, and the publisher is the one that calls its
    `receive`. `qos` is 0 or 1, and 1 is the row of 5.4. `stale_after_s` is
    how long after its `ingest_ts` a reader may trust a record, and a record
    leaves the field out when it is None.
    """

    def __init__(
        self,
        host: HostAppSession,
        *,
        qos: int = MIRROR_QOS,
        stale_after_s: float | None = None,
    ) -> None:
        if isinstance(qos, bool) or qos not in (0, 1):
            raise MirrorError(f"the mirror is published at QoS 0 or 1, and got {qos!r}")
        if stale_after_s is not None and not _positive(stale_after_s):
            raise MirrorError(
                f"a record goes stale after a finite time above 0 s, and got {stale_after_s!r}"
            )
        self._host = host
        self._qos = qos
        self._stale_after_s = stale_after_s
        #: What was last put on each topic, and its `seq`.
        self._topics: dict[str, tuple[_State, int]] = {}
        self._unmirrored: set[str] = set()

    @property
    def topics(self) -> tuple[str, ...]:
        """Every topic a record was published on, sorted."""
        return tuple(sorted(self._topics))

    @property
    def unmirrored(self) -> tuple[str, ...]:
        """The device metrics that have no mirror, as `group/node/device/metric`, sorted.

        A metric has none when its names do not make a six-level path, or
        when its value is not a number, a truth value, or text.
        """
        return tuple(sorted(self._unmirrored))

    def take(self, message: Message) -> MirrorStep:
        """Hand the host one message, and return its commands and the records they make."""
        commands = self._host.receive(message)
        _, group_id, _, edge_node_id, *_ = message.topic.split("/")
        nodes = tuple(
            node
            for node in self._host.nodes()
            if (node.group_id, node.edge_node_id) == (group_id, edge_node_id)
        )
        return MirrorStep(commands, self._changes(nodes))

    def refresh(self) -> tuple[MirrorRecord, ...]:
        """The records owed for a change no message made.

        Call it after the host session disconnects: every metric it holds is
        stale from that instant, and nothing arrives to say so.
        """
        return self._changes(self._host.nodes())

    def _changes(self, nodes: tuple[HostNodeState, ...]) -> tuple[MirrorRecord, ...]:
        now_ms = self._host.now_ms
        found = {
            topic: state
            for node in nodes
            for device in node.devices
            for topic, state in self._states(node, device)
        }
        owners = {(node.group_id, node.edge_node_id) for node in nodes}
        for topic, (last, _) in self._topics.items():
            owned = (last.group_id, last.edge_node_id) in owners
            if owned and topic not in found and not last.dead:
                found[topic] = _State(
                    last.group_id,
                    last.edge_node_id,
                    last.device_id,
                    last.unit,
                    None,
                    _BAD,
                    now_ms,
                )
        records = []
        for topic in sorted(found):
            state = found[topic]
            seq = 0
            if topic in self._topics:
                last, last_seq = self._topics[topic]
                if last == state:
                    continue
                seq = last_seq + 1
            self._topics[topic] = (state, seq)
            payload: dict[str, Any] = {
                "uns_path": topic,
                "value": state.value,
                "unit": state.unit,
                "quality": state.quality,
                "device_ts": state.device_ms / 1000,
                "ingest_ts": now_ms / 1000,
                "device_id": state.device_id,
                "edge_node_id": state.edge_node_id,
                "seq": seq,
            }
            if self._stale_after_s is not None:
                payload["stale_after_s"] = self._stale_after_s
            records.append(MirrorRecord(topic=topic, payload=payload, qos=self._qos))
        return tuple(records)

    def _states(self, node: HostNodeState, device: HostDeviceState) -> Iterator[tuple[str, _State]]:
        for metric in device.metrics:
            name = "/".join((node.group_id, node.edge_node_id, device.device_id, metric.name))
            if metric.value is not None and not isinstance(metric.value, bool | int | float | str):
                self._unmirrored.add(name)
                continue
            try:
                ids = SparkplugIds(node.group_id, node.edge_node_id, device.device_id)
                topic = mirror_topic_for(ids.to_uns_path(metric.name))
            except ValueError:
                self._unmirrored.add(name)
                continue
            value, quality, device_ms = _reading(device, metric)
            yield (
                topic,
                _State(
                    node.group_id,
                    node.edge_node_id,
                    device.device_id,
                    metric.unit,
                    value,
                    quality,
                    device_ms,
                ),
            )


def _reading(device: HostDeviceState, metric: HostMetricState) -> tuple[Any, str, int]:
    """The value, the quality, and the device time a record of the metric carries."""
    if not device.online:
        at_ms = metric.timestamp if device.offline_at is None else device.offline_at
        return None, _BAD, at_ms
    value = metric.value
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        # JSON has no not-a-number, and a reading with no value is not good.
        return None, _BAD, metric.timestamp
    return value, QUALITY_NAMES[metric.quality], metric.timestamp


def encode_mirror(record: MirrorRecord) -> bytes:
    """The bytes a record is published as: compact JSON with sorted keys, in UTF-8."""
    return json.dumps(
        dict(record.payload), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def decode_mirror(
    topic: str, payload: bytes, *, qos: int = MIRROR_QOS, retain: bool = True
) -> MirrorRecord:
    """The record of one delivery. Bytes that are not a JSON object are refused."""
    try:
        held = json.loads(payload.decode("utf-8"))
    except ValueError as error:
        raise MirrorError(f"the payload on {topic!r} is not JSON: {error}") from None
    if not isinstance(held, dict):
        raise MirrorError(f"the payload on {topic!r} is not a JSON object")
    return MirrorRecord(topic=topic, payload=held, qos=qos, retain=retain)


# What a subscriber makes of it.


class MirrorOutcome(StrEnum):
    """What a reader made of one record."""

    FRESH = "fresh"
    LATE = "late"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class MirrorArrival:
    """One record as a reader took it."""

    #: Place among the arrivals of the reader, from zero.
    arrival: int
    at_s: float
    topic: str
    #: The `ingest_ts` and the `seq` that name the record on its topic.
    ingest_ts: float
    seq: int
    outcome: MirrorOutcome


@dataclass(frozen=True, slots=True)
class MirrorCounts:
    """How many records a reader has taken, by outcome."""

    fresh: int
    late: int
    duplicate: int

    @property
    def arrivals(self) -> int:
        return self.fresh + self.late + self.duplicate


class _Topic:
    __slots__ = ("newest", "order", "payload", "seen")

    def __init__(self) -> None:
        self.newest: tuple[float, int] | None = None
        self.payload: Mapping[str, Any] = {}
        self.seen: set[tuple[float, int]] = set()
        self.order: deque[tuple[float, int]] = deque()


class MirrorReader:
    """A subscriber to the mirror that takes each record once.

    `remember` is how many records of one topic the reader can tell a repeat
    of. Give it at least as many as the server may have in flight to the
    reader on one topic, or a repeat is called late.
    """

    def __init__(self, *, remember: int = DEFAULT_MIRROR_MEMORY) -> None:
        if isinstance(remember, bool) or not isinstance(remember, int) or remember < 1:
            raise MirrorError(f"a reader remembers 1 record or more, and got {remember!r}")
        self._remember = remember
        self._topics: dict[str, _Topic] = {}
        self._counts = dict.fromkeys(MirrorOutcome, 0)
        self._last_s: float | None = None

    @property
    def topics(self) -> tuple[str, ...]:
        """Every topic the reader holds a record of, sorted."""
        return tuple(sorted(self._topics))

    @property
    def counts(self) -> MirrorCounts:
        return MirrorCounts(
            self._counts[MirrorOutcome.FRESH],
            self._counts[MirrorOutcome.LATE],
            self._counts[MirrorOutcome.DUPLICATE],
        )

    def take(self, at_s: float, record: MirrorRecord) -> MirrorArrival:
        """Take one delivery, and say what it is.

        A record that does not name itself, or whose `uns_path` is not the
        topic it came on, is refused and changes nothing.
        """
        if not _finite(at_s) or (self._last_s is not None and at_s < self._last_s):
            raise MirrorError(
                f"a reader takes its records at finite instants in time order, and got {at_s!r} "
                f"after {self._last_s!r}"
            )
        name = _name(record)
        self._last_s = float(at_s)
        topic = self._topics.setdefault(record.topic, _Topic())
        if name in topic.seen:
            outcome = MirrorOutcome.DUPLICATE
        else:
            topic.seen.add(name)
            topic.order.append(name)
            if len(topic.order) > self._remember:
                topic.seen.discard(topic.order.popleft())
            if topic.newest is None or name > topic.newest:
                outcome = MirrorOutcome.FRESH
                topic.newest = name
                topic.payload = dict(record.payload)
            else:
                outcome = MirrorOutcome.LATE
        arrival = MirrorArrival(
            self.counts.arrivals, self._last_s, record.topic, name[0], name[1], outcome
        )
        self._counts[outcome] += 1
        return arrival

    def current(self, topic: str) -> dict[str, Any]:
        """The payload of the newest record of a topic."""
        held = self._topics.get(topic)
        if held is None:
            raise KeyError(f"the reader has taken no record on {topic!r}")
        return dict(held.payload)

    def stale(self, now_ts: float) -> tuple[str, ...]:
        """The topics whose newest record is past its `stale_after_s`, sorted.

        `now_ts` is UTC seconds, as `ingest_ts` is. The clock of the gateway
        is the one read, since the clock of a device drifts. A record with
        no `stale_after_s` is never past it.
        """
        if not _finite(now_ts):
            raise MirrorError(f"a record is stale at a finite instant, and got {now_ts!r}")
        past = []
        for topic in sorted(self._topics):
            payload = self._topics[topic].payload
            limit = payload.get("stale_after_s")
            if limit is not None and now_ts - payload["ingest_ts"] > limit:
                past.append(topic)
        return tuple(past)


def _finite(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _positive(value: Any) -> bool:
    return _finite(value) and value > 0


def _name(record: MirrorRecord) -> tuple[float, int]:
    """The `ingest_ts` and the `seq` of a record, checked."""
    payload = record.payload
    if payload.get("uns_path") != record.topic:
        raise MirrorError(
            f"a record on {record.topic!r} has the uns_path {payload.get('uns_path')!r}"
        )
    ingest_ts, seq = payload.get("ingest_ts"), payload.get("seq")
    if not isinstance(ingest_ts, int | float) or not _finite(ingest_ts):
        raise MirrorError(f"a record on {record.topic!r} has the ingest_ts {ingest_ts!r}")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise MirrorError(f"a record on {record.topic!r} has the seq {seq!r}")
    limit = payload.get("stale_after_s")
    if limit is not None and not _positive(limit):
        raise MirrorError(f"a record on {record.topic!r} has the stale_after_s {limit!r}")
    return float(ingest_ts), seq
