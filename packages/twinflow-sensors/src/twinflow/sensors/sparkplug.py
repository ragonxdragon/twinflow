"""Sparkplug B v3.0.0 session state: birth certificates, aliases, and sequence.

Gate VAL-GATE-SPARK-001 owns this module. Its arbiter is the Eclipse Sparkplug
Technology Compatibility Kit, edge-node profile, which is a Java suite this
repository cannot run in a Python unit tier. So this module implements the
session model the specification fixes and leaves the wire encoding to the
vendored payload definition that gate still owes. See API.md for exactly what
is claimed and what is not, because doctrine D-11 rule 1 says this repository
is never a reference for itself and the honest boundary belongs in writing.

The normative statements implemented here are the ones ARCHITECTURE.md section
5.1 and docs/design/iot-fleet.md 5.4 restate from the specification:

- the topic form `spBv1.0/{group_id}/{message_type}/{edge_node_id}/[device_id]`
- NBIRTH carrying every node metric with datatype and alias, and `bdSeq`
- DBIRTH establishing the alias table every later DDATA references
- NDATA and DDATA reporting by exception, by alias, with the NAME EXCLUDED
- NDEATH registered as the MQTT will AT CONNECT, carrying the session `bdSeq`
- DDEATH for a device lost below a live edge node
- `seq` starting at 0 on NBIRTH and wrapping back to zero after 255
- an edge node with a primary host holding its births until that host's STATE
  says it is online, and leaving the server when the STATE says it is offline

Three of those are the ones a reimplementation gets wrong, so each has a test
that states the observation that fails it: the wrap at 255, the exclusion of
the name from an aliased data message, and a metric appearing in DDATA that no
DBIRTH declared.

The Sparkplug addressing of an ISA-95 path lives here rather than beside the
grammar in twinflow.config. The six-level grammar is shared with the historian
and belongs in the package that owns the facility model, but the mapping onto
`group_id`, `edge_node_id`, and `device_id` is one protocol's reading of that
address and has exactly one caller, which is this module. Pushing it down would
make the config layer carry a wire protocol it never speaks.

One departure from docs/design/sensor-catalog.md D.3.4 is deliberate and is
narrower rather than wider. That section observes, correctly, that the
specification does not require a session to start at `seq` 0, so a CONSUMER
must not assume it. iot-fleet 5.4 step 4 then fixes twinflow's own edge nodes
at `seq = 0`, which is a producer choice this module makes and a consumer
written against this module still may not rely on.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any

from twinflow.config import UnsPath
from twinflow.kernel import Clock

#: The namespace element the specification fixes for Sparkplug B. A constant,
#: not a setting: a client that changes it is not speaking Sparkplug B.
NAMESPACE = "spBv1.0"

#: The Sparkplug Group ID joins the first three ISA-95 levels. ARCHITECTURE
#: section 5.1: the specification reserves `+`, `/`, and `#` inside a Group ID,
#: and a colon is the delimiter that survives all three. The identifier pattern
#: in twinflow.config admits none of the four, which is what makes the join
#: reversible rather than merely conventional.
GROUP_DELIMITER = ":"

#: The two characters MQTT reads as wildcards. `MetricSpec` refuses a name
#: carrying either. A slash is legal in a metric name, because the
#: specification's own `Node Control/Rebirth` carries one.
RESERVED_IN_TOPIC = ("+", "#")

#: `seq` and `bdSeq` are both one byte wide, so both wrap at the same modulus.
SEQUENCE_MODULUS = 256

#: Alias 0 is never assigned, so a zero alias is always a bug and is detectable
#: as one. A repository rule rather than a specification rule, per
#: docs/design/sensor-catalog.md D.3.3 step 3.
FIRST_ALIAS = 1

#: The rebirth command a subscriber sends after seeing a `seq` discontinuity.
REBIRTH_METRIC = "Node Control/Rebirth"

#: The metric that correlates an NBIRTH with its NDEATH.
BDSEQ_METRIC = "bdSeq"

#: The label of the one MQTT server a session uses when no list is configured.
_ONLY_SERVER = "server-0"


class MessageType(StrEnum):
    """The Sparkplug message types, spelled as they appear in the topic."""

    NBIRTH = "NBIRTH"
    NDATA = "NDATA"
    NDEATH = "NDEATH"
    DBIRTH = "DBIRTH"
    DDATA = "DDATA"
    DDEATH = "DDEATH"
    NCMD = "NCMD"
    DCMD = "DCMD"
    STATE = "STATE"


#: The message types addressed to a device rather than to the edge node. A
#: device topic carries a fifth element and a node topic does not, and getting
#: that wrong publishes a device reading where a node reading is expected.
DEVICE_MESSAGE_TYPES = frozenset(
    {MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH, MessageType.DCMD}
)


class DataType(IntEnum):
    """The `DataType` enumeration of the Sparkplug payload definition.

    The values are those docs/design/sensor-catalog.md D.3.2 records from the
    specification's payload definition: 1 to 14 for the scalars, 15 UUID,
    16 DataSet, 17 Bytes, 18 File, 19 Template, 20 PropertySet,
    21 PropertySetList, and 22 to 34 for the arrays, of which FloatArray is 30.

    That section also asks for this table to be GENERATED from the vendored
    `.proto` rather than written by hand, with `test_datatype_enum_matches_
    generated_table` failing when the two disagree. The `.proto` lands under
    `schemas/iot/sparkplug/` with the codec, which this work package does not
    own, so the table is transcribed here and the generation is one of the
    things VAL-GATE-SPARK-001 still owes. It is recorded in API.md rather than
    left as a comment nobody reads.
    """

    Unknown = 0
    Int8 = 1
    Int16 = 2
    Int32 = 3
    Int64 = 4
    UInt8 = 5
    UInt16 = 6
    UInt32 = 7
    UInt64 = 8
    Float = 9
    Double = 10
    Boolean = 11
    String = 12
    DateTime = 13
    Text = 14
    UUID = 15
    DataSet = 16
    Bytes = 17
    File = 18
    Template = 19
    PropertySet = 20
    PropertySetList = 21
    Int8Array = 22
    Int16Array = 23
    Int32Array = 24
    Int64Array = 25
    UInt8Array = 26
    UInt16Array = 27
    UInt32Array = 28
    UInt64Array = 29
    FloatArray = 30
    DoubleArray = 31
    BooleanArray = 32
    StringArray = 33
    DateTimeArray = 34


class Quality(IntEnum):
    """The three quality codes the `Quality` metric property may carry.

    Written on every metric rather than only when quality is not GOOD. The
    property is optional in the specification, which means an absent property
    and a GOOD property are indistinguishable to a consumer trying to decide
    whether the producer knows about quality at all.
    """

    BAD = 0
    GOOD = 192
    STALE = 500


#: The plain-text spelling the JSON mirror uses, so a generic MQTT client does
#: not have to know the numeric codes.
QUALITY_NAMES = {Quality.BAD: "bad", Quality.GOOD: "good", Quality.STALE: "stale"}


@dataclass(frozen=True, slots=True)
class QosRow:
    """One row of the QoS and retain matrix of iot-fleet 5.4.

    `rule_ids` names the normative rule ids the value is read from, and `basis`
    is written only where there is no rule id to name. INV-QOS-2 asserts that
    every row with no rule id carries a written basis, which is what stops a
    future reader mistaking a repository choice for a specification
    requirement.
    """

    qos: int
    retain: bool
    rule_ids: tuple[str, ...] = ()
    basis: str = ""


#: Read from iot-fleet 5.4, which reads each value from the specification text
#: and names the rule id it came from. DDEATH is the one row v3.0.0 states no
#: QoS or retain rule for, so it carries a basis instead of a rule id.
QOS_BY_TOPIC_CLASS: Mapping[MessageType, QosRow] = {
    MessageType.NBIRTH: QosRow(
        0, False, ("tck-id-payloads-nbirth-qos", "tck-id-payloads-nbirth-retain")
    ),
    MessageType.DBIRTH: QosRow(
        0, False, ("tck-id-payloads-dbirth-qos", "tck-id-payloads-dbirth-retain")
    ),
    MessageType.NDATA: QosRow(
        0, False, ("tck-id-payloads-ndata-qos", "tck-id-payloads-ndata-retain")
    ),
    MessageType.DDATA: QosRow(
        0, False, ("tck-id-payloads-ddata-qos", "tck-id-payloads-ddata-retain")
    ),
    MessageType.NCMD: QosRow(0, False, ("tck-id-payloads-ncmd-qos", "tck-id-payloads-ncmd-retain")),
    MessageType.DCMD: QosRow(0, False, ("tck-id-payloads-dcmd-qos", "tck-id-payloads-dcmd-retain")),
    MessageType.DDEATH: QosRow(
        0,
        False,
        (),
        basis=(
            "repo choice, no v3.0.0 rule: the rule-id set carries QoS and retain "
            "rules for every sibling message and none for DDEATH, and absence of a "
            "rule is not permission to leave the value undeclared, so DDEATH "
            "matches its sibling device messages"
        ),
    ),
    MessageType.NDEATH: QosRow(
        1,
        False,
        (
            "tck-id-payloads-ndeath-will-message-qos",
            "tck-id-payloads-ndeath-will-message-retain",
        ),
    ),
    MessageType.STATE: QosRow(
        1, True, ("tck-id-host-topic-phid-birth-qos", "tck-id-host-topic-phid-birth-retain")
    ),
}

#: The mirror is not a Sparkplug topic, so its row is a repository choice and
#: sits outside the matrix above. Retained, because a subscriber arriving late
#: needs the last value; QoS 1, because the mirror is the only view a generic
#: client has and a dropped update leaves a wrong retained value in place.
MIRROR_QOS = 1
MIRROR_RETAIN = True

#: How long a mirror record may stand before a subscriber calls it stale,
#: seconds. The value `uns.mirror.stale_after_s` has in iot-fleet 6.1.
MIRROR_STALE_AFTER_S = 300.0


def qos_and_retain_for(message_type: MessageType) -> tuple[int, bool]:
    """The QoS and retain flag for one topic class."""
    row = QOS_BY_TOPIC_CLASS[message_type]
    return (row.qos, row.retain)


def _refuse_bad_identifier(value: str, field: str, whole: str) -> None:
    """Refuse an identifier that would change the topic it is joined into.

    `UnsPath.is_identifier` is the predicate, so the grammar keeps one home in
    `twinflow.config` and this module states no second reading of it.
    """
    if not UnsPath.is_identifier(value):
        raise ValueError(
            f"{field} {whole!r} carries {value!r}, which is not a lowercase kebab-case "
            f"identifier. A Sparkplug topic joins these with '/', so a level holding "
            f"'/', '+', or '#' addresses a topic other than the one named"
        )


@dataclass(frozen=True, slots=True)
class SparkplugIds:
    """The three identifiers a Sparkplug topic is addressed by.

    Round-trips with UnsPath in both directions, which is what makes the claim
    in ARCHITECTURE section 5.1 checkable rather than asserted: the full ISA-95
    path is recoverable from the three identifiers.
    """

    group_id: str
    edge_node_id: str
    device_id: str

    def __post_init__(self) -> None:
        """Check the three identifiers against the ISA-95 grammar.

        Each is joined into a topic with `/`, so an identifier carrying `/`,
        `+`, or `#` addresses a topic other than the one the caller named, or
        subscribes where it meant to publish. `SparkplugEdgeNode` takes this
        constructor directly, so the check belongs here rather than in
        `for_path`.

        `UnsPath.is_identifier` is the predicate, so the grammar keeps one home
        in `twinflow.config`.
        """
        for level in self.group_id.split(GROUP_DELIMITER):
            _refuse_bad_identifier(level, "group_id", self.group_id)
        if len(self.group_id.split(GROUP_DELIMITER)) != 3:
            raise ValueError(
                f"group_id {self.group_id!r} does not split into three ISA-95 levels on "
                f"{GROUP_DELIMITER!r}; enterprise, site, and area are joined into it"
            )
        _refuse_bad_identifier(self.edge_node_id, "edge_node_id", self.edge_node_id)
        # An empty device_id addresses the edge node itself, which is what a
        # node message is. Anything else is a level in a topic.
        if self.device_id:
            _refuse_bad_identifier(self.device_id, "device_id", self.device_id)

    def to_uns_path(self, parameter: str) -> UnsPath:
        """Recover the ISA-95 path, given back the parameter the topic dropped.

        The levels are handed to UnsPath rather than checked here. The grammar
        has one home, and a second reading of it in this module would be the
        drift that consolidating it removed.
        """
        levels = self.group_id.split(GROUP_DELIMITER)
        if len(levels) != 3:
            raise ValueError(
                f"group_id {self.group_id!r} does not split into three ISA-95 levels on "
                f"{GROUP_DELIMITER!r}; enterprise, site, and area are joined into it"
            )
        enterprise, site, area = levels
        return UnsPath(
            enterprise=enterprise,
            site=site,
            area=area,
            line=self.edge_node_id,
            equipment=self.device_id,
            parameter=parameter,
        )

    @classmethod
    def for_path(cls, path: UnsPath) -> SparkplugIds:
        """The Sparkplug addressing of one ISA-95 point."""
        return cls(
            group_id=GROUP_DELIMITER.join((path.enterprise, path.site, path.area)),
            edge_node_id=path.line,
            device_id=path.equipment,
        )


def topic_for(ids: SparkplugIds, message_type: MessageType, *, device_id: str | None = None) -> str:
    """Render one Sparkplug topic.

    The device id is refused on a node message and required on a device
    message, rather than quietly appended or quietly omitted. A node message
    that grew a fifth element addresses a device that does not exist, and a
    device message that lost one addresses the node instead.
    """
    if message_type is MessageType.STATE:
        raise ValueError(
            "STATE is addressed by host application id, not by edge node; "
            "use state_topic_for(host_id)"
        )
    is_device_message = message_type in DEVICE_MESSAGE_TYPES
    if is_device_message and device_id is None:
        raise ValueError(f"{message_type} addresses a device, so it needs a device_id")
    if not is_device_message and device_id is not None:
        raise ValueError(
            f"{message_type} addresses the edge node, so it takes no device_id; got {device_id!r}"
        )
    parts = [NAMESPACE, ids.group_id, str(message_type), ids.edge_node_id]
    if device_id is not None:
        # An override reaches the topic without passing through SparkplugIds,
        # so it is held to the same grammar the three addressed identifiers are.
        _refuse_bad_identifier(device_id, "device_id", device_id)
        parts.append(device_id)
    return "/".join(parts)


def state_topic_for(host_id: str) -> str:
    """The primary host application's STATE topic.

    Its own function because STATE is the one message type whose topic does not
    carry a group id or an edge node id at all.
    """
    if not host_id:
        raise ValueError("a STATE topic needs a host application id")
    _refuse_bad_identifier(host_id, "host_id", host_id)
    return f"{NAMESPACE}/{MessageType.STATE}/{host_id}"


def mirror_topic_for(path: UnsPath, root: str | None = None) -> str:
    """The plain ISA-95 topic the JSON mirror is published on.

    A named function rather than a call to `.topic` at each site, because the
    mirror rendering is a contract of its own: ARCHITECTURE section 5.1 makes
    the Sparkplug side authoritative and the mirror derived.

    `root` is a level put in front of the six, for a broker the mirror shares
    with other topics. iot-fleet 4.2 has one by default and ARCHITECTURE
    section 5 fixes device telemetry at six levels, so there is none unless it
    is asked for.
    """
    if root is None:
        return path.topic
    _refuse_bad_identifier(root, "mirror root", root)
    return f"{root}/{path.topic}"


@dataclass(frozen=True, slots=True)
class MetricSpec:
    """One metric a device declares at birth and may publish thereafter.

    The engineering range is optional because not every quantity has one, and
    an absent range is written as absent rather than as a zero that a consumer
    would read as a real limit.
    """

    name: str
    datatype: DataType
    unit: str
    eng_low: float | None = None
    eng_high: float | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a metric needs a name")
        if any(reserved in self.name for reserved in RESERVED_IN_TOPIC):
            raise ValueError(
                f"metric name {self.name!r} carries one of {RESERVED_IN_TOPIC}, which MQTT "
                f"reads as a level separator or a wildcard. A metric name keys the alias "
                f"table and appears in the payload, so a reserved character there is a "
                f"collision waiting for the first subscriber that filters on it"
            )
        if self.eng_low is not None and self.eng_high is not None and self.eng_low >= self.eng_high:
            raise ValueError(
                f"metric {self.name!r} has eng_low {self.eng_low} at or above "
                f"eng_high {self.eng_high}"
            )

    def properties(self) -> dict[str, Any]:
        """The property set carried on this metric at birth.

        Absent is not zero: an engineering limit that was never declared is
        left out of the property set rather than published as 0.0, which a
        consumer would read as a real floor.
        """
        properties: dict[str, Any] = {"engUnit": self.unit, "Quality": Quality.GOOD}
        if self.eng_low is not None:
            properties["engLow"] = self.eng_low
        if self.eng_high is not None:
            properties["engHigh"] = self.eng_high
        if self.description:
            properties["description"] = self.description
        return properties


@dataclass(frozen=True, slots=True)
class Metric:
    """One metric inside a payload.

    At birth a metric carries its name, its datatype, its alias, and its
    property set. In an aliased data message it carries the alias and the value
    and NOTHING ELSE, which is the rule that makes aliasing worth doing and the
    one a reimplementation most often gets wrong.
    """

    value: Any
    alias: int | None = None
    name: str | None = None
    datatype: DataType | None = None
    timestamp: int | None = None
    properties: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Payload:
    """A Sparkplug payload, before it reaches a wire format.

    `seq` is None on NDEATH alone, because the will is composed at CONNECT
    before the session has spent a sequence number, and any value written there
    would be one the session never actually reached.
    """

    timestamp: int
    metrics: tuple[Metric, ...]
    seq: int | None = None


@dataclass(frozen=True, slots=True)
class Message:
    """One payload with the topic and delivery flags it is published under."""

    topic: str
    message_type: MessageType
    payload: Payload
    qos: int
    retain: bool


@dataclass(frozen=True, slots=True)
class WillRegistration:
    """The NDEATH the client registers as its MQTT Last Will at CONNECT.

    A separate type from Message because the delivery flags are the will's own
    and because registering it is a step of the CONNECT packet rather than a
    publish. iot-fleet 5.4 puts it at step 2, before the CONNECT itself, and
    the ordering is the whole point: a will registered after the birth is a
    will the broker never publishes for the failure it exists to cover.
    """

    message: Message
    qos: int
    retain: bool


@dataclass(frozen=True, slots=True)
class MirrorRecord:
    """One flattened JSON record on the plain ISA-95 path.

    Derived from the same metric model as the Sparkplug payload it came from,
    which is what makes ARCHITECTURE section 5.1's claim that the two cannot
    disagree structural rather than a promise.
    """

    topic: str
    #: The fields of `schemas/iot/uns_mirror/v1.json`.
    payload: Mapping[str, Any]
    qos: int = MIRROR_QOS
    retain: bool = MIRROR_RETAIN

    @property
    def wire(self) -> bytes:
        """The payload on the wire: JSON in UTF-8 with the keys sorted."""
        return json.dumps(
            self.payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")


def mirror_record(
    path: UnsPath,
    *,
    value: Any,
    unit: str | None,
    quality: Quality,
    device_ts: float,
    ingest_ts: float,
    seq: int | None,
    root: str | None = None,
    stale_after_s: float = MIRROR_STALE_AFTER_S,
    qos: int = MIRROR_QOS,
) -> MirrorRecord:
    """One mirror record of one ISA-95 point, as iot-fleet 4.2 lays it out.

    The one place the payload is built, so the record an edge node renders and
    the record a site gateway renders are the same record. `device_ts` and
    `ingest_ts` are seconds since the scenario epoch, as they are in a reading.

    A value of None, and a float JSON cannot carry, goes out as null with the
    quality `bad`: no record with a null value is good. A value that is not a
    number, a boolean, or a string raises a `ValueError`.
    """
    if isinstance(value, float) and not math.isfinite(value):
        value = None
    if value is None:
        quality = Quality.BAD
    elif not isinstance(value, bool | int | float | str):
        raise ValueError(
            f"{path.topic} holds a {type(value).__name__}, and the mirror carries a number, "
            "a boolean, a string, or null"
        )
    return MirrorRecord(
        topic=mirror_topic_for(path, root),
        payload={
            "uns_path": path.topic,
            "value": value,
            "unit": unit,
            "quality": QUALITY_NAMES[quality],
            "device_ts": device_ts,
            "ingest_ts": ingest_ts,
            "device_id": path.equipment,
            "edge_node_id": path.line,
            "stale_after_s": stale_after_s,
            "seq": seq,
        },
        qos=qos,
    )


@dataclass(slots=True)
class _HostWatch:
    """What one MQTT server has said about the primary host application.

    Kept per server. A host application stamps the STATE messages of each
    server with the time of its connection to that server, so the timestamps
    two servers hold are two series and comparing one against the other would
    read a healthy server as a stale one.
    """

    #: The timestamp of the newest STATE message taken, online or offline.
    last: int | None = None
    #: The timestamp of the newest online STATE message taken.
    online_at: int | None = None


def _read_state(payload: bytes) -> tuple[bool, int] | None:
    """The online flag and timestamp of a STATE payload, or None when it has neither.

    The payload is JSON in UTF-8 with a boolean `online` and a numeric
    `timestamp`. Python reads `true` as an `int` too, so the timestamp check
    names `bool` to keep `{"timestamp": true}` from passing as the instant 1.
    """
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    online = document.get("online")
    timestamp = document.get("timestamp")
    if not isinstance(online, bool):
        return None
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        return None
    return online, timestamp


#: An alias table is keyed by (device_id, metric_name), with None standing for
#: the edge node itself. A flat name would collide the moment two devices on
#: one node publish a metric with the same name, which is the normal case.
AliasKey = tuple[str | None, str]


def _connection_list(servers: Sequence[str]) -> tuple[str, ...]:
    """The servers a session walks, in order, with a single default when none is given.

    A repeated label is refused. The walk moves to the next entry, and a list
    naming one server twice in a row would walk onto the server it just left.
    """
    labels = tuple(servers) or (_ONLY_SERVER,)
    for label in labels:
        if not label:
            raise ValueError("a server in the connection list needs a label")
    if len(set(labels)) != len(labels):
        raise ValueError(f"the connection list {list(labels)} names one server more than once")
    return labels


def _refuse_case_collisions(specs: Mapping[AliasKey, MetricSpec]) -> None:
    """Refuse two metric names on one owner that differ only by case.

    The specification treats a metric name as case sensitive, so `Temperature`
    and `temperature` are two metrics. A consumer keying its tag store by a
    case-folded name silently merges them and reports one channel's readings
    under the other's. Refusing the pair at construction is the only point
    where the catalog author is still around to rename one.

    Scoped per owner rather than across the node, because a device and the node
    above it are different owners and a name may legitimately appear on both.
    """
    seen: dict[tuple[str | None, str], str] = {}
    for device_id, name in specs:
        key = (device_id, name.casefold())
        clash = seen.get(key)
        if clash is not None and clash != name:
            owner = f"device {device_id!r}" if device_id else "the edge node"
            raise ValueError(
                f"{owner} declares {clash!r} and {name!r}, which differ only by case. "
                f"A consumer that case-folds its tag names merges the two and reports "
                f"one channel's readings under the other's name"
            )
        seen[key] = name


class EdgeNodeSession:
    """One MQTT client session for one edge node and the devices below it.

    One session per edge node, not one per device. iot-fleet 4.1 makes the edge
    node a process and the device a logical child, so two devices on one line
    are two Sparkplug devices under one client session rather than two clients
    both claiming the line.

    The clock is injected. A device model is exactly where a wall-clock stamp
    sneaks into a payload, and doctrine D-02 allows a wall clock in four places
    of which a telemetry payload is not one.

    A session given a `primary_host_id` holds its birth certificates until that
    host application says it is online on the STATE topic, and leaves the server
    when the host says it is offline. `servers` is the connection list the
    session walks when it leaves: labels the caller maps to brokers, tried in
    order and around again. A session with neither watches no host and births
    as soon as it is connected.
    """

    def __init__(
        self,
        *,
        group_id: str,
        edge_node_id: str,
        clock: Clock,
        node_metrics: Sequence[MetricSpec] = (),
        devices: Mapping[str, Sequence[MetricSpec]] | None = None,
        epoch_ms: int = 0,
        primary_host_id: str | None = None,
        servers: Sequence[str] = (),
    ) -> None:
        self._ids_group = group_id
        self._edge_node_id = edge_node_id
        self._clock = clock
        #: The UTC instant sim time is counted from, in epoch milliseconds. The
        #: specification wants a UTC reading on the wire and doctrine D-02 wants
        #: the clock to be a port, and both hold at once when the epoch arrives
        #: as configuration: two runs of one seed carry the same epoch, so the
        #: timestamps stay a function of the inputs rather than of the host.
        self._epoch_ms = epoch_ms
        self._node_metrics = tuple(node_metrics)
        # A dict, not a set, and every derived order below is sorted. D-03
        # bans an iteration order that can reach a value a second process has
        # to reproduce, and the alias table is exactly such a value.
        self._devices: dict[str, tuple[MetricSpec, ...]] = {
            device_id: tuple(specs) for device_id, specs in sorted((devices or {}).items())
        }
        self._specs: dict[AliasKey, MetricSpec] = {}
        self._aliases: dict[AliasKey, int] = {}
        self._connected = False
        self._bdseq = -1
        self._seq = 0
        self._born: set[str] = set()
        self._node_born = False
        self.node_birth_count = 0
        self._primary_host_id = primary_host_id
        # Built through the one function that owns the STATE topic, so a host
        # id MQTT cannot carry is refused here and not at the first message.
        self._state_topic = None if primary_host_id is None else state_topic_for(primary_host_id)
        self._servers = _connection_list(servers)
        self._server_index = 0
        self._watches: dict[str, _HostWatch] = {}
        self._host_online = False
        #: How many times the session left a server because its primary host
        #: application said it was offline there.
        self.server_walks = 0
        #: How many STATE messages of the primary host were not acted on: a
        #: payload that is not the JSON a STATE carries, or a stale timestamp.
        self.ignored_states = 0
        self._assign_aliases()

    # ------------------------------------------------------------- the aliases

    def _assign_aliases(self) -> None:
        """Assign every alias on the edge node, from a byte-wise sort.

        Uniqueness is across the edge node's ENTIRE metric set, node metrics
        and every device's metrics together, because that is the scope the
        specification gives an alias. Per-device numbering would collide the
        moment a consumer indexed by alias alone.

        The sort is explicit and is over the UTF-8 encoding, per
        docs/design/sensor-catalog.md D.3.3 step 2. A set walked in hash order
        would give a second process a different table for the same catalog,
        and INV-CAT-7 is the check that observes it.
        """
        specs: dict[AliasKey, MetricSpec] = {}
        for spec in (*self._node_metrics, *_CONTROL_METRICS):
            specs[(None, spec.name)] = spec
        for device_id, device_specs in self._devices.items():
            for spec in device_specs:
                specs[(device_id, spec.name)] = spec
        _refuse_case_collisions(specs)
        self._specs = specs
        ordered = sorted(specs, key=lambda key: ((key[0] or "").encode(), key[1].encode()))
        self._aliases = {key: index for index, key in enumerate(ordered, start=FIRST_ALIAS)}

    def alias_table(self) -> dict[AliasKey, int]:
        """The alias every metric on this edge node is referenced by."""
        return dict(self._aliases)

    def datatypes(self) -> dict[int, DataType]:
        """The datatype of the metric behind each alias of `alias_table`.

        A data message leaves the datatype off its metrics, so the wire codec
        is given this table to write one: `encode_payload(message.payload,
        datatypes=session.datatypes())`.
        """
        return {alias: self._specs[key].datatype for key, alias in self._aliases.items()}

    # ------------------------------------------------------------- the session

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_born(self) -> bool:
        """Whether the NBIRTH and every DBIRTH of this session have gone out.

        It is the condition a data message is published under, so a caller
        that would rather not sample for nothing asks before it does.
        """
        return self._connected and self._node_born and set(self._devices) <= self._born

    def connect(self) -> WillRegistration:
        """Open a session and return the NDEATH to register as the will.

        The order of iot-fleet 5.4 is followed exactly: `bdSeq` increments
        first, the NDEATH carrying it is registered as the will second, and
        the NBIRTH carrying the same `bdSeq` comes only after the CONNECT. A
        `bdSeq` chosen after the birth would correlate an NBIRTH with an NDEATH
        from a different session, which is the correlation the field exists for.
        """
        self._bdseq = (self._bdseq + 1) % SEQUENCE_MODULUS
        self._connected = True
        self._node_born = False
        self._born = set()
        self._seq = 0
        # A new connection has heard nothing yet. The retained STATE message
        # arrives after the subscription, and until it does the host is not
        # known to be online on this server.
        self._host_online = False
        return WillRegistration(
            message=Message(
                topic=topic_for(self.ids, MessageType.NDEATH),
                message_type=MessageType.NDEATH,
                payload=Payload(
                    timestamp=self._now(),
                    # No seq. The will is composed here, before the session has
                    # spent one, so any value would be a number it never used.
                    seq=None,
                    metrics=(
                        Metric(
                            name=BDSEQ_METRIC,
                            alias=self._aliases[(None, BDSEQ_METRIC)],
                            datatype=DataType.Int64,
                            value=self._bdseq,
                            timestamp=self._now(),
                        ),
                    ),
                ),
                qos=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].qos,
                retain=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].retain,
            ),
            qos=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].qos,
            retain=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].retain,
        )

    @property
    def ids(self) -> SparkplugIds:
        """The node's identifiers, with the device id left for the caller."""
        return SparkplugIds(group_id=self._ids_group, edge_node_id=self._edge_node_id, device_id="")

    def _now(self) -> int:
        """The current instant as UTC epoch milliseconds.

        The sim clock counts ticks from zero, and the wire wants a UTC reading,
        so the epoch this session was configured with is what turns one into
        the other. A session left at epoch zero publishes 1970, which the
        conformance runner reads as a simulation instant and refuses.
        """
        elapsed_ms = int(self._clock.now()) * 1000 // self._clock.tick_hz
        return self._epoch_ms + elapsed_ms

    def _next_seq(self) -> int:
        """Hand out the next sequence number and wrap it back to zero after 255.

        The modulus is applied on the way out rather than on the way in, so the
        counter never holds a value outside the byte the specification gives it.
        A subscriber uses the discontinuity to detect that it missed messages,
        so an unwrapped counter would read as a permanent gap.
        """
        value = self._seq
        self._seq = (self._seq + 1) % SEQUENCE_MODULUS
        return value

    def _require_all_born(self) -> None:
        """Refuse data until the NBIRTH and every DBIRTH have gone out.

        A subscriber builds its whole model from the birth certificates, so a
        data message naming a device it has not been told about arrives with no
        datatype, no engineering range, and no alias table to read it through.
        Refusing here is the only point where the publisher is still around to
        be ordered correctly.
        """
        self._require_connected()
        if not self._node_born:
            raise RuntimeError(
                "no NBIRTH has gone out, so a subscriber has no namespace to read this data against"
            )
        unborn = sorted(set(self._devices) - self._born)
        if unborn:
            raise RuntimeError(
                f"devices {unborn} have sent no DBIRTH, and a subscriber that receives "
                f"data first has no birth certificate to read it against"
            )

    def _require_connected(self) -> None:
        if not self._connected:
            raise RuntimeError(
                "this session has not been opened; call connect() first so the "
                "NDEATH will is registered before anything is published"
            )

    def disconnect(self) -> Message:
        """Close the session, handing back the NDEATH to publish before going.

        A node that shuts down on purpose publishes its own death rather than
        leaving it to the broker's will delivery. The two are indistinguishable
        to a subscriber, so a fleet view built on the will alone cannot tell a
        planned restart from a node that fell off the network, and every
        deliberate stop reads as an outage.

        The bdSeq is the one the will carries, because a subscriber matches a
        death to its birth by that number and a fresh one would match nothing.
        """
        self._require_connected()
        message = Message(
            topic=topic_for(self.ids, MessageType.NDEATH),
            message_type=MessageType.NDEATH,
            payload=Payload(
                timestamp=self._now(),
                # No seq, for the reason the will gives: a death composed as the
                # session ends carries the bdSeq that identifies it, and the
                # sequence belongs to the message flow it is leaving.
                seq=None,
                metrics=(
                    Metric(
                        name=BDSEQ_METRIC,
                        alias=self._aliases[(None, BDSEQ_METRIC)],
                        datatype=DataType.Int64,
                        value=self._bdseq,
                        timestamp=self._now(),
                    ),
                ),
            ),
            qos=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].qos,
            retain=QOS_BY_TOPIC_CLASS[MessageType.NDEATH].retain,
        )
        self._close()
        return message

    def connection_lost(self) -> None:
        """Close the session with nothing published: the connection went.

        A node that falls off the network has no chance to publish its own
        death. The server publishes the will that `connect()` returned, which
        carries the `bdSeq` of this session, so a caller that models the
        server keeps that will and delivers it now. The next `connect()`
        takes the next `bdSeq`.
        """
        self._require_connected()
        self._close()

    def _close(self) -> None:
        self._connected = False
        self._node_born = False
        self._born.clear()
        self._host_online = False

    # -------------------------------------------------------- the primary host

    @property
    def primary_host_id(self) -> str | None:
        """The host application this session waits for, or None when it waits for none."""
        return self._primary_host_id

    @property
    def state_subscription(self) -> str | None:
        """The STATE topic to subscribe to after CONNECT, or None with no primary host."""
        return self._state_topic

    @property
    def server(self) -> str:
        """The server this session is on, or the one its next `connect()` opens.

        One label at a time. A session is one MQTT client, and an edge node
        with a primary host stays on one server so the host knows where to find it.
        """
        return self._servers[self._server_index]

    @property
    def primary_host_online(self) -> bool:
        """Whether this connection has heard the primary host say it is online."""
        return self._host_online

    def receive_state(self, topic: str, payload: bytes) -> tuple[Message, ...]:
        """Take a STATE message, and return the NDEATH to publish when the session leaves.

        Only the configured primary host's topic is read: the host id is the
        last token of the topic and has to be the configured one. Any other
        STATE message returns nothing and changes nothing.

        An online message is taken when its timestamp is not older than the
        newest STATE this server has delivered, and from then on the session
        may birth. An offline message is taken when its timestamp is not older
        than the last online message of this server, and the session leaves:
        it closes, and the next `connect()` opens the next server of the list.
        An older offline message is the death of a host session that has since
        been replaced, so it is counted in `ignored_states` and the session
        stays. With no earlier STATE message from this server there is nothing
        to compare against and the flag is taken as it stands.

        A session that leaves after its NBIRTH returns the NDEATH to publish
        first. One that leaves before any NBIRTH returns nothing, because a
        birth certificate is the first message an edge node publishes and a
        death with no birth before it would be that first message.
        """
        self._require_connected()
        if self._state_topic is None or topic != self._state_topic:
            return ()
        state = _read_state(payload)
        if state is None:
            self.ignored_states += 1
            return ()
        online, timestamp = state
        watch = self._watches.setdefault(self.server, _HostWatch())
        if online:
            if watch.last is not None and timestamp < watch.last:
                self.ignored_states += 1
                return ()
            watch.last = timestamp
            watch.online_at = timestamp
            self._host_online = True
            return ()
        if watch.online_at is not None and timestamp < watch.online_at:
            self.ignored_states += 1
            return ()
        watch.last = timestamp if watch.last is None else max(watch.last, timestamp)
        deaths: tuple[Message, ...] = (self.disconnect(),) if self._node_born else ()
        self._close()
        self._server_index = (self._server_index + 1) % len(self._servers)
        self.server_walks += 1
        return deaths

    def _require_host_online(self) -> None:
        """Refuse a birth while the primary host has not said it is online.

        A birth published to a server its primary host is not on is read by
        nobody that commands the node, and the data behind it is lost while
        the node believes it is delivered. Holding the birth is what lets the
        caller store its readings and send them once the host is there.
        """
        if self._state_topic is not None and not self._host_online:
            raise RuntimeError(
                f"primary host {self._primary_host_id!r} has not said it is online on "
                f"{self.server!r}; subscribe to {self._state_topic!r} and hand its STATE "
                "message to receive_state() before the birth"
            )

    # -------------------------------------------------------------- the births

    def node_birth(self) -> Message:
        """Publish NBIRTH: every node metric, with datatype and alias.

        `seq` is 0, per iot-fleet 5.4 step 4. The birth certificate is the
        model, so a subscriber learns the whole namespace from it rather than
        from retained data, which is why the retain flag is false.
        """
        self._require_connected()
        self._require_host_online()
        metrics = tuple(
            self._birth_metric(None, spec)
            for spec in sorted(
                (*self._node_metrics, *_CONTROL_METRICS), key=lambda spec: spec.name.encode()
            )
        )
        self._node_born = True
        self.node_birth_count += 1
        return self._message(MessageType.NBIRTH, metrics, device_id=None)

    def device_birth(self, device_id: str) -> Message:
        """Publish DBIRTH: every metric this device will EVER publish.

        Every, not every changed one. A metric absent from DBIRTH may never
        appear in DDATA, so a device that discovers a channel later has to be
        reborn rather than quietly widen its stream.
        """
        self._require_connected()
        if not self._node_born:
            raise RuntimeError(
                f"device {device_id!r} cannot birth before its edge node does; "
                "NBIRTH establishes the session the DBIRTH belongs to"
            )
        specs = self._device_specs(device_id)
        metrics = tuple(
            self._birth_metric(device_id, spec)
            for spec in sorted(specs, key=lambda spec: spec.name.encode())
        )
        self._born.add(device_id)
        return self._message(MessageType.DBIRTH, metrics, device_id=device_id)

    def _birth_metric(self, device_id: str | None, spec: MetricSpec) -> Metric:
        return Metric(
            name=spec.name,
            # The rebirth command is addressed by name and never by alias. A
            # host sends it to a node it may have no birth certificate for,
            # which is the whole point of asking for a rebirth, so an alias
            # would name a table the sender has not been given.
            alias=None
            if device_id is None and spec.name == REBIRTH_METRIC
            else self._aliases[(device_id, spec.name)],
            datatype=spec.datatype,
            value=self._birth_value(device_id, spec),
            timestamp=self._now(),
            properties=spec.properties(),
        )

    def _birth_value(self, device_id: str | None, spec: MetricSpec) -> Any:
        if device_id is None and spec.name == BDSEQ_METRIC:
            return self._bdseq
        if device_id is None and spec.name == REBIRTH_METRIC:
            return False
        return None

    # ---------------------------------------------------------------- the data

    def node_data(self, changed: Mapping[str, Any]) -> Message:
        """Publish NDATA: changed node metrics, by alias, name excluded."""
        self._require_all_born()
        return self._message(MessageType.NDATA, self._data_metrics(None, changed), device_id=None)

    def device_data(self, device_id: str, changed: Mapping[str, Any]) -> Message:
        """Publish DDATA: changed device metrics, by alias, name excluded.

        Report by exception: only what the caller hands over is published, and
        an unchanged metric is simply absent rather than republished.
        """
        self._require_all_born()
        if device_id not in self._born:
            raise RuntimeError(
                f"device {device_id!r} has published no DBIRTH in this session, so a "
                "consumer has no alias table to resolve this message against"
            )
        return self._message(
            MessageType.DDATA, self._data_metrics(device_id, changed), device_id=device_id
        )

    def _data_metrics(
        self, device_id: str | None, changed: Mapping[str, Any]
    ) -> tuple[Metric, ...]:
        metrics = []
        # Sorted, so two processes publishing the same change set produce the
        # same payload. A mapping's insertion order is the caller's, and the
        # caller is a device model whose order can vary between runs.
        for name in sorted(changed):
            key = (device_id, name)
            if key not in self._aliases:
                owner = device_id or self._edge_node_id
                raise KeyError(
                    f"metric {name!r} was absent from the birth certificate of "
                    f"{owner!r}, and a metric absent from a birth may never appear "
                    "in a data message; rebirth with it declared instead"
                )
            metrics.append(
                Metric(
                    # The name is EXCLUDED. Where aliases are used the alias is
                    # the reference, and carrying both would let a consumer
                    # resolve two different metrics from one message.
                    name=None,
                    alias=self._aliases[key],
                    value=changed[name],
                    timestamp=self._now(),
                )
            )
        return tuple(metrics)

    # -------------------------------------------------------------- the deaths

    def device_death(self, device_id: str) -> Message:
        """Publish DDEATH: this device is gone while the edge node stays up.

        The device loses its birth, so it cannot publish data again until it is
        reborn. That is what distinguishes a dead sensor from a dead gateway.
        """
        self._require_connected()
        self._device_specs(device_id)
        self._born.discard(device_id)
        return self._message(MessageType.DDEATH, (), device_id=device_id)

    # ------------------------------------------------------------- the rebirth

    def rebirth(self) -> tuple[Message, ...]:
        """Republish NBIRTH and every DBIRTH with `seq` reset to zero.

        The `bdSeq` is the live session's and does not move: a rebirth is not a
        new session, and incrementing it here would orphan the NDEATH already
        registered as the will.

        Aliases may be reassigned across a birth boundary, so a consumer that
        caches them across one is broken. This implementation reassigns from
        the same sorted input and therefore produces the same table, which is a
        property of the assignment rule rather than a guarantee a consumer may
        lean on.
        """
        self._require_connected()
        self._seq = 0
        self._born = set()
        self._assign_aliases()
        messages = [self.node_birth()]
        messages.extend(self.device_birth(device_id) for device_id in sorted(self._devices))
        return tuple(messages)

    def handle_node_command(self, command: Mapping[str, Any]) -> tuple[Message, ...]:
        """Consume an NCMD. `Node Control/Rebirth = true` is the one that acts.

        A false value is not a rebirth. That distinction matters because a host
        republishing its command set would otherwise restart every session on
        the segment.
        """
        if command.get(REBIRTH_METRIC) is True:
            return self.rebirth()
        return ()

    # --------------------------------------------------------------- the mirror

    def mirror_records(self, message: Message) -> tuple[MirrorRecord, ...]:
        """Derive the flattened JSON mirror from a Sparkplug message.

        Derived, never parallel. The mirror resolves each alias back through
        the same table the data message referenced, which is the mechanism
        ARCHITECTURE section 5.1 relies on when it says the two namespaces
        cannot disagree: there is one metric model and two renderings of it.

        This is the rendering of the edge node, for a mirror published at tier
        1. `NamespaceMirror` is the one of the site gateway, and it gives the
        same records. The birth certificates of this session declare metrics
        and carry no reading, so a birth makes no record: one with a null
        value would blank the retained reading of a device that is well.
        """
        by_alias = {alias: key for key, alias in self._aliases.items()}
        records = []
        for metric in message.payload.metrics:
            if metric.alias is None:
                continue
            device_id, name = by_alias[metric.alias]
            if device_id is None:
                # A node metric has no equipment level, so it has no six-level
                # ISA-95 address. Omitted rather than published on an invented
                # one, because an invented level is a topic nobody can subscribe
                # to twice with the same meaning.
                continue
            if metric.value is None and message.message_type is MessageType.DBIRTH:
                continue
            stamp = message.payload.timestamp if metric.timestamp is None else metric.timestamp
            records.append(
                mirror_record(
                    self._path_for(device_id, name),
                    value=metric.value,
                    unit=self._specs[(device_id, name)].unit,
                    quality=Quality.GOOD,
                    device_ts=self._since_epoch(stamp),
                    ingest_ts=self._since_epoch(self._now()),
                    seq=message.payload.seq,
                )
            )
        return tuple(records)

    def mirror_tombstones(self, device_id: str) -> tuple[MirrorRecord, ...]:
        """Overwrite this device's retained mirror topics on DDEATH.

        A stale retained value that outlives its device is the classic UNS
        failure: every dashboard keeps showing the last good reading of a
        sensor that has been dead for a week. Republishing with a null value
        and bad quality is the mitigation, and it has to be retained itself or
        the stale value comes straight back for the next subscriber.
        """
        now = self._since_epoch(self._now())
        return tuple(
            mirror_record(
                self._path_for(device_id, spec.name),
                value=None,
                unit=spec.unit,
                quality=Quality.BAD,
                device_ts=now,
                ingest_ts=now,
                seq=None,
            )
            for spec in sorted(self._device_specs(device_id), key=lambda spec: spec.name.encode())
        )

    def _since_epoch(self, utc_ms: int) -> float:
        """A UTC instant in milliseconds as seconds since the scenario epoch."""
        return (utc_ms - self._epoch_ms) / 1000

    def _path_for(self, device_id: str, parameter: str):
        return SparkplugIds(
            group_id=self._ids_group,
            edge_node_id=self._edge_node_id,
            device_id=device_id,
        ).to_uns_path(parameter)

    # --------------------------------------------------------------- internals

    def _device_specs(self, device_id: str) -> tuple[MetricSpec, ...]:
        if device_id not in self._devices:
            raise KeyError(
                f"{device_id!r} is not a device of edge node {self._edge_node_id!r}; "
                f"it hosts {sorted(self._devices)}"
            )
        return self._devices[device_id]

    def _message(
        self, message_type: MessageType, metrics: tuple[Metric, ...], *, device_id: str | None
    ) -> Message:
        row = QOS_BY_TOPIC_CLASS[message_type]
        return Message(
            topic=topic_for(self.ids, message_type, device_id=device_id),
            message_type=message_type,
            payload=Payload(timestamp=self._now(), seq=self._next_seq(), metrics=metrics),
            qos=row.qos,
            retain=row.retain,
        )


#: The two metrics every edge node carries regardless of what it measures.
#: `bdSeq` correlates the birth with its death and `Node Control/Rebirth` is
#: the command a subscriber sends after seeing a sequence discontinuity, so an
#: edge node without them is one no host can recover.
_CONTROL_METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(
        name=BDSEQ_METRIC,
        datatype=DataType.Int64,
        unit="1",
        description="Birth-death sequence correlating this NBIRTH with its NDEATH.",
    ),
    MetricSpec(
        name=REBIRTH_METRIC,
        datatype=DataType.Boolean,
        unit="1",
        description="Writable. Set true through NCMD to force a rebirth.",
    ),
)
