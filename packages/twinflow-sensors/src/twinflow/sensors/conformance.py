"""The Sparkplug B v3.0.0 assertion table and the two runners that execute it.

Gates VAL-GATE-SPARK-001 and VAL-GATE-SPARK-002 name the Eclipse Sparkplug
Technology Compatibility Kit as their arbiter, the first for its edge-node
profile and the second for its host application profile. That kit is a Java
suite under EPL-2.0 and this repository is Apache-2.0, so neither its source
nor its normative prose may enter here. What may enter is the set of published
assertion identifiers and the technical requirements they denote, which are
facts rather than expression. Every `statement` below is written here from the
requirement rather than copied from the specification, and every identifier is
one the v3.0.0 specification anchors with a `tck-testable` role.

The table is the honest denominator. It carries all 299 anchored assertions of
v3.0.0, not only the ones this package satisfies, and each row records three
independent facts: which conformance profile the assertion constrains, whether
this repository is in scope for it, and, when it is not, the reason. A high
pass count over a table pruned to what already works would say nothing, so the
pruning is recorded instead of performed.

`profile` and `scope` are orthogonal: the profile is who the assertion
constrains, and the scope is whether this repository answers for it. Each
runner rules on the in-scope assertions of one profile.
`run_edge_node_conformance` plays an `EdgeNodeSession` and
`run_host_application_conformance` plays a `HostAppSession` against
one. No assertion of the MQTT Server profile is in scope, because this package
holds no broker.

The specification's own anchor and its displayed label disagree for four
assertions. The anchor is the identifier used here, because the anchor is what
a cross-reference resolves against.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from twinflow.kernel import Clock, SimClock, SimInstant
from twinflow.sensors.host import (
    HostAppSession,
    HostConnect,
    HostDeviceState,
    HostNodeState,
    StateMessage,
)
from twinflow.sensors.sparkplug import (
    BDSEQ_METRIC,
    NAMESPACE,
    REBIRTH_METRIC,
    SEQUENCE_MODULUS,
    DataType,
    EdgeNodeSession,
    Message,
    MessageType,
    Metric,
    MetricSpec,
    Quality,
    SparkplugIds,
    WillRegistration,
    topic_for,
)

#: The specification edition every identifier here is read from.
SPEC_VERSION = "3.0.0"

#: Assertions the v3.0.0 specification anchors with a `tck-testable` role. The
#: table below carries exactly this many rows, which is what makes the coverage
#: denominator checkable rather than asserted.
SPEC_ASSERTION_COUNT = 299


class Profile(StrEnum):
    """The conformance profile an assertion constrains.

    v3.0.0 names four target applications and marks no assertion with the one
    it belongs to, so the profile here is read from the actor each assertion's
    sentence constrains: the client that publishes the message, or the server
    that stores it. The compatibility kit's own grouping is a Java artifact and
    is not consulted, so this column is a reading and is open to correction.
    """

    EDGE_NODE = "edge-node"
    HOST_APPLICATION = "host-application"
    MQTT_SERVER = "mqtt-server"


class Level(StrEnum):
    """The requirement level the assertion's sentence carries."""

    MUST = "MUST"
    SHOULD = "SHOULD"
    MAY = "MAY"


class Exclusion(StrEnum):
    """Why an assertion is out of scope for this repository.

    Every value names a capability this package lacks, rather than a judgement
    that the assertion does not matter. An excluded assertion is an unmet
    requirement, not a satisfied one.
    """

    TEMPLATES = (
        "Template, DataSet, and PropertySet wire structures, which this package does not model"
    )
    TRANSPORT = "a live MQTT client and broker, which sits above the domain layer"
    DEPLOYMENT = "uniqueness across a whole infrastructure, which one session cannot observe"
    PRIMARY_HOST = (
        "a Primary Host holding sessions with several MQTT servers at once, which this package "
        "does not model"
    )
    OTHER_PROFILE = "the behavior of an MQTT Server, which this package is not"


@dataclass(frozen=True, slots=True)
class Assertion:
    """One published assertion identifier and this repository's position on it."""

    assertion_id: str
    profile: Profile
    level: Level
    statement: str
    exclusion: Exclusion | None

    @property
    def in_scope(self) -> bool:
        """Whether this repository answers for this assertion."""
        return self.exclusion is None


_EDGE = Profile.EDGE_NODE
_HOST = Profile.HOST_APPLICATION
_SERVER = Profile.MQTT_SERVER
_MUST = Level.MUST
_SHOULD = Level.SHOULD
_MAY = Level.MAY
_TPL = Exclusion.TEMPLATES
_TRN = Exclusion.TRANSPORT
_DEP = Exclusion.DEPLOYMENT
_PHI = Exclusion.PRIMARY_HOST
_OTH = Exclusion.OTHER_PROFILE

#: `(identifier, profile, level, exclusion, statement)`, in specification order.
#: A `None` exclusion means this repository answers for the assertion, and the
#: runner below carries a check for it.
_ROWS: tuple[tuple[str, Profile, Level, Exclusion | None, str], ...] = (
    # ---------------------------------------------------------- 1 Introduction
    (
        "tck-id-intro-sparkplug-host-state",
        _HOST,
        _MUST,
        None,
        "A Host Application announces its own online and offline status with STATE messages.",
    ),
    (
        "tck-id-intro-group-id-string",
        _EDGE,
        _MUST,
        None,
        "The Group ID is a UTF-8 string carried as a level of the Sparkplug topic.",
    ),
    (
        "tck-id-intro-group-id-chars",
        _EDGE,
        _MUST,
        None,
        "The Group ID holds only characters MQTT permits inside a topic string.",
    ),
    (
        "tck-id-intro-edge-node-id-string",
        _EDGE,
        _MUST,
        None,
        "The Edge Node ID is a UTF-8 string carried as a level of the Sparkplug topic.",
    ),
    (
        "tck-id-intro-edge-node-id-chars",
        _EDGE,
        _MUST,
        None,
        "The Edge Node ID holds only characters MQTT permits inside a topic string.",
    ),
    (
        "tck-id-intro-device-id-string",
        _EDGE,
        _MUST,
        None,
        "The Device ID is a UTF-8 string carried as a level of the Sparkplug topic.",
    ),
    (
        "tck-id-intro-device-id-chars",
        _EDGE,
        _MUST,
        None,
        "The Device ID holds only characters MQTT permits inside a topic string.",
    ),
    (
        "tck-id-intro-edge-node-id-uniqueness",
        _EDGE,
        _MUST,
        _DEP,
        "The Edge Node Descriptor is unique among every edge node of the infrastructure.",
    ),
    # ------------------------------------------------------------ 2 Principles
    (
        "tck-id-principles-rbe-recommended",
        _EDGE,
        _SHOULD,
        None,
        "An edge node reports by exception rather than on a timer.",
    ),
    (
        "tck-id-principles-birth-certificates-order",
        _EDGE,
        _MUST,
        None,
        "A birth certificate is the first message an edge node or a host publishes.",
    ),
    (
        "tck-id-principles-persistence-clean-session-311",
        _EDGE,
        _MUST,
        _TRN,
        "Over MQTT 3.1.1 the edge node's CONNECT sets the clean-session flag.",
    ),
    (
        "tck-id-principles-persistence-clean-session-50",
        _EDGE,
        _MUST,
        _TRN,
        "Over MQTT 5.0 the edge node's CONNECT sets clean start and a zero session expiry.",
    ),
    # ------------------------------------------------------------ 3 Components
    (
        "tck-id-components-ph-state",
        _HOST,
        _MUST,
        None,
        "A Host Application uses STATE to say whether it is online at any moment.",
    ),
    # ---------------------------------------------------------------- 4 Topics
    (
        "tck-id-topic-structure",
        _EDGE,
        _MUST,
        None,
        "Every Sparkplug client addresses messages with the fixed topic namespace structure.",
    ),
    (
        "tck-id-topic-structure-namespace-a",
        _EDGE,
        _MUST,
        None,
        "The namespace level of a Sparkplug B topic is the constant spBv1.0.",
    ),
    (
        "tck-id-topic-structure-namespace-valid-group-id",
        _EDGE,
        _MUST,
        None,
        "The Group ID is a UTF-8 string that excludes plus, forward slash, and hash.",
    ),
    (
        "tck-id-topic-structure-namespace-unique-edge-node-descriptor",
        _EDGE,
        _MUST,
        _DEP,
        "No two edge nodes in the infrastructure share a group and edge-node id pair.",
    ),
    (
        "tck-id-topic-structure-namespace-valid-edge-node-id",
        _EDGE,
        _MUST,
        None,
        "The Edge Node ID is a UTF-8 string that excludes plus, forward slash, and hash.",
    ),
    (
        "tck-id-topic-structure-namespace-valid-device-id",
        _EDGE,
        _MUST,
        None,
        "The Device ID is a UTF-8 string that excludes plus, forward slash, and hash.",
    ),
    (
        "tck-id-topic-structure-namespace-unique-device-id",
        _EDGE,
        _MUST,
        None,
        "No two devices reported by one edge node share a Device ID.",
    ),
    (
        "tck-id-topic-structure-namespace-duplicate-device-id-across-edge-node",
        _EDGE,
        _MAY,
        _DEP,
        "Two different edge nodes may report devices under the same Device ID.",
    ),
    (
        "tck-id-topic-structure-namespace-device-id-associated-message-types",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH, DDEATH, DDATA, or DCMD topic carries a device id level.",
    ),
    (
        "tck-id-topic-structure-namespace-device-id-non-associated-message-types",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH, NDEATH, NDATA, NCMD, or STATE topic carries no device id level.",
    ),
    (
        "tck-id-topics-nbirth-topic",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH is addressed as namespace, group id, NBIRTH, edge node id.",
    ),
    (
        "tck-id-topics-nbirth-mqtt",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-nbirth-seq-num",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH payload carries a sequence number whose value is zero.",
    ),
    (
        "tck-id-topics-nbirth-timestamp",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH carries the instant the edge node sent it.",
    ),
    (
        "tck-id-topics-nbirth-metric-reqs",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH declares every metric the edge node will ever report.",
    ),
    (
        "tck-id-topics-nbirth-metrics",
        _EDGE,
        _MUST,
        None,
        "Each NBIRTH metric carries at least a name, a datatype, and a value.",
    ),
    (
        "tck-id-topics-nbirth-templates",
        _EDGE,
        _MUST,
        _TPL,
        "Template definitions used anywhere below this edge node appear in its NBIRTH.",
    ),
    (
        "tck-id-topics-nbirth-bdseq-included",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH payload carries a bdSeq metric.",
    ),
    (
        "tck-id-topics-nbirth-bdseq-matching",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH bdSeq equals the bdSeq in the will registered at the same CONNECT.",
    ),
    (
        "tck-id-topics-nbirth-bdseq-increment",
        _EDGE,
        _MUST,
        None,
        "bdSeq opens at zero and advances by one for each new CONNECT.",
    ),
    (
        "tck-id-topics-nbirth-rebirth-metric",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH carries a boolean Node Control/Rebirth metric whose value is false.",
    ),
    (
        "tck-id-topics-ndata-topic",
        _EDGE,
        _MUST,
        None,
        "An NDATA is addressed as namespace, group id, NDATA, edge node id.",
    ),
    (
        "tck-id-topics-ndata-mqtt",
        _EDGE,
        _MUST,
        None,
        "An NDATA goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-ndata-seq-num",
        _EDGE,
        _MUST,
        None,
        "An NDATA sequence number is one above the edge node's previous message.",
    ),
    (
        "tck-id-topics-ndata-timestamp",
        _EDGE,
        _MUST,
        None,
        "An NDATA carries the instant the edge node sent it.",
    ),
    (
        "tck-id-topics-ndata-payload",
        _EDGE,
        _MUST,
        None,
        "An NDATA carries the node metrics that changed since the last NBIRTH or NDATA.",
    ),
    (
        "tck-id-topics-ndeath-topic",
        _EDGE,
        _MUST,
        None,
        "An NDEATH is addressed as namespace, group id, NDEATH, edge node id.",
    ),
    (
        "tck-id-topics-ndeath-payload",
        _EDGE,
        _MUST,
        None,
        "An NDEATH payload carries the bdSeq metric and nothing else.",
    ),
    (
        "tck-id-topics-ndeath-seq",
        _EDGE,
        _MUST,
        None,
        "An NDEATH payload carries no sequence number.",
    ),
    (
        "tck-id-topics-ncmd-topic",
        _EDGE,
        _MUST,
        None,
        "An NCMD is addressed as namespace, group id, NCMD, edge node id.",
    ),
    (
        "tck-id-topics-ncmd-mqtt",
        _HOST,
        _MUST,
        None,
        "An NCMD goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-ncmd-timestamp",
        _HOST,
        _MUST,
        None,
        "An NCMD carries the instant the host's client sent it.",
    ),
    (
        "tck-id-topics-ncmd-payload",
        _HOST,
        _MUST,
        None,
        "An NCMD carries the metrics to be written on the edge node.",
    ),
    (
        "tck-id-topics-dbirth-topic",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH is addressed as namespace, group id, DBIRTH, edge node id, device id.",
    ),
    (
        "tck-id-topics-dbirth-mqtt",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-dbirth-seq",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH sequence number is one above the edge node's previous message.",
    ),
    (
        "tck-id-topics-dbirth-timestamp",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH carries the instant the edge node sent it.",
    ),
    (
        "tck-id-topics-dbirth-metric-reqs",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH declares every metric this device will ever report.",
    ),
    (
        "tck-id-topics-dbirth-metrics",
        _EDGE,
        _MUST,
        None,
        "Each DBIRTH metric carries at least a name, a datatype, and a value.",
    ),
    (
        "tck-id-topics-ddata-topic",
        _EDGE,
        _MUST,
        None,
        "A DDATA is addressed as namespace, group id, DDATA, edge node id, device id.",
    ),
    (
        "tck-id-topics-ddata-mqtt",
        _EDGE,
        _MUST,
        None,
        "A DDATA goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-ddata-seq-num",
        _EDGE,
        _MUST,
        None,
        "A DDATA sequence number is one above the edge node's previous message.",
    ),
    (
        "tck-id-topics-ddata-timestamp",
        _EDGE,
        _MUST,
        None,
        "A DDATA carries the instant the edge node sent it.",
    ),
    (
        "tck-id-topics-ddata-payload",
        _EDGE,
        _MUST,
        None,
        "A DDATA carries the device metrics that changed since the last DBIRTH or DDATA.",
    ),
    (
        "tck-id-topics-ddeath-topic",
        _EDGE,
        _MUST,
        None,
        "A DDEATH is addressed as namespace, group id, DDEATH, edge node id, device id.",
    ),
    (
        "tck-id-topics-ddeath-mqtt",
        _EDGE,
        _MUST,
        None,
        "A DDEATH goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-ddeath-seq-num",
        _EDGE,
        _MUST,
        None,
        "A DDEATH sequence number is one above the edge node's previous message.",
    ),
    (
        "tck-id-topics-dcmd-topic",
        _EDGE,
        _MUST,
        None,
        "A DCMD is addressed as namespace, group id, DCMD, edge node id, device id.",
    ),
    (
        "tck-id-topics-dcmd-mqtt",
        _HOST,
        _MUST,
        None,
        "A DCMD goes out at QoS 0 with the retain flag clear.",
    ),
    (
        "tck-id-topics-dcmd-timestamp",
        _HOST,
        _MUST,
        None,
        "A DCMD carries the instant the host's client sent it.",
    ),
    (
        "tck-id-topics-dcmd-payload",
        _HOST,
        _MUST,
        None,
        "A DCMD carries the metrics to be written on the device.",
    ),
    (
        "tck-id-host-topic-phid-birth-message",
        _HOST,
        _MUST,
        None,
        "The first message a Host Application publishes is its birth certificate.",
    ),
    (
        "tck-id-host-topic-phid-birth-qos",
        _HOST,
        _MUST,
        None,
        "The Host Application birth certificate goes out at QoS 1.",
    ),
    (
        "tck-id-host-topic-phid-birth-retain",
        _HOST,
        _MUST,
        None,
        "The Host Application birth certificate goes out with the retain flag set.",
    ),
    (
        "tck-id-host-topic-phid-birth-topic",
        _HOST,
        _MUST,
        None,
        "The Host Application birth is addressed as spBv1.0, STATE, host id.",
    ),
    (
        "tck-id-host-topic-phid-birth-sub-required",
        _HOST,
        _MUST,
        None,
        "A Host Application subscribes to its own STATE topic and the namespace on connect.",
    ),
    (
        "tck-id-host-topic-phid-birth-required",
        _HOST,
        _MUST,
        None,
        "A Host Application publishes its birth once those subscriptions are in place.",
    ),
    (
        "tck-id-host-topic-phid-birth-payload",
        _HOST,
        _MUST,
        None,
        "The Host Application birth payload is JSON carrying an online flag and a timestamp.",
    ),
    (
        "tck-id-host-topic-phid-birth-payload-timestamp",
        _HOST,
        _MUST,
        None,
        "The birth timestamp repeats the one in the will of the preceding CONNECT.",
    ),
    (
        "tck-id-host-topic-phid-death-qos",
        _HOST,
        _MUST,
        None,
        "The Host Application death certificate goes out at QoS 1.",
    ),
    (
        "tck-id-host-topic-phid-death-retain",
        _HOST,
        _MUST,
        None,
        "The Host Application death certificate goes out with the retain flag set.",
    ),
    (
        "tck-id-host-topic-phid-death-topic",
        _HOST,
        _MUST,
        None,
        "The Host Application death is addressed as spBv1.0, STATE, host id.",
    ),
    (
        "tck-id-host-topic-phid-death-required",
        _HOST,
        _MUST,
        None,
        "A Host Application registers a will in its CONNECT.",
    ),
    (
        "tck-id-host-topic-phid-death-payload",
        _HOST,
        _MUST,
        None,
        "The STATE death payload is JSON carrying a false online flag and a timestamp.",
    ),
    (
        "tck-id-host-topic-phid-death-payload-timestamp-connect",
        _HOST,
        _MUST,
        None,
        "The will's death timestamp is the UTC instant of the CONNECT that registered it.",
    ),
    (
        "tck-id-host-topic-phid-death-payload-timestamp-disconnect-clean",
        _HOST,
        _MUST,
        None,
        "A host disconnecting with a DISCONNECT packet publishes its death first.",
    ),
    (
        "tck-id-host-topic-phid-death-payload-timestamp-disconnect-with-no-disconnect-packet",
        _HOST,
        _MUST,
        None,
        "A host dropping the connection without a DISCONNECT publishes its death first.",
    ),
    # -------------------------------------------------- 5 Operational Behavior
    (
        "tck-id-case-sensitivity-sparkplug-ids",
        _EDGE,
        _SHOULD,
        None,
        "Two Sparkplug ids on one edge node do not differ only by letter case.",
    ),
    (
        "tck-id-case-sensitivity-metric-names",
        _EDGE,
        _SHOULD,
        None,
        "Two metric names published by one edge node do not differ only by letter case.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-clean-session-311",
        _HOST,
        _MUST,
        _TRN,
        "A Host Application on MQTT 3.1.1 sets the clean-session flag in its CONNECT.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-clean-session-50",
        _HOST,
        _MUST,
        _TRN,
        "A Host Application on MQTT 5.0 sets clean start and a zero session expiry.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-subscription",
        _HOST,
        _MUST,
        None,
        "A Host Application subscribes before publishing its own STATE message.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-state-publish",
        _HOST,
        _MUST,
        None,
        "A Host Application publishes STATE once its session and subscriptions are up.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-state-publish-payload",
        _HOST,
        _MUST,
        None,
        "The Host Application STATE birth payload is JSON with an online flag and a timestamp.",
    ),
    (
        "tck-id-message-flow-phid-sparkplug-state-publish-payload-timestamp",
        _HOST,
        _MUST,
        None,
        "That STATE birth timestamp repeats the one from the preceding CONNECT will.",
    ),
    (
        "tck-id-message-flow-hid-sparkplug-state-message-delivered",
        _HOST,
        _MUST,
        None,
        "A Host Application seeing a false online flag on its own id republishes its birth.",
    ),
    (
        "tck-id-message-flow-edge-node-ncmd-subscribe",
        _EDGE,
        _MUST,
        _TRN,
        "An edge node subscribes to its own NCMD topic.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-connect",
        _EDGE,
        _MUST,
        None,
        "An edge node establishes its MQTT session before publishing any birth.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message",
        _EDGE,
        _MUST,
        None,
        "An edge node's CONNECT carries a will message.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message-topic",
        _EDGE,
        _MUST,
        None,
        "The will is addressed as spBv1.0, group id, NDEATH, edge node id.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message-payload",
        _EDGE,
        _MUST,
        None,
        "The will payload is a Sparkplug protobuf-encoded payload.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message-payload-bdSeq",
        _EDGE,
        _MUST,
        None,
        "The will carries a bdSeq metric of datatype Int64, one above the previous CONNECT and "
        "returning to zero after 255.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message-qos",
        _EDGE,
        _MUST,
        None,
        "The will is registered at QoS 1.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-will-message-will-retained",
        _EDGE,
        _MUST,
        None,
        "The will is registered with the retain flag clear.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-phid-wait",
        _EDGE,
        _MUST,
        None,
        "An edge node configured for a Primary Host waits for it to be online before birthing.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-phid-wait-id",
        _EDGE,
        _MUST,
        None,
        "Such an edge node matches the host id in the STATE topic against its configured one.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-phid-wait-online",
        _EDGE,
        _MUST,
        None,
        "Such an edge node requires a true online flag in the STATE payload.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-phid-wait-timestamp",
        _EDGE,
        _MUST,
        None,
        "Such an edge node requires the STATE timestamp not to move backwards.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-topic",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH is addressed as spBv1.0, group id, NBIRTH, edge node id.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-payload",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH payload is a Sparkplug protobuf-encoded payload.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-payload-bdSeq",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH carries a bdSeq metric of datatype Int64 holding the CONNECT's value.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-qos",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH is published at QoS 0.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-retained",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH is published with the retain flag clear.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-nbirth-payload-seq",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH payload carries a sequence number inside the byte range zero to 255.",
    ),
    (
        "tck-id-message-flow-edge-node-birth-publish-phid-offline",
        _EDGE,
        _MUST,
        None,
        "An edge node told its Primary Host is offline publishes NDEATH, leaves, and starts over.",
    ),
    (
        "tck-id-operational-behavior-edge-node-intentional-disconnect-ndeath",
        _EDGE,
        _MUST,
        None,
        "An edge node closing its own connection publishes an NDEATH before it goes.",
    ),
    (
        "tck-id-operational-behavior-edge-node-intentional-disconnect-packet",
        _EDGE,
        _MAY,
        _TRN,
        "A DISCONNECT packet may follow that NDEATH.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-node-offline",
        _HOST,
        _MUST,
        None,
        "A host receiving an NDEATH marks that edge node offline at its own UTC time.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-node-tags-stale",
        _HOST,
        _MUST,
        None,
        "A host receiving an NDEATH marks that node's birthed metrics stale.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-devices-offline",
        _HOST,
        _MUST,
        None,
        "A host receiving an NDEATH marks that node's devices offline.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-devices-tags-stale",
        _HOST,
        _MUST,
        None,
        "A host receiving an NDEATH marks those devices' birthed metrics stale.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-offline",
        _EDGE,
        _MUST,
        None,
        "An edge node leaves the server when its Primary Host reports itself offline.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-offline-reconnect",
        _EDGE,
        _MUST,
        None,
        "Having left for that reason, the edge node tries the next server in its list.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-offline-timestamp",
        _EDGE,
        _MUST,
        None,
        "An edge node ignores an offline STATE message whose timestamp is stale.",
    ),
    (
        "tck-id-message-flow-device-dcmd-subscribe",
        _EDGE,
        _MUST,
        _TRN,
        "A device that accepts writes has its edge node subscribe to the device's DCMD topic.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-nbirth-wait",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH follows an NBIRTH sent in the same session.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-topic",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH is addressed as spBv1.0, group id, DBIRTH, edge node id, device id.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-match-edge-node-topic",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH topic repeats the group id and edge node id of the preceding NBIRTH.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-payload",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH payload is a Sparkplug protobuf-encoded payload.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-qos",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH is published at QoS 0.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-retained",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH is published with the retain flag clear.",
    ),
    (
        "tck-id-message-flow-device-birth-publish-dbirth-payload-seq",
        _EDGE,
        _MUST,
        None,
        "The DBIRTH sequence number is inside the byte range and one above the previous message.",
    ),
    (
        "tck-id-operational-behavior-device-ddeath",
        _EDGE,
        _MUST,
        None,
        "An edge node that loses a device publishes a DDEATH on the device's behalf.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ddeath-devices-offline",
        _HOST,
        _MUST,
        None,
        "A host receiving a DDEATH marks that device offline at the payload timestamp.",
    ),
    (
        "tck-id-operational-behavior-edge-node-termination-host-action-ddeath-devices-tags-stale",
        _HOST,
        _MUST,
        None,
        "A host receiving a DDEATH marks that device's birthed metrics stale.",
    ),
    (
        "tck-id-operational-behavior-host-reordering-param",
        _HOST,
        _SHOULD,
        None,
        "A Host Application offers a configurable reorder timeout.",
    ),
    (
        "tck-id-operational-behavior-host-reordering-start",
        _HOST,
        _MUST,
        None,
        "A host with that timeout starts a timer on an out-of-order sequence number.",
    ),
    (
        "tck-id-operational-behavior-host-reordering-rebirth",
        _HOST,
        _MUST,
        None,
        "A host whose reorder timer expires requests a rebirth.",
    ),
    (
        "tck-id-operational-behavior-host-reordering-success",
        _HOST,
        _MUST,
        None,
        "A host that receives the missing messages in time cancels the timer.",
    ),
    (
        "tck-id-operational-behavior-primary-application-state-with-multiple-servers-state-subs",
        _HOST,
        _MUST,
        _PHI,
        "A Primary Host across several servers publishes its STATE birth on each of them.",
    ),
    (
        "tck-id-operational-behavior-primary-application-state-with-multiple-servers-state",
        _HOST,
        _MUST,
        _PHI,
        "A Primary Host republishes its STATE birth on every new session with a server.",
    ),
    (
        "tck-id-operational-behavior-primary-application-state-with-multiple-servers-single-server",
        _EDGE,
        _MUST,
        None,
        "An edge node holds a connection to at most one server at a time.",
    ),
    (
        "tck-id-operational-behavior-primary-application-state-with-multiple-servers-walk",
        _EDGE,
        _MUST,
        None,
        "An edge node whose Primary Host goes offline moves to the next available server.",
    ),
    (
        "tck-id-operational-behavior-edge-node-birth-sequence-wait",
        _EDGE,
        _MUST,
        None,
        "An edge node holds its birth sequence until it sees an online STATE message.",
    ),
    (
        "tck-id-operational-behavior-host-application-host-id",
        _HOST,
        _MUST,
        _DEP,
        "The Sparkplug host id is unique across the infrastructure.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-will",
        _HOST,
        _MUST,
        None,
        "A Host Application's CONNECT carries a will message.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-will-topic",
        _HOST,
        _MUST,
        None,
        "That will is addressed as spBv1.0, STATE, host id.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-will-payload",
        _HOST,
        _MUST,
        None,
        "That will payload is JSON with a false online flag and a timestamp.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-will-qos",
        _HOST,
        _MUST,
        None,
        "That will is registered at QoS 1.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-will-retained",
        _HOST,
        _MUST,
        None,
        "That will is registered with the retain flag set.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-birth",
        _HOST,
        _MUST,
        None,
        "A Host Application publishes its birth immediately after connecting.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-birth-topic",
        _HOST,
        _MUST,
        None,
        "That birth is addressed as spBv1.0, STATE, host id.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-birth-payload",
        _HOST,
        _MUST,
        None,
        "That birth payload is JSON with a true online flag and a timestamp.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-birth-qos",
        _HOST,
        _MUST,
        None,
        "That birth is published at QoS 1.",
    ),
    (
        "tck-id-operational-behavior-host-application-connect-birth-retained",
        _HOST,
        _MUST,
        None,
        "That birth is published with the retain flag set.",
    ),
    (
        "tck-id-operational-behavior-host-application-multi-server-timestamp",
        _HOST,
        _MUST,
        _PHI,
        "A Host Application tracks a STATE timestamp per server.",
    ),
    (
        "tck-id-operational-behavior-host-application-termination",
        _HOST,
        _MUST,
        None,
        "A Host Application closing its own connection publishes a death message.",
    ),
    (
        "tck-id-operational-behavior-host-application-death-topic",
        _HOST,
        _MUST,
        None,
        "That death is addressed as spBv1.0, STATE, host id.",
    ),
    (
        "tck-id-operational-behavior-host-application-death-payload",
        _HOST,
        _MUST,
        None,
        "That death payload is JSON with a false online flag and a timestamp.",
    ),
    (
        "tck-id-operational-behavior-host-application-death-qos",
        _HOST,
        _MUST,
        None,
        "That death is published at QoS 1.",
    ),
    (
        "tck-id-operational-behavior-host-application-death-retained",
        _HOST,
        _MUST,
        None,
        "That death is published with the retain flag set.",
    ),
    (
        "tck-id-operational-behavior-host-application-disconnect-intentional",
        _HOST,
        _MAY,
        _TRN,
        "A DISCONNECT packet may follow that death message.",
    ),
    (
        "tck-id-operational-behavior-data-publish-nbirth",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH declares every node metric the session will ever publish.",
    ),
    (
        "tck-id-operational-behavior-data-publish-nbirth-values",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH metric holds its current value, or is flagged null with no value present.",
    ),
    (
        "tck-id-operational-behavior-data-publish-nbirth-change",
        _EDGE,
        _SHOULD,
        None,
        "An NDATA goes out only when a node metric changes.",
    ),
    (
        "tck-id-operational-behavior-data-publish-nbirth-order",
        _EDGE,
        _MUST,
        None,
        "Non-historical metric values in an NBIRTH or NDATA appear in chronological order.",
    ),
    (
        "tck-id-operational-behavior-data-publish-dbirth",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH declares every metric that device will ever publish in the session.",
    ),
    (
        "tck-id-operational-behavior-data-publish-dbirth-values",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH metric holds its current value, or is flagged null with no value present.",
    ),
    (
        "tck-id-operational-behavior-data-publish-dbirth-change",
        _EDGE,
        _SHOULD,
        None,
        "A DDATA goes out only when a device metric changes.",
    ),
    (
        "tck-id-operational-behavior-data-publish-dbirth-order",
        _EDGE,
        _MUST,
        None,
        "Non-historical metric values in a DBIRTH or DDATA appear in chronological order.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-name",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH carries a metric named Node Control/Rebirth.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-name-aliases",
        _EDGE,
        _MUST,
        None,
        "An edge node using aliases gives the Node Control/Rebirth metric no alias in its NBIRTH.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-datatype",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH's Node Control/Rebirth metric has the Boolean datatype.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-value",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH's Node Control/Rebirth metric holds the value false.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-rebirth-verb",
        _HOST,
        _MUST,
        None,
        "A rebirth request travels as an NCMD.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-rebirth-name",
        _HOST,
        _MUST,
        None,
        "A rebirth request names the metric Node Control/Rebirth.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-rebirth-value",
        _HOST,
        _MUST,
        None,
        "A rebirth request carries the value true.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-action-1",
        _EDGE,
        _MUST,
        None,
        "An edge node given a rebirth request stops sending data messages at once.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-action-2",
        _EDGE,
        _MUST,
        None,
        "It then sends a complete birth sequence: the NBIRTH and every DBIRTH.",
    ),
    (
        "tck-id-operational-behavior-data-commands-rebirth-action-3",
        _EDGE,
        _MUST,
        None,
        "That NBIRTH repeats the bdSeq value from the will of the current CONNECT.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-verb",
        _HOST,
        _MUST,
        None,
        "A node-level command travels as an NCMD.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-metric-name",
        _HOST,
        _SHOULD,
        None,
        "An NCMD names a metric the node's NBIRTH declared.",
    ),
    (
        "tck-id-operational-behavior-data-commands-ncmd-metric-value",
        _HOST,
        _MUST,
        None,
        "An NCMD carries a value compatible with the metric it writes.",
    ),
    (
        "tck-id-operational-behavior-data-commands-dcmd-verb",
        _HOST,
        _MUST,
        None,
        "A device-level command travels as a DCMD.",
    ),
    (
        "tck-id-operational-behavior-data-commands-dcmd-metric-name",
        _HOST,
        _SHOULD,
        None,
        "A DCMD names a metric the device's DBIRTH declared.",
    ),
    (
        "tck-id-operational-behavior-data-commands-dcmd-metric-value",
        _HOST,
        _MUST,
        None,
        "A DCMD carries a value compatible with the metric it writes.",
    ),
    # -------------------------------------------------------------- 6 Payloads
    (
        "tck-id-payloads-timestamp-in-UTC",
        _EDGE,
        _MUST,
        None,
        "The payload timestamp is a UTC reading.",
    ),
    (
        "tck-id-payloads-sequence-num-always-included",
        _EDGE,
        _MUST,
        None,
        "Every message from an edge node except an NDEATH carries a sequence number.",
    ),
    (
        "tck-id-payloads-sequence-num-req-nbirth",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH sequence number lies inside the byte range zero to 255.",
    ),
    (
        "tck-id-payloads-sequence-num-incrementing",
        _EDGE,
        _MUST,
        None,
        "Sequence numbers after an NBIRTH rise by one and return to zero after 255.",
    ),
    (
        "tck-id-payloads-name-requirement",
        _EDGE,
        _MUST,
        None,
        "A metric carries its name unless the edge node is using aliases.",
    ),
    (
        "tck-id-payloads-alias-uniqueness",
        _EDGE,
        _MUST,
        None,
        "An alias given at birth is unique across the edge node's whole metric set.",
    ),
    (
        "tck-id-payloads-alias-birth-requirement",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH or DBIRTH metric carries both its name and its alias.",
    ),
    (
        "tck-id-payloads-alias-data-cmd-requirement",
        _EDGE,
        _MUST,
        None,
        "An NDATA, DDATA, NCMD, or DCMD metric carries only the alias, with the name left out.",
    ),
    (
        "tck-id-payloads-name-birth-data-requirement",
        _EDGE,
        _MUST,
        None,
        "Every metric in an NBIRTH, DBIRTH, NDATA, or DDATA carries a timestamp.",
    ),
    (
        "tck-id-payloads-name-cmd-requirement",
        _HOST,
        _MAY,
        None,
        "A metric in an NCMD or DCMD may carry a timestamp.",
    ),
    (
        "tck-id-payloads-metric-timestamp-in-UTC",
        _EDGE,
        _MUST,
        None,
        "The metric timestamp is a UTC reading.",
    ),
    (
        "tck-id-payloads-metric-datatype-value-type",
        _EDGE,
        _MUST,
        None,
        "The datatype field is encoded as an unsigned 32-bit integer.",
    ),
    (
        "tck-id-payloads-metric-datatype-value",
        _EDGE,
        _MUST,
        None,
        "The datatype is one of the values the payload definition enumerates.",
    ),
    (
        "tck-id-payloads-metric-datatype-req",
        _EDGE,
        _MUST,
        None,
        "Each metric in an NBIRTH or DBIRTH carries its datatype.",
    ),
    (
        "tck-id-payloads-metric-datatype-not-req",
        _EDGE,
        _SHOULD,
        None,
        "A metric in an NDATA, NCMD, DDATA, or DCMD leaves the datatype out.",
    ),
    (
        "tck-id-payloads-propertyset-keys-array-size",
        _EDGE,
        _MUST,
        None,
        "A PropertySet holds as many keys as it holds values.",
    ),
    (
        "tck-id-payloads-propertyset-values-array-size",
        _EDGE,
        _MUST,
        None,
        "A PropertySet holds as many values as it holds keys.",
    ),
    (
        "tck-id-payloads-metric-propertyvalue-type-type",
        _EDGE,
        _MUST,
        None,
        "A property value's type field is encoded as an unsigned 32-bit integer.",
    ),
    (
        "tck-id-payloads-metric-propertyvalue-type-value",
        _EDGE,
        _MUST,
        None,
        "A property value's type is one of the enumerated datatypes.",
    ),
    (
        "tck-id-payloads-metric-propertyvalue-type-req",
        _EDGE,
        _MUST,
        None,
        "A property value definition in an NBIRTH or DBIRTH carries its type.",
    ),
    (
        "tck-id-payloads-propertyset-quality-value-type",
        _EDGE,
        _MUST,
        None,
        "The Quality property's type field is the signed 32-bit integer code.",
    ),
    (
        "tck-id-payloads-propertyset-quality-value-value",
        _EDGE,
        _MUST,
        None,
        "The Quality property holds one of the codes 0, 192, or 500.",
    ),
    (
        "tck-id-payloads-dataset-column-size",
        _EDGE,
        _MUST,
        _TPL,
        "A DataSet's column count is an unsigned 64-bit integer.",
    ),
    (
        "tck-id-payloads-dataset-column-num-headers",
        _EDGE,
        _MUST,
        _TPL,
        "A DataSet holds as many column headers as it holds types.",
    ),
    (
        "tck-id-payloads-dataset-types-def",
        _EDGE,
        _MUST,
        _TPL,
        "A DataSet's types are unsigned 32-bit integers naming the column datatypes.",
    ),
    (
        "tck-id-payloads-dataset-types-num",
        _EDGE,
        _MUST,
        _TPL,
        "A DataSet holds as many types as it holds columns.",
    ),
    (
        "tck-id-payloads-dataset-types-type",
        _EDGE,
        _MUST,
        _TPL,
        "Each DataSet type entry is an unsigned 32-bit integer.",
    ),
    (
        "tck-id-payloads-dataset-types-value",
        _EDGE,
        _MUST,
        _TPL,
        "Each DataSet type entry is one of the enumerated datatypes.",
    ),
    (
        "tck-id-payloads-dataset-parameter-type-req",
        _EDGE,
        _MUST,
        _TPL,
        "Every DataSet carries its types array.",
    ),
    (
        "tck-id-payloads-template-dataset-value",
        _EDGE,
        _MUST,
        _TPL,
        "A template DataSet value uses one of the permitted protobuf scalar types.",
    ),
    (
        "tck-id-payloads-template-definition-nbirth-only",
        _EDGE,
        _MUST,
        _TPL,
        "Template definitions appear only in NBIRTH messages.",
    ),
    (
        "tck-id-payloads-template-definition-is-definition",
        _EDGE,
        _MUST,
        _TPL,
        "A template definition sets its is-definition flag true.",
    ),
    (
        "tck-id-payloads-template-definition-ref",
        _EDGE,
        _MUST,
        _TPL,
        "A template definition leaves the template reference field out.",
    ),
    (
        "tck-id-payloads-template-definition-members",
        _EDGE,
        _MUST,
        _TPL,
        "A template definition lists every member its instances will ever carry.",
    ),
    (
        "tck-id-payloads-template-definition-nbirth",
        _EDGE,
        _MUST,
        _TPL,
        "Every template instance published has its definition in the NBIRTH.",
    ),
    (
        "tck-id-payloads-template-definition-parameters",
        _EDGE,
        _MUST,
        _TPL,
        "A template definition lists every parameter its instances will carry.",
    ),
    (
        "tck-id-payloads-template-definition-parameters-default",
        _EDGE,
        _MAY,
        _TPL,
        "A template definition may give default values for its parameters.",
    ),
    (
        "tck-id-payloads-template-instance-is-definition",
        _EDGE,
        _MUST,
        _TPL,
        "A template instance sets its is-definition flag false.",
    ),
    (
        "tck-id-payloads-template-instance-ref",
        _EDGE,
        _MUST,
        _TPL,
        "A template instance names the definition it refers to.",
    ),
    (
        "tck-id-payloads-template-instance-members",
        _EDGE,
        _MUST,
        _TPL,
        "A template instance carries only members its definition declared.",
    ),
    (
        "tck-id-payloads-template-instance-members-birth",
        _EDGE,
        _MUST,
        _TPL,
        "A template instance in a birth carries every member of its definition.",
    ),
    (
        "tck-id-payloads-template-instance-members-data",
        _EDGE,
        _MAY,
        _TPL,
        "A template instance in a data message may carry a subset of members.",
    ),
    (
        "tck-id-payloads-template-instance-parameters",
        _EDGE,
        _MAY,
        _TPL,
        "A template instance may carry values for its definition's parameters.",
    ),
    (
        "tck-id-payloads-template-version",
        _EDGE,
        _MUST,
        _TPL,
        "A template version, when present, is a UTF-8 string.",
    ),
    (
        "tck-id-payloads-template-ref-definition",
        _EDGE,
        _MUST,
        _TPL,
        "The template reference is absent on a definition.",
    ),
    (
        "tck-id-payloads-template-ref-instance",
        _EDGE,
        _MUST,
        _TPL,
        "The template reference on an instance is the definition's name.",
    ),
    (
        "tck-id-payloads-template-is-definition",
        _EDGE,
        _MUST,
        _TPL,
        "Every template definition and instance carries the is-definition flag.",
    ),
    (
        "tck-id-payloads-template-is-definition-definition",
        _EDGE,
        _MUST,
        _TPL,
        "The is-definition flag is true on a definition.",
    ),
    (
        "tck-id-payloads-template-is-definition-instance",
        _EDGE,
        _MUST,
        _TPL,
        "The is-definition flag is false on an instance.",
    ),
    (
        "tck-id-payloads-template-parameter-name-required",
        _EDGE,
        _MUST,
        _TPL,
        "Every template parameter definition carries a name.",
    ),
    (
        "tck-id-payloads-template-parameter-name-type",
        _EDGE,
        _MUST,
        _TPL,
        "A template parameter name is a UTF-8 string.",
    ),
    (
        "tck-id-payloads-template-parameter-value-type",
        _EDGE,
        _MUST,
        _TPL,
        "A template parameter's type field is an unsigned 32-bit integer.",
    ),
    (
        "tck-id-payloads-template-parameter-type-value",
        _EDGE,
        _MUST,
        _TPL,
        "A template parameter's type is one of the enumerated datatypes.",
    ),
    (
        "tck-id-payloads-template-parameter-type-req",
        _EDGE,
        _MUST,
        _TPL,
        "A template parameter definition in a birth carries its type.",
    ),
    (
        "tck-id-payloads-template-parameter-value",
        _EDGE,
        _MUST,
        _TPL,
        "A template parameter value uses one of the permitted protobuf scalar types.",
    ),
    (
        "tck-id-payloads-nbirth-timestamp",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH payload carries the instant it was published.",
    ),
    (
        "tck-id-payloads-nbirth-edge-node-descriptor",
        _EDGE,
        _MUST,
        _DEP,
        "Every Edge Node Descriptor in the infrastructure is unique.",
    ),
    (
        "tck-id-payloads-nbirth-seq",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH carries a sequence number inside the byte range zero to 255.",
    ),
    ("tck-id-payloads-nbirth-bdseq", _EDGE, _MUST, None, "An NBIRTH carries a bdSeq metric."),
    (
        "tck-id-payloads-nbirth-bdseq-repeat",
        _EDGE,
        _MUST,
        None,
        "The NBIRTH bdSeq repeats the value sent in the preceding CONNECT will.",
    ),
    (
        "tck-id-payloads-nbirth-rebirth-req",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH carries a Node Control/Rebirth metric holding false.",
    ),
    ("tck-id-payloads-nbirth-qos", _EDGE, _MUST, None, "An NBIRTH is published at QoS 0."),
    (
        "tck-id-payloads-nbirth-retain",
        _EDGE,
        _MUST,
        None,
        "An NBIRTH is published with the retain flag clear.",
    ),
    (
        "tck-id-payloads-dbirth-timestamp",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH payload carries the instant it was published.",
    ),
    ("tck-id-payloads-dbirth-seq", _EDGE, _MUST, None, "A DBIRTH carries a sequence number."),
    (
        "tck-id-payloads-dbirth-seq-inc",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH sequence number is one above the previous, returning to zero after 255.",
    ),
    (
        "tck-id-payloads-dbirth-order",
        _EDGE,
        _MUST,
        None,
        "Every DBIRTH follows the NBIRTH and precedes any NDATA or DDATA.",
    ),
    ("tck-id-payloads-dbirth-qos", _EDGE, _MUST, None, "A DBIRTH is published at QoS 0."),
    (
        "tck-id-payloads-dbirth-retain",
        _EDGE,
        _MUST,
        None,
        "A DBIRTH is published with the retain flag clear.",
    ),
    (
        "tck-id-payloads-ndata-timestamp",
        _EDGE,
        _MUST,
        None,
        "An NDATA payload carries the instant it was published.",
    ),
    ("tck-id-payloads-ndata-seq", _EDGE, _MUST, None, "An NDATA carries a sequence number."),
    (
        "tck-id-payloads-ndata-seq-inc",
        _EDGE,
        _MUST,
        None,
        "An NDATA sequence number is one above the previous, returning to zero after 255.",
    ),
    (
        "tck-id-payloads-ndata-order",
        _EDGE,
        _MUST,
        None,
        "No NDATA leaves the edge node until the NBIRTH and every DBIRTH have gone out.",
    ),
    ("tck-id-payloads-ndata-qos", _EDGE, _MUST, None, "An NDATA is published at QoS 0."),
    (
        "tck-id-payloads-ndata-retain",
        _EDGE,
        _MUST,
        None,
        "An NDATA is published with the retain flag clear.",
    ),
    (
        "tck-id-payloads-ddata-timestamp",
        _EDGE,
        _MUST,
        None,
        "A DDATA payload carries the instant it was published.",
    ),
    ("tck-id-payloads-ddata-seq", _EDGE, _MUST, None, "A DDATA carries a sequence number."),
    (
        "tck-id-payloads-ddata-seq-inc",
        _EDGE,
        _MUST,
        None,
        "A DDATA sequence number is one above the previous, returning to zero after 255.",
    ),
    (
        "tck-id-payloads-ddata-order",
        _EDGE,
        _MUST,
        None,
        "No DDATA leaves the edge node until the NBIRTH and every DBIRTH have gone out.",
    ),
    ("tck-id-payloads-ddata-qos", _EDGE, _MUST, None, "A DDATA is published at QoS 0."),
    (
        "tck-id-payloads-ddata-retain",
        _EDGE,
        _MUST,
        None,
        "A DDATA is published with the retain flag clear.",
    ),
    (
        "tck-id-payloads-ncmd-timestamp",
        _HOST,
        _MUST,
        None,
        "An NCMD payload carries the instant it was published.",
    ),
    ("tck-id-payloads-ncmd-seq", _HOST, _MUST, None, "An NCMD carries no sequence number."),
    ("tck-id-payloads-ncmd-qos", _HOST, _MUST, None, "An NCMD is published at QoS 0."),
    (
        "tck-id-payloads-ncmd-retain",
        _HOST,
        _MUST,
        None,
        "An NCMD is published with the retain flag clear.",
    ),
    (
        "tck-id-payloads-dcmd-timestamp",
        _HOST,
        _MUST,
        None,
        "A DCMD payload carries the instant it was published.",
    ),
    ("tck-id-payloads-dcmd-seq", _HOST, _MUST, None, "A DCMD carries no sequence number."),
    ("tck-id-payloads-dcmd-qos", _HOST, _MUST, None, "A DCMD is published at QoS 0."),
    (
        "tck-id-payloads-dcmd-retain",
        _HOST,
        _MUST,
        None,
        "A DCMD is published with the retain flag clear.",
    ),
    ("tck-id-payloads-ndeath-seq", _EDGE, _MUST, None, "An NDEATH carries no sequence number."),
    (
        "tck-id-payloads-ndeath-will-message",
        _EDGE,
        _MUST,
        None,
        "The NDEATH is the will registered in the CONNECT packet.",
    ),
    (
        "tck-id-payloads-ndeath-will-message-qos",
        _EDGE,
        _MUST,
        None,
        "The NDEATH will is registered at QoS 1.",
    ),
    (
        "tck-id-payloads-ndeath-will-message-retain",
        _EDGE,
        _MUST,
        None,
        "The NDEATH will is registered with the retain flag clear.",
    ),
    (
        "tck-id-payloads-ndeath-bdseq",
        _EDGE,
        _MUST,
        None,
        "The NDEATH bdSeq is the value the matching NBIRTH will carry.",
    ),
    (
        "tck-id-payloads-ndeath-will-message-publisher",
        _EDGE,
        _SHOULD,
        None,
        "An edge node publishes an NDEATH itself before disconnecting on purpose.",
    ),
    (
        "tck-id-payloads-ndeath-will-message-publisher-disconnect-mqtt311",
        _EDGE,
        _MUST,
        _TRN,
        "On MQTT 3.1.1 that NDEATH precedes the DISCONNECT packet.",
    ),
    (
        "tck-id-payloads-ndeath-will-message-publisher-disconnect-mqtt50",
        _EDGE,
        _MUST,
        _TRN,
        "On MQTT 5.0 the DISCONNECT carries the disconnect-with-will reason code.",
    ),
    (
        "tck-id-payloads-ddeath-timestamp",
        _EDGE,
        _MUST,
        None,
        "A DDEATH payload carries the instant it was published.",
    ),
    ("tck-id-payloads-ddeath-seq", _EDGE, _MUST, None, "A DDEATH carries a sequence number."),
    (
        "tck-id-payloads-ddeath-seq-inc",
        _EDGE,
        _MUST,
        None,
        "A DDEATH sequence number is one above the previous, returning to zero after 255.",
    ),
    (
        "tck-id-payloads-ddeath-seq-number",
        _EDGE,
        _MUST,
        None,
        "The DDEATH sequence number lets a host order it against the rest of the stream.",
    ),
    (
        "tck-id-payloads-state-will-message",
        _HOST,
        _MUST,
        None,
        "A Host Application registers its STATE will in the CONNECT packet.",
    ),
    (
        "tck-id-payloads-state-will-message-qos",
        _HOST,
        _MUST,
        None,
        "That STATE will is registered at QoS 1.",
    ),
    (
        "tck-id-payloads-state-will-message-retain",
        _HOST,
        _MUST,
        None,
        "That STATE will is registered with the retain flag set.",
    ),
    (
        "tck-id-payloads-state-will-message-payload",
        _HOST,
        _MUST,
        None,
        "That STATE will payload is JSON with a false online flag and a timestamp.",
    ),
    (
        "tck-id-payloads-state-subscribe",
        _HOST,
        _MUST,
        None,
        "A Host Application subscribes to its own STATE topic after connecting.",
    ),
    (
        "tck-id-payloads-state-birth",
        _HOST,
        _MUST,
        None,
        "A Host Application then publishes its STATE birth on that topic.",
    ),
    (
        "tck-id-payloads-state-birth-payload",
        _HOST,
        _MUST,
        None,
        "That STATE birth payload is JSON with a true online flag and a timestamp.",
    ),
    # ---------------------------------------------------------- 10 Conformance
    (
        "tck-id-conformance-primary-host",
        _HOST,
        _MUST,
        None,
        "A Host Application publishes STATE messages as its birth and death certificates.",
    ),
    (
        "tck-id-conformance-mqtt-qos0",
        _SERVER,
        _MUST,
        _OTH,
        "A conformant server supports publish and subscribe at QoS 0.",
    ),
    (
        "tck-id-conformance-mqtt-qos1",
        _SERVER,
        _MUST,
        _OTH,
        "A conformant server supports publish and subscribe at QoS 1.",
    ),
    (
        "tck-id-conformance-mqtt-will-messages",
        _SERVER,
        _MUST,
        _OTH,
        "A conformant server supports will messages with retain and QoS 1.",
    ),
    (
        "tck-id-conformance-mqtt-retained",
        _SERVER,
        _MUST,
        _OTH,
        "A conformant server supports the retain flag in full.",
    ),
    (
        "tck-id-conformance-mqtt-aware-basic",
        _SERVER,
        _MUST,
        _OTH,
        "A Sparkplug Aware server meets everything a conformant server meets.",
    ),
    (
        "tck-id-conformance-mqtt-aware-store",
        _SERVER,
        _MUST,
        _OTH,
        "A Sparkplug Aware server stores the NBIRTH and DBIRTH messages passing through it.",
    ),
    (
        "tck-id-conformance-mqtt-aware-nbirth-mqtt-topic",
        _SERVER,
        _MUST,
        _OTH,
        "It republishes each NBIRTH under the sparkplug certificates topic.",
    ),
    (
        "tck-id-conformance-mqtt-aware-nbirth-mqtt-retain",
        _SERVER,
        _MUST,
        _OTH,
        "It republishes that NBIRTH with the retain flag set.",
    ),
    (
        "tck-id-conformance-mqtt-aware-dbirth-mqtt-topic",
        _SERVER,
        _MUST,
        _OTH,
        "It republishes each DBIRTH under the sparkplug certificates topic.",
    ),
    (
        "tck-id-conformance-mqtt-aware-dbirth-mqtt-retain",
        _SERVER,
        _MUST,
        _OTH,
        "It republishes that DBIRTH with the retain flag set.",
    ),
    (
        "tck-id-conformance-mqtt-aware-ndeath-timestamp",
        _SERVER,
        _MAY,
        _OTH,
        "It may restamp an NDEATH, and then uses the UTC instant of delivery.",
    ),
)

#: Every assertion, keyed by the identifier the specification anchors it with.
ASSERTIONS: Mapping[str, Assertion] = {
    row[0]: Assertion(
        assertion_id=row[0], profile=row[1], level=row[2], statement=row[4], exclusion=row[3]
    )
    for row in _ROWS
}


def assertions_for(profile: Profile) -> tuple[Assertion, ...]:
    """Every assertion constraining one conformance profile."""
    return tuple(a for a in ASSERTIONS.values() if a.profile is profile)


def in_scope_assertions() -> tuple[Assertion, ...]:
    """Every assertion this repository answers for, whatever its profile."""
    return tuple(a for a in ASSERTIONS.values() if a.in_scope)


def exclusions_by_reason(profile: Profile) -> Mapping[Exclusion, tuple[str, ...]]:
    """The out-of-scope identifiers of one profile, grouped by the reason."""
    grouped: dict[Exclusion, list[str]] = {}
    for assertion in assertions_for(profile):
        if assertion.exclusion is not None:
            grouped.setdefault(assertion.exclusion, []).append(assertion.assertion_id)
    return {reason: tuple(ids) for reason, ids in grouped.items()}


# ----------------------------------------------------------------- the fixture

#: The edge node the runner exercises. Two devices, because several assertions
#: are about one device's stream relative to another's and a single-device node
#: satisfies them by accident.
_GROUP_ID = "twinflow:dc-01:receiving"
_EDGE_NODE_ID = "inbound-line-01"
_PORTAL = "portal-03"
_CONVEYOR = "conveyor-02"

_NODE_METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(name="sf_dropped_records", datatype=DataType.UInt64, unit="1"),
)
_DEVICE_METRICS: Mapping[str, tuple[MetricSpec, ...]] = {
    _PORTAL: (
        MetricSpec(name="read_rate", datatype=DataType.Float, unit="1", eng_low=0.0, eng_high=1.0),
        MetricSpec(name="unique_epcs", datatype=DataType.UInt32, unit="1"),
    ),
    _CONVEYOR: (MetricSpec(name="motor_temp_c", datatype=DataType.Double, unit="Cel"),),
}

#: Epoch milliseconds at 2020-01-01T00:00:00Z. A payload timestamp at or above
#: this reads as a UTC wall-clock instant; one below it does not, which is how
#: the two UTC assertions are decided without a second time source.
_UTC_FLOOR_MS = 1_577_836_800_000


class _CheckFailed(Exception):
    """One assertion's observation came out the wrong way."""


def _require(condition: bool, detail: str) -> None:
    """Fail the assertion under check unless the observation holds."""
    if not condition:
        raise _CheckFailed(detail)


def _refuses(call: Callable[[], object]) -> bool:
    """Whether the session refuses a call rather than performing it."""
    try:
        call()
    except (ValueError, RuntimeError, KeyError):
        return True
    return False


@dataclass(frozen=True, slots=True)
class _Trace:
    """One conformant session, played through, with every message kept.

    The runner reads its observations from this rather than from the session's
    internals, because an assertion is about what an edge node puts on the
    wire and a check that reaches into private state would pass for a device
    that publishes something else entirely.
    """

    clock: Clock
    session: EdgeNodeSession
    will: WillRegistration
    nbirth: Message
    dbirths: Mapping[str, Message]
    ndata: Message
    ddata: Message
    ddeath: Message
    rebirth: tuple[Message, ...]

    def metric(self, message: Message, name: str) -> Metric:
        """One named metric of a birth message."""
        for candidate in message.payload.metrics:
            if candidate.name == name:
                return candidate
        raise _CheckFailed(f"{message.message_type} carries no metric named {name!r}")

    def fresh(self) -> EdgeNodeSession:
        """A second session, for probing an ordering the trace does not take."""
        return _new_session(self.clock)

    def fresh_born(self) -> EdgeNodeSession:
        """A second session carried through its whole birth sequence."""
        session = self.fresh()
        session.connect()
        session.node_birth()
        for device in sorted(_DEVICE_METRICS):
            session.device_birth(device)
        return session


#: The Host Application the host runner exercises, and the primary host the
#: edge-node runner configures.
_HOST_ID = "scada-01"
_STATE_TOPIC = f"{NAMESPACE}/STATE/{_HOST_ID}"

#: The UTC instant the harness counts sim time from, as epoch milliseconds:
#: 2026-01-01T00:00:00Z. A constant rather than a wall-clock read, so two
#: runs of this harness publish the same timestamps and the run stays a
#: function of its inputs.
_EPOCH_MS = 1767225600000


def _new_session(clock: Clock) -> EdgeNodeSession:
    """The edge node under test."""
    return EdgeNodeSession(
        group_id=_GROUP_ID,
        edge_node_id=_EDGE_NODE_ID,
        clock=clock,
        node_metrics=_NODE_METRICS,
        devices=_DEVICE_METRICS,
        epoch_ms=_EPOCH_MS,
    )


def _play(clock: Clock) -> _Trace:
    """Run one session through the order the specification lays down."""
    session = _new_session(clock)
    will = session.connect()
    nbirth = session.node_birth()
    dbirths = {device: session.device_birth(device) for device in (_CONVEYOR, _PORTAL)}
    ndata = session.node_data({"sf_dropped_records": 3})
    ddata = session.device_data(_PORTAL, {"read_rate": 0.94})
    ddeath = session.device_death(_CONVEYOR)
    rebirth = session.handle_node_command({REBIRTH_METRIC: True})
    return _Trace(
        clock=clock,
        session=session,
        will=will,
        nbirth=nbirth,
        dbirths=dbirths,
        ndata=ndata,
        ddata=ddata,
        ddeath=ddeath,
        rebirth=rebirth,
    )


#: A check reads a played session and returns what it observed, or raises
#: `_CheckFailed` carrying the observation that falsified the assertion.
Check = Callable[[_Trace], str]


# ------------------------------------------------------------- check factories


def _published_delivery(
    pick: Callable[[_Trace], Message], qos: int | None, retain: bool | None
) -> Check:
    """The delivery flags a produced message actually carries."""

    def check(trace: _Trace) -> str:
        message = pick(trace)
        if qos is not None:
            _require(message.qos == qos, f"published at QoS {message.qos}")
        if retain is not None:
            _require(message.retain == retain, f"published with retain {message.retain}")
        return f"published at QoS {message.qos} retain {message.retain}"

    return check


def _topic_is(pick: Callable[[_Trace], Message], expected: str) -> Check:
    """A produced message is addressed exactly as the assertion spells it."""

    def check(trace: _Trace) -> str:
        topic = pick(trace).topic
        _require(topic == expected, f"addressed {topic!r}, not {expected!r}")
        return f"addressed {topic!r}"

    return check


def _payload_timestamp(pick: Callable[[_Trace], Message]) -> Check:
    """A produced message carries a payload timestamp."""

    def check(trace: _Trace) -> str:
        message = pick(trace)
        _require(message.payload.timestamp is not None, "payload carries no timestamp")
        return f"payload timestamp {message.payload.timestamp}"

    return check


def _seq_present(pick: Callable[[_Trace], Message]) -> Check:
    """A produced message carries a sequence number inside the byte range."""

    def check(trace: _Trace) -> str:
        seq = pick(trace).payload.seq
        _require(seq is not None, "payload carries no sequence number")
        assert seq is not None
        _require(0 <= seq < SEQUENCE_MODULUS, f"sequence number {seq} is outside the byte range")
        return f"sequence number {seq}"

    return check


def _seq_follows(pick: Callable[[_Trace], Message], previous: Callable[[_Trace], Message]) -> Check:
    """One message's sequence number is the next one after another's."""

    def check(trace: _Trace) -> str:
        earlier, later = previous(trace).payload.seq, pick(trace).payload.seq
        assert earlier is not None and later is not None
        expected = (earlier + 1) % SEQUENCE_MODULUS
        _require(later == expected, f"sequence went {earlier} then {later}, not {expected}")
        return f"sequence went {earlier} then {later}"

    return check


def _refuses_reserved(build: Callable[[str], object]) -> Check:
    """An identifier holding an MQTT wildcard or separator is refused."""

    def check(_trace: _Trace) -> str:
        for reserved in ("+", "#", "/"):
            _require(
                _refuses(lambda value=f"bad{reserved}id": build(value)),
                f"an identifier holding {reserved!r} reached a topic",
            )
        return "identifiers holding '+', '#', or '/' are refused"

    return check


def _identifier_reaches_topic(
    pick: Callable[[_Trace], Message], level: int, expected: str
) -> Check:
    """An identifier arrives at its topic level as the UTF-8 string it was.

    Stronger than asking whether the value is a `str`, which every Python
    string is. The observation is that the identifier the caller handed over
    is the one a subscriber reads back off the wire, unchanged.
    """

    def check(trace: _Trace) -> str:
        parts = pick(trace).topic.split("/")
        _require(len(parts) > level, f"the topic carries no level {level}")
        value = parts[level]
        _require(value == expected, f"topic level {level} reads {value!r}, not {expected!r}")
        _require(
            isinstance(value, str) and value.encode("utf-8").decode("utf-8") == value,
            f"{value!r} does not round-trip through UTF-8",
        )
        return f"{value!r} reaches topic level {level} unchanged"

    return check


def _every_metric(
    pick: Callable[[_Trace], Message], holds: Callable[[Metric], bool], detail: str
) -> Check:
    """Every metric of one message satisfies a property."""

    def check(trace: _Trace) -> str:
        message = pick(trace)
        for metric in message.payload.metrics:
            _require(holds(metric), f"{message.message_type} has a metric where {detail}")
        return f"every {message.message_type} metric holds: {detail}"

    return check


def _only_changed(publish: Callable[[EdgeNodeSession], Message], expected: int) -> Check:
    """A data message carries only what the caller reported as changed."""

    def check(trace: _Trace) -> str:
        message = publish(trace.fresh_born())
        count = len(message.payload.metrics)
        _require(count == expected, f"{count} metrics published for {expected} changed")
        return f"{count} metrics published for {expected} changed"

    return check


def _undeclared_refused(publish: Callable[[EdgeNodeSession], object]) -> Check:
    """A metric no birth certificate declared cannot reach a data message."""

    def check(trace: _Trace) -> str:
        _require(
            _refuses(lambda: publish(trace.fresh_born())), "an undeclared metric was published"
        )
        return "an undeclared metric is refused"

    return check


def _data_before_all_births(publish: Callable[[EdgeNodeSession], object]) -> Check:
    """Data cannot leave while a device of this edge node has not birthed."""

    def check(trace: _Trace) -> str:
        session = trace.fresh()
        session.connect()
        session.node_birth()
        session.device_birth(_PORTAL)
        _require(
            _refuses(lambda: publish(session)),
            f"data was published while {_CONVEYOR!r} had sent no DBIRTH",
        )
        return "data is refused until every device has birthed"

    return check


def _utc_timestamp(read: Callable[[_Trace], int]) -> Check:
    """A timestamp that reaches the wire is a UTC wall-clock reading."""

    def check(trace: _Trace) -> str:
        value = read(trace)
        _require(
            value >= _UTC_FLOOR_MS,
            f"timestamp {value} is below the year 2020 in epoch milliseconds, so it is a "
            "simulation instant rather than a UTC reading",
        )
        return f"timestamp {value} reads as UTC epoch milliseconds"

    return check


def _bdseq_datatype(pick: Callable[[_Trace], Message]) -> Check:
    """The bdSeq metric carries the datatype the assertion names."""

    def check(trace: _Trace) -> str:
        metric = trace.metric(pick(trace), BDSEQ_METRIC)
        _require(
            metric.datatype is DataType.Int64,
            f"bdSeq carries datatype {metric.datatype!r} rather than Int64",
        )
        return "bdSeq carries datatype Int64"

    return check


# -------------------------------------------------------------- the selections

_IDS = SparkplugIds(group_id=_GROUP_ID, edge_node_id=_EDGE_NODE_ID, device_id="")
_NODE_TOPIC = f"{NAMESPACE}/{_GROUP_ID}"


def _nbirth(trace: _Trace) -> Message:
    return trace.nbirth


def _dbirth(trace: _Trace) -> Message:
    return trace.dbirths[_PORTAL]


def _dbirth_first(trace: _Trace) -> Message:
    return trace.dbirths[_CONVEYOR]


def _ndata(trace: _Trace) -> Message:
    return trace.ndata


def _ddata(trace: _Trace) -> Message:
    return trace.ddata


def _ddeath(trace: _Trace) -> Message:
    return trace.ddeath


def _will(trace: _Trace) -> Message:
    return trace.will.message


# ------------------------------------------------------------- the named checks


def _check_topic_structure(trace: _Trace) -> str:
    """A node topic is four levels and a device topic is five."""
    node = trace.nbirth.topic.split("/")
    device = trace.dbirths[_PORTAL].topic.split("/")
    _require(len(node) == 4, f"a node topic came out with {len(node)} levels")
    _require(len(device) == 5, f"a device topic came out with {len(device)} levels")
    _require(node[0] == device[0] == NAMESPACE, "the first level is not the namespace")
    return "node topics are four levels and device topics are five"


def _check_namespace(trace: _Trace) -> str:
    """The namespace level is the Sparkplug B constant."""
    _require(NAMESPACE == "spBv1.0", f"the namespace constant is {NAMESPACE!r}")
    _require(
        trace.nbirth.topic.startswith(f"{NAMESPACE}/"), "a topic does not open with the namespace"
    )
    return f"the namespace level is {NAMESPACE!r}"


def _check_device_id_required(_trace: _Trace) -> str:
    """A device message type refuses to render without a device id."""
    for message_type in (
        MessageType.DBIRTH,
        MessageType.DDEATH,
        MessageType.DDATA,
        MessageType.DCMD,
    ):
        _require(
            _refuses(lambda mt=message_type: topic_for(_IDS, mt)),
            f"{message_type} rendered a topic with no device id",
        )
        rendered = topic_for(_IDS, message_type, device_id=_PORTAL)
        _require(rendered.endswith(f"/{_PORTAL}"), f"{message_type} dropped the device id")
    return "DBIRTH, DDEATH, DDATA, and DCMD carry a device id level"


def _check_device_id_refused(_trace: _Trace) -> str:
    """A node message type refuses a device id it has no level for."""
    for message_type in (
        MessageType.NBIRTH,
        MessageType.NDEATH,
        MessageType.NDATA,
        MessageType.NCMD,
    ):
        _require(
            _refuses(lambda mt=message_type: topic_for(_IDS, mt, device_id=_PORTAL)),
            f"{message_type} rendered a topic carrying a device id",
        )
    _require(
        _refuses(lambda: topic_for(_IDS, MessageType.STATE)),
        "STATE rendered on an edge node topic",
    )
    return "NBIRTH, NDEATH, NDATA, NCMD, and STATE carry no device id level"


def _check_unique_device_id(trace: _Trace) -> str:
    """Two devices of one edge node are addressed apart."""
    topics = {device: message.topic for device, message in trace.dbirths.items()}
    _require(len(set(topics.values())) == len(topics), "two devices share a DBIRTH topic")
    return f"{len(topics)} devices are addressed apart"


def _check_ncmd_topic(_trace: _Trace) -> str:
    """The NCMD topic is the node form."""
    expected = f"{_NODE_TOPIC}/NCMD/{_EDGE_NODE_ID}"
    rendered = topic_for(_IDS, MessageType.NCMD)
    _require(rendered == expected, f"NCMD addressed {rendered!r}, not {expected!r}")
    return f"NCMD addressed {rendered!r}"


def _check_dcmd_topic(_trace: _Trace) -> str:
    """The DCMD topic is the device form."""
    expected = f"{_NODE_TOPIC}/DCMD/{_EDGE_NODE_ID}/{_PORTAL}"
    rendered = topic_for(_IDS, MessageType.DCMD, device_id=_PORTAL)
    _require(rendered == expected, f"DCMD addressed {rendered!r}, not {expected!r}")
    return f"DCMD addressed {rendered!r}"


def _check_dbirth_matches_node(trace: _Trace) -> str:
    """A DBIRTH repeats the group and edge node of the NBIRTH before it."""
    node = trace.nbirth.topic.split("/")
    device = trace.dbirths[_PORTAL].topic.split("/")
    _require(device[1] == node[1], "the DBIRTH group id differs from the NBIRTH's")
    _require(device[3] == node[3], "the DBIRTH edge node id differs from the NBIRTH's")
    return f"the DBIRTH repeats group {node[1]!r} and edge node {node[3]!r}"


def _check_nbirth_seq_zero(trace: _Trace) -> str:
    """The NBIRTH opens the sequence at zero."""
    seq = trace.nbirth.payload.seq
    _require(seq == 0, f"the NBIRTH carries sequence number {seq}")
    return "the NBIRTH carries sequence number 0"


def _check_seq_always_present(trace: _Trace) -> str:
    """Every message except the NDEATH carries a sequence number."""
    for message in (
        trace.nbirth,
        *trace.dbirths.values(),
        trace.ndata,
        trace.ddata,
        trace.ddeath,
    ):
        _require(
            message.payload.seq is not None, f"{message.message_type} carries no sequence number"
        )
    _require(trace.will.message.payload.seq is None, "the NDEATH carries a sequence number")
    return "every message except the NDEATH carries a sequence number"


def _check_seq_wraps(trace: _Trace) -> str:
    """The sequence rises by one and returns to zero after 255."""
    session = trace.fresh_born()
    seen = [session.node_data({"sf_dropped_records": step}).payload.seq for step in range(300)]
    previous = seen[0]
    assert previous is not None
    for value in seen[1:]:
        assert value is not None
        _require(
            value == (previous + 1) % SEQUENCE_MODULUS,
            f"the sequence went {previous} then {value}",
        )
        previous = value
    _require(0 in seen and 255 in seen, "the sequence never reached the wrap")
    return "the sequence rises by one and returns to zero after 255"


def _check_ndeath_payload(trace: _Trace) -> str:
    """The NDEATH carries the bdSeq metric alone."""
    metrics = trace.will.message.payload.metrics
    _require(len(metrics) == 1, f"the NDEATH carries {len(metrics)} metrics")
    _require(metrics[0].name == BDSEQ_METRIC, f"the NDEATH metric is {metrics[0].name!r}")
    return "the NDEATH carries only the bdSeq metric"


def _check_ndeath_seq_absent(trace: _Trace) -> str:
    """The NDEATH carries no sequence number."""
    seq = trace.will.message.payload.seq
    _require(seq is None, f"the NDEATH carries sequence number {seq}")
    return "the NDEATH carries no sequence number"


def _check_will_is_ndeath(trace: _Trace) -> str:
    """Opening the session hands back an NDEATH to register as the will."""
    _require(
        trace.will.message.message_type is MessageType.NDEATH,
        f"the will is a {trace.will.message.message_type}",
    )
    return "the will registered at CONNECT is an NDEATH"


def _check_will_qos(trace: _Trace) -> str:
    """The will is registered at QoS 1."""
    _require(trace.will.qos == 1, f"the will is registered at QoS {trace.will.qos}")
    return "the will is registered at QoS 1"


def _check_will_retain(trace: _Trace) -> str:
    """The will is registered with the retain flag clear."""
    _require(trace.will.retain is False, f"the will is registered with retain {trace.will.retain}")
    return "the will is registered with the retain flag clear"


def _check_bdseq_present(trace: _Trace) -> str:
    """The NBIRTH carries a bdSeq metric."""
    trace.metric(trace.nbirth, BDSEQ_METRIC)
    return "the NBIRTH carries a bdSeq metric"


def _check_bdseq_matches_will(trace: _Trace) -> str:
    """The NBIRTH bdSeq repeats the will's."""
    born = trace.metric(trace.nbirth, BDSEQ_METRIC).value
    willed = trace.metric(trace.will.message, BDSEQ_METRIC).value
    _require(born == willed, f"the NBIRTH carries bdSeq {born} and the will carries {willed}")
    return f"the NBIRTH and the will both carry bdSeq {born}"


def _check_bdseq_increments(trace: _Trace) -> str:
    """bdSeq opens at zero and advances by one for each session."""
    session = trace.fresh()
    seen = []
    for _ in range(SEQUENCE_MODULUS + 2):
        will = session.connect()
        seen.append(next(m.value for m in will.message.payload.metrics if m.name == BDSEQ_METRIC))
    _require(seen[0] == 0, f"the first session opened bdSeq at {seen[0]}")
    for index in range(1, len(seen)):
        _require(
            seen[index] == (seen[index - 1] + 1) % SEQUENCE_MODULUS,
            f"bdSeq went {seen[index - 1]} then {seen[index]}",
        )
    return "bdSeq opens at zero, advances by one, and returns to zero after 255"


def _check_rebirth_metric_present(trace: _Trace) -> str:
    """The NBIRTH declares the rebirth command metric."""
    trace.metric(trace.nbirth, REBIRTH_METRIC)
    return f"the NBIRTH declares {REBIRTH_METRIC!r}"


def _check_rebirth_metric_datatype(trace: _Trace) -> str:
    """The rebirth command metric is a boolean."""
    metric = trace.metric(trace.nbirth, REBIRTH_METRIC)
    _require(metric.datatype is DataType.Boolean, f"its datatype is {metric.datatype!r}")
    return f"{REBIRTH_METRIC!r} carries the Boolean datatype"


def _check_rebirth_metric_value(trace: _Trace) -> str:
    """The rebirth command metric is born false."""
    metric = trace.metric(trace.nbirth, REBIRTH_METRIC)
    _require(metric.value is False, f"its birth value is {metric.value!r}")
    return f"{REBIRTH_METRIC!r} is born holding false"


def _check_rebirth_metric_unaliased(trace: _Trace) -> str:
    """The rebirth command metric is born without an alias."""
    metric = trace.metric(trace.nbirth, REBIRTH_METRIC)
    _require(
        metric.alias is None,
        f"the NBIRTH gives {REBIRTH_METRIC!r} alias {metric.alias} while the edge "
        "node uses aliases",
    )
    return f"{REBIRTH_METRIC!r} is born with no alias"


def _check_birth_metrics_named_and_aliased(trace: _Trace) -> str:
    """Birth metrics carry both a name and an alias.

    The rebirth command metric is left out of the sweep, because a separate
    assertion takes it out of the alias table for an edge node that aliases.
    """
    for message in (trace.nbirth, *trace.dbirths.values()):
        for metric in message.payload.metrics:
            if metric.name == REBIRTH_METRIC:
                continue
            _require(metric.name is not None, f"a {message.message_type} metric carries no name")
            _require(
                metric.alias is not None,
                f"{message.message_type} metric {metric.name!r} carries no alias",
            )
    return "birth metrics carry both a name and an alias"


def _check_data_metrics_aliased_only(trace: _Trace) -> str:
    """Data metrics carry the alias and leave the name out."""
    for message in (trace.ndata, trace.ddata):
        for metric in message.payload.metrics:
            _require(metric.alias is not None, f"a {message.message_type} metric carries no alias")
            _require(
                metric.name is None,
                f"a {message.message_type} metric still carries the name {metric.name!r}",
            )
    return "data metrics carry only the alias"


def _check_alias_uniqueness(trace: _Trace) -> str:
    """Aliases are unique across the whole edge node."""
    table = trace.session.alias_table()
    aliases = list(table.values())
    _require(len(set(aliases)) == len(aliases), "two metrics of this edge node share an alias")
    _require(all(alias >= 1 for alias in aliases), "an alias of zero was assigned")
    return f"{len(aliases)} metrics hold {len(set(aliases))} distinct aliases"


def _check_metric_timestamps(trace: _Trace) -> str:
    """Every metric of a birth or data message carries a timestamp."""
    for message in (trace.nbirth, *trace.dbirths.values(), trace.ndata, trace.ddata):
        for metric in message.payload.metrics:
            _require(
                metric.timestamp is not None,
                f"a {message.message_type} metric carries no timestamp",
            )
    return "every birth and data metric carries a timestamp"


def _check_datatype_enumerated(trace: _Trace) -> str:
    """Every birth datatype is one the payload definition enumerates."""
    for message in (trace.nbirth, *trace.dbirths.values()):
        for metric in message.payload.metrics:
            _require(
                isinstance(metric.datatype, DataType),
                f"a {message.message_type} metric carries datatype {metric.datatype!r}",
            )
    return "every birth datatype is an enumerated value"


def _check_quality_codes(trace: _Trace) -> str:
    """The quality property holds one of the three defined codes."""
    codes = {int(quality) for quality in Quality}
    _require(codes == {0, 192, 500}, f"the quality codes are {sorted(codes)}")
    for metric in trace.nbirth.payload.metrics:
        quality = metric.properties.get("Quality")
        if quality is not None:
            _require(int(quality) in codes, f"a metric carries quality {quality!r}")
    return "quality codes are 0, 192, and 500"


def _check_chronological(
    pick: Callable[[_Trace], Message], follow: Callable[[_Trace], Message]
) -> Check:
    """Metric timestamps within a payload do not move backwards."""

    def check(trace: _Trace) -> str:
        for message in (pick(trace), follow(trace)):
            stamps = [m.timestamp for m in message.payload.metrics if m.timestamp is not None]
            for earlier, later in zip(stamps, stamps[1:], strict=False):
                _require(
                    later >= earlier,
                    f"a {message.message_type} metric list runs {earlier} then {later}",
                )
        return "metric timestamps within a payload do not move backwards"

    return check


def _check_connect_first(trace: _Trace) -> str:
    """Nothing is published before the session is opened."""
    _require(_refuses(trace.fresh().node_birth), "an NBIRTH was published before CONNECT")
    return "publishing before CONNECT is refused"


def _check_will_returned(trace: _Trace) -> str:
    """Opening the session hands back a will to register."""
    session = trace.fresh()
    registration = session.connect()
    _require(isinstance(registration, WillRegistration), "CONNECT returned no will registration")
    return "CONNECT hands back a will registration"


def _check_birth_first(trace: _Trace) -> str:
    """A data message before the birth certificate is refused."""
    session = trace.fresh()
    session.connect()
    _require(
        _refuses(lambda: session.node_data({"sf_dropped_records": 1})),
        "NDATA was published before the NBIRTH",
    )
    return "a data message before the birth certificate is refused"


def _check_dbirth_after_nbirth(trace: _Trace) -> str:
    """A DBIRTH before its NBIRTH is refused."""
    session = trace.fresh()
    session.connect()
    _require(
        _refuses(lambda: session.device_birth(_PORTAL)), "a DBIRTH was published before the NBIRTH"
    )
    return "a DBIRTH before the NBIRTH is refused"


def _check_ddeath(trace: _Trace) -> str:
    """Losing a device produces a DDEATH addressed to it."""
    _require(
        trace.ddeath.message_type is MessageType.DDEATH,
        f"losing a device produced a {trace.ddeath.message_type}",
    )
    _require(
        trace.ddeath.topic.endswith(f"/{_CONVEYOR}"), f"the DDEATH addressed {trace.ddeath.topic!r}"
    )
    return "losing a device produces a DDEATH on the device's topic"


def _check_rebirth_stops_data(trace: _Trace) -> str:
    """A rebirth request produces no data message."""
    kinds = [message.message_type for message in trace.rebirth]
    for kind in kinds:
        _require(
            kind not in (MessageType.NDATA, MessageType.DDATA),
            f"the rebirth sequence carries a {kind}",
        )
    return f"the rebirth sequence carries only {sorted({str(k) for k in kinds})}"


def _check_rebirth_sequence(trace: _Trace) -> str:
    """A rebirth request produces the NBIRTH and every DBIRTH."""
    _require(bool(trace.rebirth), "the rebirth request produced nothing")
    _require(
        trace.rebirth[0].message_type is MessageType.NBIRTH,
        f"the rebirth opened with a {trace.rebirth[0].message_type}",
    )
    reborn = {m.topic.rsplit("/", 1)[-1] for m in trace.rebirth[1:]}
    _require(
        reborn == set(_DEVICE_METRICS),
        f"the rebirth carried DBIRTHs for {sorted(reborn)}",
    )
    return "a rebirth produces the NBIRTH and a DBIRTH for every device"


def _check_rebirth_keeps_bdseq(trace: _Trace) -> str:
    """A rebirth keeps the session's bdSeq."""
    willed = trace.metric(trace.will.message, BDSEQ_METRIC).value
    reborn = trace.metric(trace.rebirth[0], BDSEQ_METRIC).value
    _require(reborn == willed, f"the rebirth NBIRTH carries bdSeq {reborn}, the will {willed}")
    return f"the rebirth NBIRTH keeps bdSeq {reborn}"


def _check_intentional_disconnect(trace: _Trace) -> str:
    """Closing the session produces an NDEATH to publish."""
    session = trace.fresh_born()
    close = getattr(session, "disconnect", None)
    _require(
        callable(close),
        "the session offers no close that publishes an NDEATH, so an edge node shutting down "
        "on purpose leaves its death to the broker's will delivery",
    )
    assert close is not None
    message = close()
    _require(
        isinstance(message, Message) and message.message_type is MessageType.NDEATH,
        "closing the session produced no NDEATH",
    )
    return "closing the session produces an NDEATH"


def _check_case_distinct_ids(_trace: _Trace) -> str:
    """An identifier that differs from another only by case cannot exist."""
    _require(
        _refuses(
            lambda: SparkplugIds(
                group_id="Twinflow:dc-01:receiving", edge_node_id="a", device_id=""
            )
        ),
        "an identifier carrying an uppercase letter reached a topic",
    )
    _require(
        _refuses(lambda: SparkplugIds(group_id=_GROUP_ID, edge_node_id="Line-01", device_id="")),
        "an edge node id carrying an uppercase letter reached a topic",
    )
    return "identifiers are lowercase, so two cannot differ only by case"


def _check_case_distinct_metric_names(trace: _Trace) -> str:
    """Two metric names differing only by case cannot both be published."""
    colliding = (
        MetricSpec(name="Read_Rate", datatype=DataType.Float, unit="1"),
        MetricSpec(name="read_rate", datatype=DataType.Float, unit="1"),
    )
    try:
        built = EdgeNodeSession(
            group_id=_GROUP_ID,
            edge_node_id=_EDGE_NODE_ID,
            clock=trace.clock,
            node_metrics=(),
            devices={_PORTAL: colliding},
        )
    except (ValueError, RuntimeError):
        return "metric names that differ only by case are refused"
    names = {name for _device, name in built.alias_table()}
    _require(
        len({name.lower() for name in names}) == len(names),
        "the session accepted two metric names that differ only by case",
    )
    return "metric names that differ only by case are refused"


# ------------------------------------------------------- the encoded payload
#
# These read the bytes rather than the model, because each assertion below is
# about what actually reaches a subscriber. A metric that survives the session
# and is lost by the encoder is a metric the consumer never sees, and a check
# against the model reports a pass for exactly that.


def _encoded(message: Message) -> bytes:
    from twinflow.sensors.wire import encode_payload

    return encode_payload(message.payload)


def _decoded(message: Message):
    from twinflow.sensors.wire import decode_payload

    return decode_payload(_encoded(message))


def _is_protobuf_payload(select: Callable[[_Trace], Message]) -> Check:
    """The payload encodes and decodes as protobuf without losing a metric.

    A round trip rather than a byte comparison. What the assertion asks is that
    the payload is a Sparkplug protobuf payload, and a decoder recovering the
    same metric set, timestamp, and sequence from the bytes is the observable
    form of that.
    """

    def check(trace: _Trace) -> str:
        message = select(trace)
        wire = _encoded(message)
        restored = _decoded(message)
        _require(
            len(restored.metrics) == len(message.payload.metrics),
            f"the payload encodes {len(message.payload.metrics)} metrics and decodes "
            f"{len(restored.metrics)}",
        )
        _require(
            restored.timestamp == message.payload.timestamp,
            "the payload timestamp did not survive the round trip",
        )
        _require(
            restored.seq == message.payload.seq,
            "the payload sequence did not survive the round trip",
        )
        return f"{len(wire)} bytes decode back to {len(restored.metrics)} metrics"

    return check


def _birth_values_present_or_null(select: Callable[[_Trace], Message]) -> Check:
    """Every birth metric holds a value, or is flagged null and holds none."""

    def check(trace: _Trace) -> str:
        message = select(trace)
        restored = _decoded(message)
        original = {m.name or m.alias: m for m in message.payload.metrics}
        for metric in restored.metrics:
            key = metric.name or metric.alias
            source = original.get(key)
            if source is None:
                raise _CheckFailed(f"metric {key} decoded but was never published")
            if source.value is None:
                _require(
                    metric.value is None,
                    f"metric {key} was published null and decoded carrying {metric.value!r}",
                )
            else:
                _require(
                    metric.value is not None,
                    f"metric {key} was published with a value and decoded null",
                )
        carrying = sum(1 for m in restored.metrics if m.value is not None)
        return (
            f"{carrying} of {len(restored.metrics)} birth metrics carry their value, "
            f"and the rest are null with none present"
        )

    return check


def _datatype_is_unsigned_varint(trace: _Trace) -> str:
    """Metric field 4 is written as a varint, which is how a uint32 travels.

    Read off the bytes. The tag for field 4 at wire type 0 is 0x20, and finding
    it is what shows the datatype was not written as a fixed width or a string.
    """
    wire = _encoded(trace.nbirth)
    _require(b"\x20" in wire, "no field-4 varint tag appears in the NBIRTH payload")
    restored = _decoded(trace.nbirth)
    for metric in restored.metrics:
        _require(
            int(metric.datatype) >= 0,
            f"metric {metric.name or metric.alias} decoded a negative datatype",
        )
    return f"every datatype across {len(restored.metrics)} metrics decodes as an unsigned integer"


def _propertyset_arrays_match(trace: _Trace) -> str:
    """A property set holds as many keys as values, counted both ways."""
    restored = _decoded(trace.nbirth)
    published = {m.name: m for m in trace.nbirth.payload.metrics if m.name}
    counted = 0
    for metric in restored.metrics:
        source = published.get(metric.name or "")
        if source is None or not source.properties:
            continue
        _require(
            len(metric.properties) == len(source.properties),
            f"metric {metric.name} declared {len(source.properties)} properties and "
            f"decoded {len(metric.properties)}",
        )
        counted += 1
    _require(counted > 0, "no metric in the NBIRTH carried a property set")
    return f"{counted} property sets decode with as many keys as values"


def _property_type_is_enumerated(trace: _Trace) -> str:
    """Every property value carries a type from the datatype enumeration.

    A value that decoded at all is a value whose type field was written and
    understood, because the decoder selects its reader from that field.
    """
    restored = _decoded(trace.nbirth)
    seen = 0
    for metric in restored.metrics:
        for key, value in metric.properties.items():
            _require(
                value is not None,
                f"property {key} on {metric.name} decoded with no value, so its type "
                f"was not one the enumeration carries",
            )
            seen += 1
    _require(seen > 0, "the NBIRTH carried no metric properties at all")
    return f"{seen} property values decode with a type from the enumeration"


def _quality_is_int32(trace: _Trace) -> str:
    """The Quality property travels as the signed 32-bit integer code."""
    restored = _decoded(trace.nbirth)
    codes = [m.properties["Quality"] for m in restored.metrics if "Quality" in m.properties]
    _require(bool(codes), "no metric carried a Quality property")
    for code in codes:
        _require(
            isinstance(code, int) and -(2**31) <= code < 2**31,
            f"a Quality property decoded as {code!r}, which is not a 32-bit integer code",
        )
    return f"{len(codes)} Quality properties decode as int32 codes {sorted(set(codes))}"


#: One executable check per in-scope assertion. An assertion with no check
#: cannot be reported as passing, which `tests/test_conformance.py` enforces.
# ------------------------------------------------------ the primary host watch

#: The connection list the walk checks hand an edge node.
_SERVERS = ("mqtt-a", "mqtt-b", "mqtt-c")


def _state_bytes(online: bool, timestamp: int) -> bytes:
    """A STATE payload as a host application puts it on the wire."""
    return json.dumps({"online": online, "timestamp": timestamp}).encode("utf-8")


def _watching(trace: _Trace, *, servers: tuple[str, ...] = ()) -> EdgeNodeSession:
    """An edge node configured with the primary host: connected, and told nothing yet."""
    session = EdgeNodeSession(
        group_id=_GROUP_ID,
        edge_node_id=_EDGE_NODE_ID,
        clock=trace.clock,
        node_metrics=_NODE_METRICS,
        devices=_DEVICE_METRICS,
        epoch_ms=_EPOCH_MS,
        primary_host_id=_HOST_ID,
        servers=servers,
    )
    session.connect()
    return session


def _births_refused(session: EdgeNodeSession) -> bool:
    """Whether the session refuses its NBIRTH, and with it every DBIRTH."""
    return _refuses(session.node_birth) and _refuses(lambda: session.device_birth(_PORTAL))


def _publishing(
    trace: _Trace, *, at: int = _EPOCH_MS, servers: tuple[str, ...] = ()
) -> EdgeNodeSession:
    """Such an edge node after an online STATE stamped `at` and its whole birth sequence."""
    session = _watching(trace, servers=servers)
    session.receive_state(_STATE_TOPIC, _state_bytes(True, at))
    session.node_birth()
    for device in sorted(_DEVICE_METRICS):
        session.device_birth(device)
    return session


def _check_births_wait_for_the_host(trace: _Trace) -> str:
    """No NBIRTH and no DBIRTH before the primary host is heard online."""
    session = _watching(trace)
    _require(
        _births_refused(session),
        "a birth certificate was published before any STATE message of the primary host",
    )
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))
    birth = session.node_birth()
    device_birth = session.device_birth(_PORTAL)
    _require(
        birth.message_type is MessageType.NBIRTH
        and device_birth.message_type is MessageType.DBIRTH,
        "an online STATE message did not release the birth sequence",
    )
    return "NBIRTH and DBIRTH are refused until the primary host is heard online"


def _check_state_topic_names_the_host(trace: _Trace) -> str:
    """Only a STATE topic ending in the configured host id is read."""
    session = _watching(trace)
    online = _state_bytes(True, _EPOCH_MS)
    for topic in (
        f"{NAMESPACE}/STATE/{_HOST_ID}-standby",
        f"{NAMESPACE}/STATE/{_HOST_ID}/extra",
        f"{NAMESPACE}/STATE/other-host",
    ):
        session.receive_state(topic, online)
        _require(
            _births_refused(session),
            f"an online STATE message on {topic!r} released the birth of an edge node "
            f"configured for {_HOST_ID!r}",
        )
    _require(
        session.state_subscription == _STATE_TOPIC,
        f"the session names {session.state_subscription!r} as its STATE subscription",
    )
    session.receive_state(_STATE_TOPIC, online)
    _require(not _births_refused(session), "the configured host's own STATE released nothing")
    return f"only {_STATE_TOPIC} releases the birth"


def _check_online_flag_is_true(trace: _Trace) -> str:
    """The flag has to be the JSON boolean true."""
    for payload in (
        b'{"online": "true", "timestamp": 1767225600000}',
        b'{"online": 1, "timestamp": 1767225600000}',
        b'{"timestamp": 1767225600000}',
    ):
        session = _watching(trace)
        session.receive_state(_STATE_TOPIC, payload)
        _require(
            session.is_connected and _births_refused(session),
            f"the payload {payload!r} was read as the primary host being online",
        )
    session = _watching(trace)
    session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
    if not session.is_connected:
        session.connect()
    _require(
        _births_refused(session), "a STATE message with online false released the birth sequence"
    )
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))
    _require(not _births_refused(session), "a STATE message with online true released nothing")
    return "only the JSON boolean true is read as online"


def _check_online_timestamp_not_older(trace: _Trace) -> str:
    """An online message older than the last STATE message is not taken."""
    first = _watching(trace)
    first.receive_state(_STATE_TOPIC, _state_bytes(True, 1))
    _require(
        not _births_refused(first),
        "the first STATE message a session heard was held against an earlier one that does not "
        "exist",
    )

    session = _watching(trace)
    session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS + 100))
    if not session.is_connected:
        session.connect()
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS + 99))
    _require(
        _births_refused(session),
        "an online STATE message older than the one before it released the birth sequence",
    )
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS + 100))
    _require(
        not _births_refused(session),
        "an online STATE message with the timestamp of the one before it released nothing",
    )
    return "an online STATE message is taken when its timestamp is not older than the last one"


def _check_offline_publishes_death_and_leaves(trace: _Trace) -> str:
    """An offline message not older than the online one: NDEATH at once, then gone."""
    session = _watching(trace)
    will = session.connect().message
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))
    session.node_birth()
    for device in sorted(_DEVICE_METRICS):
        session.device_birth(device)
    answer = session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
    _require(
        [message.message_type for message in answer] == [MessageType.NDEATH],
        f"the offline STATE message was answered with {[m.message_type for m in answer]}",
    )
    _require(
        answer[0].payload.metrics[0].value == will.payload.metrics[0].value,
        "the NDEATH published on the way out carries another bdSeq than the session's will",
    )
    _require(not session.is_connected, "the session stayed connected after its NDEATH")
    session.connect()
    _require(
        _births_refused(session),
        "the new connection births without hearing the primary host, so the connection "
        "procedure did not start over",
    )

    unheard = _watching(trace)
    unheard.receive_state(_STATE_TOPIC, _state_bytes(False, 1))
    _require(
        not unheard.is_connected,
        "an offline STATE message with no earlier one to compare against was not honored",
    )
    return "an offline STATE message is answered with the NDEATH and the session starts over"


def _check_offline_disconnects(trace: _Trace) -> str:
    """The session leaves on an equal timestamp and on a later one."""
    for delta in (0, 1, 60_000):
        session = _publishing(trace, at=_EPOCH_MS)
        session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS + delta))
        _require(
            not session.is_connected,
            f"the session stayed on a server whose primary host went offline {delta} ms after "
            "its online message",
        )
        _require(
            _refuses(lambda session=session: session.node_data({"sf_dropped_records": 1})),
            "the session published data after leaving the server",
        )
    return "the session leaves on an offline STATE message not older than the online one"


def _check_offline_moves_to_next_server(trace: _Trace) -> str:
    """After leaving, the next connection opens the next server of the list."""
    session = _publishing(trace, servers=_SERVERS)
    _require(session.server == _SERVERS[0], f"the session started on {session.server!r}")
    session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
    session.connect()
    _require(
        session.server == _SERVERS[1],
        f"the session reconnected to {session.server!r} and not to the next server of its list",
    )
    _require(
        _births_refused(session),
        "the session births on the next server without hearing the primary host there",
    )
    return f"the session reconnects to {_SERVERS[1]}, the next server of its list"


def _check_stale_offline_ignored(trace: _Trace) -> str:
    """An offline message older than the online one moves nothing."""
    session = _publishing(trace, at=_EPOCH_MS + 500, servers=_SERVERS)
    answer = session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS + 499))
    _require(answer == (), "a stale offline STATE message was answered with a message")
    _require(
        session.is_connected and session.server == _SERVERS[0],
        "the session left its server on the death of a host session that was since replaced",
    )
    data = session.node_data({"sf_dropped_records": 2})
    _require(data.message_type is MessageType.NDATA, "the session stopped publishing")
    return "an offline STATE message older than the online one is ignored"


def _check_one_server_at_a_time(trace: _Trace) -> str:
    """The session is off one server before it is on the next."""
    session = _watching(trace, servers=_SERVERS)
    for expected in (*_SERVERS, _SERVERS[0]):
        _require(
            session.is_connected and session.server == expected,
            f"the session is on {session.server!r} where the walk puts it on {expected!r}",
        )
        session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
        _require(
            not session.is_connected,
            f"the session names the next server while it is still connected to {expected!r}",
        )
        _require(
            _refuses(lambda: session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))),
            "a session that is on no server took a message",
        )
        session.connect()
    return "the session closes on one server before its next connection opens another"


def _check_walks_to_a_server_with_the_host(trace: _Trace) -> str:
    """A server whose retained STATE says offline is left for the next one."""
    session = _watching(trace, servers=_SERVERS)
    visited = []
    for _ in range(2):
        visited.append(session.server)
        session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
        _require(not session.is_connected, f"the session stayed on {visited[-1]!r}")
        session.connect()
    visited.append(session.server)
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))
    _require(
        visited == list(_SERVERS),
        f"the session visited {visited} where its list is {list(_SERVERS)}",
    )
    _require(
        session.is_connected and not _births_refused(session),
        "the session did not settle on the server where the primary host is online",
    )
    return f"the session walks {' then '.join(visited)} and stays where the host is online"


def _check_birth_sequence_waits_on_every_server(trace: _Trace) -> str:
    """The wait holds again on each new connection, and holds a rebirth too."""
    session = _publishing(trace, servers=_SERVERS)
    session.receive_state(_STATE_TOPIC, _state_bytes(False, _EPOCH_MS))
    session.connect()
    _require(
        _births_refused(session),
        "the online STATE message of the server it left let the session birth on the next one",
    )
    _require(
        _refuses(lambda: session.handle_node_command({REBIRTH_METRIC: True})),
        "a rebirth request was answered with births while the primary host was not heard online",
    )
    session.receive_state(_STATE_TOPIC, _state_bytes(True, _EPOCH_MS))
    births = session.handle_node_command({REBIRTH_METRIC: True})
    _require(
        [message.message_type for message in births][:1] == [MessageType.NBIRTH],
        "the birth sequence stayed held after an online STATE message",
    )
    return "each connection holds its birth sequence until an online STATE message arrives"


_CHECKS: Mapping[str, Check] = {
    # ---------------------------------------------------- encoded payload
    "tck-id-message-flow-edge-node-birth-publish-will-message-payload": _is_protobuf_payload(
        lambda trace: trace.will.message
    ),
    "tck-id-message-flow-edge-node-birth-publish-nbirth-payload": _is_protobuf_payload(_nbirth),
    "tck-id-message-flow-device-birth-publish-dbirth-payload": _is_protobuf_payload(_dbirth),
    "tck-id-operational-behavior-data-publish-nbirth-values": _birth_values_present_or_null(
        _nbirth
    ),
    "tck-id-operational-behavior-data-publish-dbirth-values": _birth_values_present_or_null(
        _dbirth
    ),
    "tck-id-payloads-metric-datatype-value-type": _datatype_is_unsigned_varint,
    "tck-id-payloads-propertyset-keys-array-size": _propertyset_arrays_match,
    "tck-id-payloads-propertyset-values-array-size": _propertyset_arrays_match,
    "tck-id-payloads-metric-propertyvalue-type-type": _property_type_is_enumerated,
    "tck-id-payloads-metric-propertyvalue-type-value": _property_type_is_enumerated,
    "tck-id-payloads-metric-propertyvalue-type-req": _property_type_is_enumerated,
    "tck-id-payloads-propertyset-quality-value-type": _quality_is_int32,
    # -------------------------------------------------------- identifiers
    "tck-id-intro-group-id-string": _identifier_reaches_topic(_nbirth, 1, _GROUP_ID),
    "tck-id-intro-edge-node-id-string": _identifier_reaches_topic(_nbirth, 3, _EDGE_NODE_ID),
    "tck-id-intro-device-id-string": _identifier_reaches_topic(_dbirth, 4, _PORTAL),
    "tck-id-intro-group-id-chars": _refuses_reserved(
        lambda value: SparkplugIds(
            group_id=f"{value}:dc-01:receiving", edge_node_id="a", device_id=""
        )
    ),
    "tck-id-intro-edge-node-id-chars": _refuses_reserved(
        lambda value: SparkplugIds(group_id=_GROUP_ID, edge_node_id=value, device_id="")
    ),
    "tck-id-intro-device-id-chars": _refuses_reserved(
        lambda value: SparkplugIds(group_id=_GROUP_ID, edge_node_id=_EDGE_NODE_ID, device_id=value)
    ),
    "tck-id-topic-structure-namespace-valid-group-id": _refuses_reserved(
        lambda value: SparkplugIds(
            group_id=f"{value}:dc-01:receiving", edge_node_id="a", device_id=""
        )
    ),
    "tck-id-topic-structure-namespace-valid-edge-node-id": _refuses_reserved(
        lambda value: SparkplugIds(group_id=_GROUP_ID, edge_node_id=value, device_id="")
    ),
    "tck-id-topic-structure-namespace-valid-device-id": _refuses_reserved(
        lambda value: SparkplugIds(group_id=_GROUP_ID, edge_node_id=_EDGE_NODE_ID, device_id=value)
    ),
    "tck-id-topic-structure-namespace-unique-device-id": _check_unique_device_id,
    "tck-id-case-sensitivity-sparkplug-ids": _check_case_distinct_ids,
    "tck-id-case-sensitivity-metric-names": _check_case_distinct_metric_names,
    # ------------------------------------------------------------- topics
    "tck-id-topic-structure": _check_topic_structure,
    "tck-id-topic-structure-namespace-a": _check_namespace,
    "tck-id-topic-structure-namespace-device-id-associated-message-types": (
        _check_device_id_required
    ),
    "tck-id-topic-structure-namespace-device-id-non-associated-message-types": (
        _check_device_id_refused
    ),
    "tck-id-topics-nbirth-topic": _topic_is(_nbirth, f"{_NODE_TOPIC}/NBIRTH/{_EDGE_NODE_ID}"),
    "tck-id-topics-ndata-topic": _topic_is(_ndata, f"{_NODE_TOPIC}/NDATA/{_EDGE_NODE_ID}"),
    "tck-id-topics-ndeath-topic": _topic_is(_will, f"{_NODE_TOPIC}/NDEATH/{_EDGE_NODE_ID}"),
    "tck-id-topics-ncmd-topic": _check_ncmd_topic,
    "tck-id-topics-dbirth-topic": _topic_is(
        _dbirth, f"{_NODE_TOPIC}/DBIRTH/{_EDGE_NODE_ID}/{_PORTAL}"
    ),
    "tck-id-topics-ddata-topic": _topic_is(
        _ddata, f"{_NODE_TOPIC}/DDATA/{_EDGE_NODE_ID}/{_PORTAL}"
    ),
    "tck-id-topics-ddeath-topic": _topic_is(
        _ddeath, f"{_NODE_TOPIC}/DDEATH/{_EDGE_NODE_ID}/{_CONVEYOR}"
    ),
    "tck-id-topics-dcmd-topic": _check_dcmd_topic,
    "tck-id-message-flow-edge-node-birth-publish-nbirth-topic": _topic_is(
        _nbirth, f"{_NODE_TOPIC}/NBIRTH/{_EDGE_NODE_ID}"
    ),
    "tck-id-message-flow-edge-node-birth-publish-will-message-topic": _topic_is(
        _will, f"{_NODE_TOPIC}/NDEATH/{_EDGE_NODE_ID}"
    ),
    "tck-id-message-flow-device-birth-publish-dbirth-topic": _topic_is(
        _dbirth, f"{_NODE_TOPIC}/DBIRTH/{_EDGE_NODE_ID}/{_PORTAL}"
    ),
    "tck-id-message-flow-device-birth-publish-dbirth-match-edge-node-topic": (
        _check_dbirth_matches_node
    ),
    # ------------------------------------------------------ delivery flags
    "tck-id-topics-nbirth-mqtt": _published_delivery(_nbirth, 0, False),
    "tck-id-topics-ndata-mqtt": _published_delivery(_ndata, 0, False),
    "tck-id-topics-dbirth-mqtt": _published_delivery(_dbirth, 0, False),
    "tck-id-topics-ddata-mqtt": _published_delivery(_ddata, 0, False),
    "tck-id-topics-ddeath-mqtt": _published_delivery(_ddeath, 0, False),
    "tck-id-payloads-nbirth-qos": _published_delivery(_nbirth, 0, None),
    "tck-id-payloads-nbirth-retain": _published_delivery(_nbirth, None, False),
    "tck-id-payloads-dbirth-qos": _published_delivery(_dbirth, 0, None),
    "tck-id-payloads-dbirth-retain": _published_delivery(_dbirth, None, False),
    "tck-id-payloads-ndata-qos": _published_delivery(_ndata, 0, None),
    "tck-id-payloads-ndata-retain": _published_delivery(_ndata, None, False),
    "tck-id-payloads-ddata-qos": _published_delivery(_ddata, 0, None),
    "tck-id-payloads-ddata-retain": _published_delivery(_ddata, None, False),
    "tck-id-message-flow-edge-node-birth-publish-nbirth-qos": _published_delivery(_nbirth, 0, None),
    "tck-id-message-flow-edge-node-birth-publish-nbirth-retained": _published_delivery(
        _nbirth, None, False
    ),
    "tck-id-message-flow-device-birth-publish-dbirth-qos": _published_delivery(_dbirth, 0, None),
    "tck-id-message-flow-device-birth-publish-dbirth-retained": _published_delivery(
        _dbirth, None, False
    ),
    "tck-id-payloads-ndeath-will-message-qos": _check_will_qos,
    "tck-id-payloads-ndeath-will-message-retain": _check_will_retain,
    "tck-id-message-flow-edge-node-birth-publish-will-message-qos": _check_will_qos,
    "tck-id-message-flow-edge-node-birth-publish-will-message-will-retained": _check_will_retain,
    # --------------------------------------------------------- the sequence
    "tck-id-topics-nbirth-seq-num": _check_nbirth_seq_zero,
    "tck-id-payloads-sequence-num-always-included": _check_seq_always_present,
    "tck-id-payloads-sequence-num-req-nbirth": _seq_present(_nbirth),
    "tck-id-payloads-sequence-num-incrementing": _check_seq_wraps,
    "tck-id-payloads-nbirth-seq": _seq_present(_nbirth),
    "tck-id-message-flow-edge-node-birth-publish-nbirth-payload-seq": _seq_present(_nbirth),
    "tck-id-topics-dbirth-seq": _seq_follows(_dbirth_first, _nbirth),
    "tck-id-payloads-dbirth-seq": _seq_present(_dbirth),
    "tck-id-payloads-dbirth-seq-inc": _seq_follows(_dbirth_first, _nbirth),
    "tck-id-message-flow-device-birth-publish-dbirth-payload-seq": _seq_follows(
        _dbirth_first, _nbirth
    ),
    "tck-id-topics-ndata-seq-num": _seq_follows(_ndata, _dbirth),
    "tck-id-payloads-ndata-seq": _seq_present(_ndata),
    "tck-id-payloads-ndata-seq-inc": _seq_follows(_ndata, _dbirth),
    "tck-id-topics-ddata-seq-num": _seq_follows(_ddata, _ndata),
    "tck-id-payloads-ddata-seq": _seq_present(_ddata),
    "tck-id-payloads-ddata-seq-inc": _seq_follows(_ddata, _ndata),
    "tck-id-topics-ddeath-seq-num": _seq_follows(_ddeath, _ddata),
    "tck-id-payloads-ddeath-seq": _seq_present(_ddeath),
    "tck-id-payloads-ddeath-seq-inc": _seq_follows(_ddeath, _ddata),
    "tck-id-payloads-ddeath-seq-number": _seq_present(_ddeath),
    "tck-id-topics-ndeath-seq": _check_ndeath_seq_absent,
    "tck-id-payloads-ndeath-seq": _check_ndeath_seq_absent,
    # ------------------------------------------------------------- the will
    "tck-id-message-flow-edge-node-birth-publish-connect": _check_connect_first,
    "tck-id-message-flow-edge-node-birth-publish-will-message": _check_will_returned,
    "tck-id-payloads-ndeath-will-message": _check_will_is_ndeath,
    "tck-id-topics-ndeath-payload": _check_ndeath_payload,
    "tck-id-payloads-ndeath-bdseq": _check_bdseq_matches_will,
    "tck-id-payloads-ndeath-will-message-publisher": _check_intentional_disconnect,
    "tck-id-operational-behavior-edge-node-intentional-disconnect-ndeath": (
        _check_intentional_disconnect
    ),
    # ------------------------------------------------------------- the bdSeq
    "tck-id-topics-nbirth-bdseq-included": _check_bdseq_present,
    "tck-id-payloads-nbirth-bdseq": _check_bdseq_present,
    "tck-id-topics-nbirth-bdseq-matching": _check_bdseq_matches_will,
    "tck-id-payloads-nbirth-bdseq-repeat": _check_bdseq_matches_will,
    "tck-id-topics-nbirth-bdseq-increment": _check_bdseq_increments,
    "tck-id-message-flow-edge-node-birth-publish-will-message-payload-bdSeq": _bdseq_datatype(
        _will
    ),
    "tck-id-message-flow-edge-node-birth-publish-nbirth-payload-bdSeq": _bdseq_datatype(_nbirth),
    # ----------------------------------------------------------- the metrics
    "tck-id-topics-nbirth-metrics": _every_metric(
        _nbirth,
        lambda m: m.name is not None and m.datatype is not None,
        "a metric carries a name and a datatype",
    ),
    "tck-id-topics-dbirth-metrics": _every_metric(
        _dbirth,
        lambda m: m.name is not None and m.datatype is not None,
        "a metric carries a name and a datatype",
    ),
    "tck-id-payloads-name-requirement": _every_metric(
        _nbirth, lambda m: m.name is not None, "a metric carries its name"
    ),
    "tck-id-payloads-alias-birth-requirement": _check_birth_metrics_named_and_aliased,
    "tck-id-payloads-alias-data-cmd-requirement": _check_data_metrics_aliased_only,
    "tck-id-payloads-alias-uniqueness": _check_alias_uniqueness,
    "tck-id-payloads-name-birth-data-requirement": _check_metric_timestamps,
    "tck-id-payloads-metric-datatype-req": _every_metric(
        _dbirth, lambda m: m.datatype is not None, "a metric carries its datatype"
    ),
    "tck-id-payloads-metric-datatype-not-req": _every_metric(
        _ddata, lambda m: m.datatype is None, "a metric leaves the datatype out"
    ),
    "tck-id-payloads-metric-datatype-value": _check_datatype_enumerated,
    "tck-id-payloads-propertyset-quality-value-value": _check_quality_codes,
    "tck-id-topics-nbirth-metric-reqs": _undeclared_refused(
        lambda s: s.node_data({"never_declared": 1})
    ),
    "tck-id-topics-dbirth-metric-reqs": _undeclared_refused(
        lambda s: s.device_data(_PORTAL, {"never_declared": 1})
    ),
    "tck-id-operational-behavior-data-publish-nbirth": _undeclared_refused(
        lambda s: s.node_data({"never_declared": 1})
    ),
    "tck-id-operational-behavior-data-publish-dbirth": _undeclared_refused(
        lambda s: s.device_data(_PORTAL, {"never_declared": 1})
    ),
    "tck-id-topics-nbirth-rebirth-metric": _check_rebirth_metric_present,
    "tck-id-payloads-nbirth-rebirth-req": _check_rebirth_metric_value,
    "tck-id-operational-behavior-data-commands-rebirth-name": _check_rebirth_metric_present,
    "tck-id-operational-behavior-data-commands-rebirth-datatype": _check_rebirth_metric_datatype,
    "tck-id-operational-behavior-data-commands-rebirth-value": _check_rebirth_metric_value,
    "tck-id-operational-behavior-data-commands-rebirth-name-aliases": (
        _check_rebirth_metric_unaliased
    ),
    # ------------------------------------------------------------ timestamps
    "tck-id-topics-nbirth-timestamp": _payload_timestamp(_nbirth),
    "tck-id-topics-dbirth-timestamp": _payload_timestamp(_dbirth),
    "tck-id-topics-ndata-timestamp": _payload_timestamp(_ndata),
    "tck-id-topics-ddata-timestamp": _payload_timestamp(_ddata),
    "tck-id-payloads-nbirth-timestamp": _payload_timestamp(_nbirth),
    "tck-id-payloads-dbirth-timestamp": _payload_timestamp(_dbirth),
    "tck-id-payloads-ndata-timestamp": _payload_timestamp(_ndata),
    "tck-id-payloads-ddata-timestamp": _payload_timestamp(_ddata),
    "tck-id-payloads-ddeath-timestamp": _payload_timestamp(_ddeath),
    "tck-id-payloads-timestamp-in-UTC": _utc_timestamp(lambda t: t.nbirth.payload.timestamp),
    "tck-id-payloads-metric-timestamp-in-UTC": _utc_timestamp(
        lambda t: t.metric(t.nbirth, BDSEQ_METRIC).timestamp or 0
    ),
    # -------------------------------------------------------------- ordering
    "tck-id-principles-birth-certificates-order": _check_birth_first,
    "tck-id-message-flow-device-birth-publish-nbirth-wait": _check_dbirth_after_nbirth,
    "tck-id-payloads-dbirth-order": _data_before_all_births(
        lambda s: s.device_data(_PORTAL, {"read_rate": 0.5})
    ),
    "tck-id-payloads-ndata-order": _data_before_all_births(
        lambda s: s.node_data({"sf_dropped_records": 1})
    ),
    "tck-id-payloads-ddata-order": _data_before_all_births(
        lambda s: s.device_data(_PORTAL, {"read_rate": 0.5})
    ),
    "tck-id-operational-behavior-data-publish-nbirth-order": _check_chronological(_nbirth, _ndata),
    "tck-id-operational-behavior-data-publish-dbirth-order": _check_chronological(_dbirth, _ddata),
    # --------------------------------------------------- report by exception
    "tck-id-principles-rbe-recommended": _only_changed(
        lambda s: s.device_data(_PORTAL, {"read_rate": 0.5}), 1
    ),
    "tck-id-topics-ndata-payload": _only_changed(
        lambda s: s.node_data({"sf_dropped_records": 1}), 1
    ),
    "tck-id-topics-ddata-payload": _only_changed(
        lambda s: s.device_data(_PORTAL, {"read_rate": 0.5}), 1
    ),
    "tck-id-operational-behavior-data-publish-nbirth-change": _only_changed(
        lambda s: s.node_data({"sf_dropped_records": 1}), 1
    ),
    "tck-id-operational-behavior-data-publish-dbirth-change": _only_changed(
        lambda s: s.device_data(_PORTAL, {"read_rate": 0.5}), 1
    ),
    # -------------------------------------------------------------- lifecycle
    "tck-id-operational-behavior-device-ddeath": _check_ddeath,
    "tck-id-operational-behavior-data-commands-rebirth-action-1": _check_rebirth_stops_data,
    "tck-id-operational-behavior-data-commands-rebirth-action-2": _check_rebirth_sequence,
    "tck-id-operational-behavior-data-commands-rebirth-action-3": _check_rebirth_keeps_bdseq,
    # ------------------------------------------------- the primary host watch
    "tck-id-message-flow-edge-node-birth-publish-phid-wait": _check_births_wait_for_the_host,
    "tck-id-message-flow-edge-node-birth-publish-phid-wait-id": (_check_state_topic_names_the_host),
    "tck-id-message-flow-edge-node-birth-publish-phid-wait-online": _check_online_flag_is_true,
    "tck-id-message-flow-edge-node-birth-publish-phid-wait-timestamp": (
        _check_online_timestamp_not_older
    ),
    "tck-id-message-flow-edge-node-birth-publish-phid-offline": (
        _check_offline_publishes_death_and_leaves
    ),
    "tck-id-operational-behavior-edge-node-termination-host-offline": _check_offline_disconnects,
    "tck-id-operational-behavior-edge-node-termination-host-offline-reconnect": (
        _check_offline_moves_to_next_server
    ),
    "tck-id-operational-behavior-edge-node-termination-host-offline-timestamp": (
        _check_stale_offline_ignored
    ),
    "tck-id-operational-behavior-primary-application-state-with-multiple-servers-single-server": (
        _check_one_server_at_a_time
    ),
    "tck-id-operational-behavior-primary-application-state-with-multiple-servers-walk": (
        _check_walks_to_a_server_with_the_host
    ),
    "tck-id-operational-behavior-edge-node-birth-sequence-wait": (
        _check_birth_sequence_waits_on_every_server
    ),
}


# ------------------------------------------------------------ the host checks


#: A host check plays the sessions it needs and returns what it observed, or
#: raises `_CheckFailed`. It takes no trace: most host assertions are about an
#: instant relative to another one, so each check moves its own clock.
HostCheck = Callable[[], str]


def _host_clock() -> SimClock:
    """A clock of one tick a millisecond, so a step reads as milliseconds."""
    return SimClock(tick_hz=1_000)


def _step(clock: SimClock, ms: int) -> None:
    clock.advance_to(SimInstant(int(clock.now()) + ms))


def _utc_ms(clock: SimClock) -> int:
    """What a session on this clock reads as the current UTC instant."""
    return _EPOCH_MS + int(clock.now())


def _new_host(clock: Clock, *, reorder_timeout_ms: int | None = None) -> HostAppSession:
    """The Host Application under test."""
    if reorder_timeout_ms is None:
        return HostAppSession(host_id=_HOST_ID, clock=clock, epoch_ms=_EPOCH_MS)
    return HostAppSession(
        host_id=_HOST_ID, clock=clock, epoch_ms=_EPOCH_MS, reorder_timeout_ms=reorder_timeout_ms
    )


@dataclass(frozen=True, slots=True)
class _HostStates:
    """The STATE messages of one host session, and the instant of each step."""

    connect: HostConnect
    connected_at: int
    subscriptions: tuple[str, ...]
    birth: StateMessage
    born_at: int
    death: StateMessage
    died_at: int


def _host_states() -> _HostStates:
    """One host session from its CONNECT to its death, with time between the steps."""
    clock = _host_clock()
    _step(clock, 1_250)
    host = _new_host(clock)
    connected_at = _utc_ms(clock)
    connect = host.connect()
    _step(clock, 40)
    subscriptions = host.subscribe()
    _step(clock, 40)
    born_at = _utc_ms(clock)
    birth = host.birth()
    _step(clock, 5_000)
    died_at = _utc_ms(clock)
    death = host.disconnect()
    return _HostStates(
        connect=connect,
        connected_at=connected_at,
        subscriptions=subscriptions,
        birth=birth,
        born_at=born_at,
        death=death,
        died_at=died_at,
    )


def _will_of(states: _HostStates) -> StateMessage:
    will = states.connect.will
    _require(isinstance(will, StateMessage), f"the CONNECT carries {will!r} where its will goes")
    return will


def _birth_of(states: _HostStates) -> StateMessage:
    _require(isinstance(states.birth, StateMessage), f"the birth is {states.birth!r}")
    return states.birth


def _death_of(states: _HostStates) -> StateMessage:
    _require(isinstance(states.death, StateMessage), f"the disconnect handed back {states.death!r}")
    return states.death


@dataclass(frozen=True, slots=True)
class _HostScene:
    """A host that is online and an edge node whose births it has taken."""

    clock: SimClock
    host: HostAppSession
    edge: EdgeNodeSession
    #: The NDEATH the edge node registered as its will.
    will: Message

    def step(self, ms: int) -> None:
        _step(self.clock, ms)

    def now(self) -> int:
        return _utc_ms(self.clock)

    def node(self) -> HostNodeState:
        return self.host.node(_GROUP_ID, _EDGE_NODE_ID)

    def device(self, device_id: str) -> HostDeviceState:
        for device in self.node().devices:
            if device.device_id == device_id:
                return device
        raise _CheckFailed(f"the host holds no device {device_id!r}")

    def gap(self) -> tuple[Message, Message]:
        """Two data messages in the order the edge node published them."""
        first = self.edge.device_data(_PORTAL, {"read_rate": 0.5})
        second = self.edge.device_data(_PORTAL, {"read_rate": 0.9})
        return (first, second)


def _host_scene(*, reorder_timeout_ms: int | None = None) -> _HostScene:
    clock = _host_clock()
    host = _new_host(clock, reorder_timeout_ms=reorder_timeout_ms)
    host.connect()
    host.subscribe()
    host.birth()
    edge = _new_session(clock)
    will = edge.connect().message
    births = [edge.node_birth(), *(edge.device_birth(device) for device in (_CONVEYOR, _PORTAL))]
    for message in births:
        answered = host.receive(message)
        _require(answered == (), f"a {message.message_type} in order drew {len(answered)} commands")
    return _HostScene(clock=clock, host=host, edge=edge, will=will)


def _state_document(message: StateMessage) -> Mapping[str, object]:
    """The JSON object a STATE payload decodes to."""
    try:
        document = json.loads(message.payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise _CheckFailed(f"the payload {message.payload!r} is not JSON in UTF-8") from error
    _require(isinstance(document, dict), f"the payload decodes to {document!r}, not an object")
    return document


def _state_topic(pick: Callable[[_HostStates], StateMessage], what: str) -> HostCheck:
    """One STATE message is addressed by the namespace, STATE, and the host id."""

    def check() -> str:
        message = pick(_host_states())
        _require(
            message.topic == _STATE_TOPIC,
            f"the {what} is addressed {message.topic!r}, not {_STATE_TOPIC!r}",
        )
        return f"the {what} is addressed {message.topic!r}"

    return check


def _state_payload(
    pick: Callable[[_HostStates], StateMessage], what: str, online: bool
) -> HostCheck:
    """One STATE payload is JSON carrying the online flag and a UTC timestamp."""

    def check() -> str:
        document = _state_document(pick(_host_states()))
        _require(
            sorted(document) == ["online", "timestamp"],
            f"the {what} payload carries the keys {sorted(document)}",
        )
        _require(
            document["online"] is online,
            f"the {what} payload says online is {document['online']!r}",
        )
        timestamp = document["timestamp"]
        _require(
            isinstance(timestamp, int) and not isinstance(timestamp, bool),
            f"the {what} timestamp is {timestamp!r}, not a whole number of milliseconds",
        )
        _require(
            isinstance(timestamp, int) and timestamp >= _UTC_FLOOR_MS,
            f"the {what} timestamp {timestamp!r} does not read as a UTC instant",
        )
        return f"the {what} payload is {dict(document)}"

    return check


def _state_delivery(
    pick: Callable[[_HostStates], StateMessage], what: str, qos: int | None, retain: bool | None
) -> HostCheck:
    """The delivery flags one STATE message carries."""

    def check() -> str:
        message = pick(_host_states())
        if qos is not None:
            _require(message.qos == qos, f"the {what} goes out at QoS {message.qos}")
        if retain is not None:
            _require(message.retain is retain, f"the {what} goes out with retain {message.retain}")
        return f"the {what} goes out at QoS {message.qos} retain {message.retain}"

    return check


def _host_will_registered() -> str:
    """The CONNECT carries a will, and the will is the death certificate."""
    will = _will_of(_host_states())
    _require(will.online is False, "the will says the host is online")
    return f"the CONNECT carries a will on {will.topic!r} saying the host is offline"


def _host_will_stamped_at_connect() -> str:
    """The will carries the UTC instant of the CONNECT that registered it."""
    states = _host_states()
    will = _will_of(states)
    _require(
        will.timestamp == states.connected_at,
        f"the will is stamped {will.timestamp} and the CONNECT was made at {states.connected_at}",
    )
    return f"the will is stamped {will.timestamp}, the instant of the CONNECT"


def _host_subscribes_to_state_and_namespace() -> str:
    """The subscriptions hold the host's own STATE topic and a namespace filter."""
    filters = _host_states().subscriptions
    _require(_STATE_TOPIC in filters, f"the host subscribes to {filters}, not its own STATE topic")
    namespace = [
        topic_filter
        for topic_filter in filters
        if topic_filter != _STATE_TOPIC and topic_filter.split("/")[0] == NAMESPACE
    ]
    _require(bool(namespace), f"the host subscribes to {filters}, and nothing of the namespace")
    return f"the host subscribes to {filters}"


def _host_subscribes_to_own_state() -> str:
    """The host subscribes to its own STATE topic once it has connected."""
    host = _new_host(_host_clock())
    _require(_refuses(host.subscribe), "the host subscribed before it connected")
    host.connect()
    filters = host.subscribe()
    _require(_STATE_TOPIC in filters, f"the host subscribes to {filters}, not its own STATE topic")
    return f"after its CONNECT the host subscribes to {_STATE_TOPIC!r}"


def _host_subscribes_before_birth() -> str:
    """No STATE message goes out before the subscriptions are made."""
    host = _new_host(_host_clock())
    host.connect()
    _require(_refuses(host.birth), "the birth went out before the host subscribed")
    host.subscribe()
    birth = host.birth()
    _require(isinstance(birth, StateMessage), f"the birth after subscribing is {birth!r}")
    return "the birth is refused until the host has subscribed"


def _host_birth_follows_subscriptions() -> str:
    """Once connected and subscribed, the host publishes a birth saying it is online."""
    states = _host_states()
    birth = _birth_of(states)
    _require(birth.online is True, "the birth says the host is offline")
    _require(birth.topic in states.subscriptions, f"the birth goes out on {birth.topic!r}")
    return f"the birth goes out on {birth.topic!r}, which the host subscribed to first"


def _host_birth_is_first_publish() -> str:
    """Nothing is published, and nothing is taken, before the birth."""
    clock = _host_clock()
    host = _new_host(clock)
    host.connect()
    host.subscribe()
    _require(
        _refuses(lambda: host.rebirth_request(_GROUP_ID, _EDGE_NODE_ID)),
        "a command went out before the birth",
    )
    _require(_refuses(host.disconnect), "a death went out before the birth")
    edge = _new_session(clock)
    edge.connect()
    nbirth = edge.node_birth()
    _require(_refuses(lambda: host.receive(nbirth)), "a message was taken before the birth")
    host.birth()
    _require(host.receive(nbirth) == (), "the first NBIRTH after the birth drew a command")
    return "a command, a death, and a received message are each refused until the birth"


def _host_birth_repeats_will_timestamp() -> str:
    """The birth carries the timestamp of the will, not the instant it is sent."""
    states = _host_states()
    will, birth = _will_of(states), _birth_of(states)
    _require(states.born_at != states.connected_at, "the birth and the CONNECT share an instant")
    _require(
        birth.timestamp == will.timestamp,
        f"the birth is stamped {birth.timestamp} and the will {will.timestamp}",
    )
    return f"the birth, sent at {states.born_at}, is stamped {birth.timestamp} as the will is"


def _host_state_follows_the_session() -> str:
    """STATE says offline in the will, online at the birth, offline at the death."""
    states = _host_states()
    messages = (_will_of(states), _birth_of(states), _death_of(states))
    for message in messages:
        _require(
            message.topic.split("/")[:2] == [NAMESPACE, MessageType.STATE.value],
            f"a certificate of the host is addressed {message.topic!r}, which is not STATE",
        )
    flags = [message.online for message in messages]
    _require(flags == [False, True, False], f"the will, birth, and death say online is {flags}")
    return "the will says offline, the birth online, and the death offline, each on STATE"


def _host_answers_its_own_offline_state() -> str:
    """A STATE on the host's own id saying offline is answered with the birth."""
    clock = _host_clock()
    host = _new_host(clock)
    will = host.connect().will
    host.subscribe()
    host.birth()
    _step(clock, 3_000)
    other = host.receive_state(f"{NAMESPACE}/STATE/historian-02", will.payload)
    _require(other is None, "the host answered a STATE on another host's id")
    answer = host.receive_state(_STATE_TOPIC, will.payload)
    _require(
        isinstance(answer, StateMessage), f"an offline STATE on the host's own id drew {answer!r}"
    )
    _require(answer is not None and answer.online is True, "the answer says the host is offline")
    _require(
        answer is not None and answer.timestamp == will.timestamp,
        "the answer is not stamped as the will is",
    )
    return "an offline STATE on the host's own id is answered with the birth again"


def _host_death_precedes_the_close() -> str:
    """Closing the session hands back the death, stamped with the instant of the close."""
    states = _host_states()
    death = _death_of(states)
    _require(death.online is False, "the death says the host is online")
    _require(
        death.timestamp == states.died_at,
        f"the death is stamped {death.timestamp} and the session closed at {states.died_at}",
    )
    return (
        f"closing the session hands back a death stamped {death.timestamp}; the session has "
        "one way to close, whether or not a DISCONNECT packet follows"
    )


def _ndeath_scene() -> _HostScene:
    """A scene whose edge node's will reached the host six seconds after it was written."""
    scene = _host_scene()
    scene.step(6_000)
    _require(scene.will.payload.timestamp != scene.now(), "the will and the host share an instant")
    scene.host.receive(scene.will)
    return scene


def _host_ndeath_node_offline() -> str:
    """An NDEATH puts the node offline at the host's own UTC time."""
    scene = _ndeath_scene()
    node = scene.node()
    _require(not node.online, "the node is online after its NDEATH")
    _require(
        node.offline_at == scene.now(),
        f"the node went offline at {node.offline_at}; the host read {scene.now()} and the "
        f"payload says {scene.will.payload.timestamp}",
    )
    return f"the node is offline at {node.offline_at}, the host's own instant"


def _host_ndeath_node_metrics_stale() -> str:
    """An NDEATH marks the metrics of the NBIRTH stale at the host's own UTC time."""
    scene = _ndeath_scene()
    metrics = scene.node().metrics
    _require(bool(metrics), "the host holds no metric of the NBIRTH")
    fresh = [metric.name for metric in metrics if metric.quality is not Quality.STALE]
    _require(not fresh, f"after the NDEATH these node metrics are not stale: {fresh}")
    dated = {metric.stale_at for metric in metrics}
    _require(dated == {scene.now()}, f"the node metrics went stale at {sorted(map(str, dated))}")
    return f"{len(metrics)} node metrics are stale at {scene.now()}"


def _host_ndeath_devices_offline() -> str:
    """An NDEATH puts every device of the node offline at the host's own UTC time."""
    scene = _ndeath_scene()
    devices = scene.node().devices
    _require(len(devices) == len(_DEVICE_METRICS), f"the host holds {len(devices)} devices")
    online = [device.device_id for device in devices if device.online]
    _require(not online, f"after the NDEATH these devices are online: {online}")
    dated = {device.offline_at for device in devices}
    _require(dated == {scene.now()}, f"the devices went offline at {sorted(map(str, dated))}")
    return f"{len(devices)} devices are offline at {scene.now()}"


def _host_ndeath_device_metrics_stale() -> str:
    """An NDEATH marks the metrics of every DBIRTH stale at the host's own UTC time."""
    scene = _ndeath_scene()
    metrics = [metric for device in scene.node().devices for metric in device.metrics]
    _require(bool(metrics), "the host holds no metric of a DBIRTH")
    fresh = [metric.name for metric in metrics if metric.quality is not Quality.STALE]
    _require(not fresh, f"after the NDEATH these device metrics are not stale: {fresh}")
    dated = {metric.stale_at for metric in metrics}
    _require(dated == {scene.now()}, f"the device metrics went stale at {sorted(map(str, dated))}")
    return f"{len(metrics)} device metrics are stale at {scene.now()}"


def _ddeath_scene() -> tuple[_HostScene, Message]:
    """A scene whose conveyor died 900 ms before the host heard of it."""
    scene = _host_scene()
    scene.step(100)
    death = scene.edge.device_death(_CONVEYOR)
    scene.step(900)
    _require(death.payload.timestamp != scene.now(), "the DDEATH and the host share an instant")
    scene.host.receive(death)
    return scene, death


def _host_ddeath_device_offline() -> str:
    """A DDEATH puts that device offline at the timestamp of the payload."""
    scene, death = _ddeath_scene()
    conveyor = scene.device(_CONVEYOR)
    _require(not conveyor.online, "the device is online after its DDEATH")
    _require(
        conveyor.offline_at == death.payload.timestamp,
        f"the device went offline at {conveyor.offline_at}; the payload says "
        f"{death.payload.timestamp} and the host read {scene.now()}",
    )
    _require(scene.device(_PORTAL).online, "a DDEATH took another device offline")
    _require(scene.node().online, "a DDEATH took the edge node offline")
    return f"the device is offline at {conveyor.offline_at}, the timestamp of the DDEATH"


def _host_ddeath_device_metrics_stale() -> str:
    """A DDEATH marks the metrics of that DBIRTH stale at the timestamp of the payload."""
    scene, death = _ddeath_scene()
    metrics = scene.device(_CONVEYOR).metrics
    _require(bool(metrics), "the host holds no metric of the DBIRTH")
    fresh = [metric.name for metric in metrics if metric.quality is not Quality.STALE]
    _require(not fresh, f"after the DDEATH these metrics are not stale: {fresh}")
    dated = {metric.stale_at for metric in metrics}
    _require(
        dated == {death.payload.timestamp},
        f"the metrics went stale at {sorted(map(str, dated))}, not {death.payload.timestamp}",
    )
    others = [m.name for m in scene.device(_PORTAL).metrics if m.quality is Quality.STALE]
    _require(not others, f"a DDEATH marked metrics of another device stale: {others}")
    return f"{len(metrics)} metrics of the device are stale at {death.payload.timestamp}"


def _host_reorder_timeout_is_configurable() -> str:
    """A session waits the reorder timeout it was given."""
    for timeout in (500, 4_000):
        scene = _host_scene(reorder_timeout_ms=timeout)
        _first, second = scene.gap()
        scene.host.receive(second)
        deadline = scene.node().reorder_deadline
        _require(
            deadline == scene.now() + timeout,
            f"a session given {timeout} ms set its timer to {deadline}, at {scene.now()}",
        )
    return "a session given 500 ms and one given 4000 ms each set the timer they were given"


def _host_reorder_timer_starts() -> str:
    """A sequence number out of order starts the timer and is not processed."""
    scene = _host_scene()
    _first, second = scene.gap()
    commands = scene.host.receive(second)
    node = scene.node()
    _require(node.reorder_deadline is not None, "a sequence number out of order started no timer")
    _require(commands == (), "a rebirth was asked for before the timer ran")
    _require(node.held == 1, f"the host holds {node.held} messages for the missing one")
    return f"seq {second.payload.seq} ahead of its turn started a timer to {node.reorder_deadline}"


def _host_reorder_timeout_requests_rebirth() -> str:
    """When the timer runs out the host asks the edge node for a rebirth."""
    scene = _host_scene()
    _first, second = scene.gap()
    scene.host.receive(second)
    scene.step(scene.host.reorder_timeout_ms - 1)
    _require(scene.host.poll() == (), "a rebirth was asked for before the timer ran out")
    scene.step(1)
    commands = scene.host.poll()
    _require(len(commands) == 1, f"the timer running out drew {len(commands)} commands")
    request = commands[0]
    _require(request.message_type is MessageType.NCMD, f"the request is a {request.message_type}")
    written = {metric.name: metric.value for metric in request.payload.metrics}
    _require(written == {REBIRTH_METRIC: True}, f"the request writes {written}")
    return f"the timer running out drew one NCMD writing {written}"


def _host_reorder_gap_filled_cancels() -> str:
    """The missing message arriving in time stops the timer, and no rebirth is asked for."""
    scene = _host_scene()
    first, second = scene.gap()
    scene.host.receive(second)
    scene.step(scene.host.reorder_timeout_ms - 1)
    commands = scene.host.receive(first)
    node = scene.node()
    _require(commands == (), "the missing message arriving in time drew a command")
    _require(node.reorder_deadline is None, f"the timer still runs to {node.reorder_deadline}")
    _require(node.held == 0, f"{node.held} messages are still held")
    held = next(m for m in scene.device(_PORTAL).metrics if m.name == "read_rate")
    _require(held.value == 0.9, f"the metric holds {held.value!r}, so the order was not kept")
    scene.step(10 * scene.host.reorder_timeout_ms)
    _require(scene.host.poll() == (), "a rebirth was asked for after the gap was filled")
    return "the missing message arrived 1 ms inside the timeout and the timer stopped"


@dataclass(frozen=True, slots=True)
class _HostCommands:
    """One command of each kind, sent 750 ms into a session."""

    scene: _HostScene
    sent_at: int
    rebirth: Message
    ncmd: Message
    dcmd: Message


def _host_commands() -> _HostCommands:
    scene = _host_scene()
    scene.step(750)
    return _HostCommands(
        scene=scene,
        sent_at=scene.now(),
        rebirth=scene.host.rebirth_request(_GROUP_ID, _EDGE_NODE_ID),
        ncmd=scene.host.node_command(_GROUP_ID, _EDGE_NODE_ID, {"sf_dropped_records": 0}),
        dcmd=scene.host.device_command(_GROUP_ID, _EDGE_NODE_ID, _PORTAL, {"read_rate": 0.5}),
    )


def _ncmd(commands: _HostCommands) -> Message:
    return commands.ncmd


def _dcmd(commands: _HostCommands) -> Message:
    return commands.dcmd


def _rebirth_request(commands: _HostCommands) -> Message:
    return commands.rebirth


def _command_timestamp(pick: Callable[[_HostCommands], Message]) -> HostCheck:
    """A command payload carries the instant the host sent it."""

    def check() -> str:
        commands = _host_commands()
        message = pick(commands)
        _require(
            message.payload.timestamp == commands.sent_at,
            f"the {message.message_type} is stamped {message.payload.timestamp} and was sent "
            f"at {commands.sent_at}",
        )
        return f"the {message.message_type} is stamped {message.payload.timestamp}"

    return check


def _command_payload(
    pick: Callable[[_HostCommands], Message], expected: Mapping[str, object]
) -> HostCheck:
    """A command carries the metrics to be written, by name, with their values."""

    def check() -> str:
        message = pick(_host_commands())
        written = {metric.name: metric.value for metric in message.payload.metrics}
        _require(written == expected, f"the {message.message_type} writes {written}")
        return f"the {message.message_type} writes {written}"

    return check


def _command_seq_absent(pick: Callable[[_HostCommands], Message]) -> HostCheck:
    """A command carries no sequence number."""

    def check() -> str:
        message = pick(_host_commands())
        _require(
            message.payload.seq is None,
            f"the {message.message_type} carries seq {message.payload.seq}",
        )
        return f"the {message.message_type} carries no sequence number"

    return check


def _command_delivery(
    pick: Callable[[_HostCommands], Message], qos: int | None, retain: bool | None
) -> HostCheck:
    """The delivery flags a command goes out with."""

    def check() -> str:
        message = pick(_host_commands())
        kind = message.message_type
        if qos is not None:
            _require(message.qos == qos, f"the {kind} goes out at QoS {message.qos}")
        if retain is not None:
            _require(message.retain is retain, f"the {kind} goes out with retain {message.retain}")
        return f"the {kind} goes out at QoS {message.qos} retain {message.retain}"

    return check


def _command_verb(
    pick: Callable[[_HostCommands], Message], kind: MessageType, topic: str
) -> HostCheck:
    """A command travels under its own verb, on the topic of that verb."""

    def check() -> str:
        message = pick(_host_commands())
        _require(message.message_type is kind, f"the command travels as a {message.message_type}")
        _require(message.topic == topic, f"the command is addressed {message.topic!r}")
        return f"the command travels as a {kind} on {message.topic!r}"

    return check


def _host_rebirth_request_name() -> str:
    """A rebirth request names the rebirth metric, and the edge node acts on that name alone."""
    commands = _host_commands()
    names = [metric.name for metric in commands.rebirth.payload.metrics]
    _require(names == [REBIRTH_METRIC], f"the rebirth request names {names}")
    edge = commands.scene.edge
    _require(
        edge.handle_node_command({"Node Control/Something Else": True}) == (),
        "a command under another name triggered a rebirth",
    )
    _require(
        bool(edge.handle_node_command({REBIRTH_METRIC: True})),
        f"a command named {REBIRTH_METRIC!r} triggered nothing",
    )
    return f"the rebirth request names {REBIRTH_METRIC!r}, and the edge node acts on it alone"


def _host_rebirth_request_value() -> str:
    """A rebirth request carries true, and the edge node acts on true alone."""
    commands = _host_commands()
    values = [metric.value for metric in commands.rebirth.payload.metrics]
    _require(len(values) == 1 and values[0] is True, f"the rebirth request carries {values}")
    edge = commands.scene.edge
    _require(
        edge.handle_node_command({REBIRTH_METRIC: False}) == (),
        "a false rebirth command triggered a rebirth",
    )
    _require(
        bool(edge.handle_node_command({REBIRTH_METRIC: True})),
        "a true rebirth command triggered nothing",
    )
    return "the rebirth request carries true, and the edge node acts on a true value alone"


def _host_ncmd_names_a_declared_metric() -> str:
    """An NCMD on a metric the NBIRTH did not declare is refused."""
    host = _host_scene().host
    _require(
        _refuses(lambda: host.node_command(_GROUP_ID, _EDGE_NODE_ID, {"never_declared": 1})),
        "an NCMD went out on a metric the NBIRTH did not declare",
    )
    host.node_command(_GROUP_ID, _EDGE_NODE_ID, {"sf_dropped_records": 1})
    return "an NCMD on an undeclared metric is refused and one on a declared metric goes out"


def _host_dcmd_names_a_declared_metric() -> str:
    """A DCMD on a metric the DBIRTH did not declare is refused."""
    host = _host_scene().host
    _require(
        _refuses(
            lambda: host.device_command(_GROUP_ID, _EDGE_NODE_ID, _PORTAL, {"motor_temp_c": 20.0})
        ),
        "a DCMD went out on a metric the DBIRTH of that device did not declare",
    )
    host.device_command(_GROUP_ID, _EDGE_NODE_ID, _PORTAL, {"unique_epcs": 0})
    return "a DCMD on an undeclared metric is refused and one on a declared metric goes out"


def _refuses_node_write(host: HostAppSession, value: object) -> bool:
    return _refuses(
        lambda: host.node_command(_GROUP_ID, _EDGE_NODE_ID, {"sf_dropped_records": value})
    )


def _refuses_device_write(host: HostAppSession, name: str, value: object) -> bool:
    return _refuses(lambda: host.device_command(_GROUP_ID, _EDGE_NODE_ID, _PORTAL, {name: value}))


def _host_ncmd_value_fits_the_datatype() -> str:
    """An NCMD value the datatype of the metric cannot hold is refused."""
    host = _host_scene().host
    for value in ("many", -1, True):
        _require(_refuses_node_write(host, value), f"an NCMD wrote {value!r} to a UInt64 metric")
    host.node_command(_GROUP_ID, _EDGE_NODE_ID, {"sf_dropped_records": 7})
    return "an NCMD writing a string, a negative, or a boolean to a UInt64 metric is refused"


def _host_dcmd_value_fits_the_datatype() -> str:
    """A DCMD value the datatype of the metric cannot hold is refused."""
    host = _host_scene().host
    for name, value in (("read_rate", "high"), ("unique_epcs", 2**32), ("unique_epcs", 0.5)):
        _require(_refuses_device_write(host, name, value), f"a DCMD wrote {value!r} to {name}")
    host.device_command(_GROUP_ID, _EDGE_NODE_ID, _PORTAL, {"read_rate": 0.25})
    return "a DCMD writing a string to a Float or an overflow to a UInt32 metric is refused"


def _host_command_metrics_are_dated() -> str:
    """The session takes the permission: each command metric carries the instant it was sent."""
    commands = _host_commands()
    for message in (commands.rebirth, commands.ncmd, commands.dcmd):
        stamps = [metric.timestamp for metric in message.payload.metrics]
        _require(
            bool(stamps) and stamps == [commands.sent_at] * len(stamps),
            f"the metrics of the {message.message_type} are stamped {stamps}",
        )
    return f"every metric of an NCMD and a DCMD carries {commands.sent_at}"


_NCMD_TOPIC = f"{_NODE_TOPIC}/NCMD/{_EDGE_NODE_ID}"
_DCMD_TOPIC = f"{_NODE_TOPIC}/DCMD/{_EDGE_NODE_ID}/{_PORTAL}"

_HOST_CHECKS: Mapping[str, HostCheck] = {
    # ------------------------------------------------- STATE as a whole
    "tck-id-intro-sparkplug-host-state": _host_state_follows_the_session,
    "tck-id-components-ph-state": _host_state_follows_the_session,
    "tck-id-conformance-primary-host": _host_state_follows_the_session,
    # ----------------------------------------------------------- the will
    "tck-id-host-topic-phid-death-required": _host_will_registered,
    "tck-id-operational-behavior-host-application-connect-will": _host_will_registered,
    "tck-id-payloads-state-will-message": _host_will_registered,
    "tck-id-host-topic-phid-death-topic": _state_topic(_will_of, "will"),
    "tck-id-operational-behavior-host-application-connect-will-topic": _state_topic(
        _will_of, "will"
    ),
    "tck-id-host-topic-phid-death-payload": _state_payload(_will_of, "will", False),
    "tck-id-operational-behavior-host-application-connect-will-payload": _state_payload(
        _will_of, "will", False
    ),
    "tck-id-payloads-state-will-message-payload": _state_payload(_will_of, "will", False),
    "tck-id-host-topic-phid-death-qos": _state_delivery(_will_of, "will", 1, None),
    "tck-id-operational-behavior-host-application-connect-will-qos": _state_delivery(
        _will_of, "will", 1, None
    ),
    "tck-id-payloads-state-will-message-qos": _state_delivery(_will_of, "will", 1, None),
    "tck-id-host-topic-phid-death-retain": _state_delivery(_will_of, "will", None, True),
    "tck-id-operational-behavior-host-application-connect-will-retained": _state_delivery(
        _will_of, "will", None, True
    ),
    "tck-id-payloads-state-will-message-retain": _state_delivery(_will_of, "will", None, True),
    "tck-id-host-topic-phid-death-payload-timestamp-connect": _host_will_stamped_at_connect,
    # ---------------------------------------------------- the subscriptions
    "tck-id-host-topic-phid-birth-sub-required": _host_subscribes_to_state_and_namespace,
    "tck-id-payloads-state-subscribe": _host_subscribes_to_own_state,
    "tck-id-message-flow-phid-sparkplug-subscription": _host_subscribes_before_birth,
    # ---------------------------------------------------------- the birth
    "tck-id-host-topic-phid-birth-message": _host_birth_is_first_publish,
    "tck-id-operational-behavior-host-application-connect-birth": _host_birth_is_first_publish,
    "tck-id-host-topic-phid-birth-required": _host_birth_follows_subscriptions,
    "tck-id-message-flow-phid-sparkplug-state-publish": _host_birth_follows_subscriptions,
    "tck-id-payloads-state-birth": _host_birth_follows_subscriptions,
    "tck-id-host-topic-phid-birth-topic": _state_topic(_birth_of, "birth"),
    "tck-id-operational-behavior-host-application-connect-birth-topic": _state_topic(
        _birth_of, "birth"
    ),
    "tck-id-host-topic-phid-birth-payload": _state_payload(_birth_of, "birth", True),
    "tck-id-message-flow-phid-sparkplug-state-publish-payload": _state_payload(
        _birth_of, "birth", True
    ),
    "tck-id-operational-behavior-host-application-connect-birth-payload": _state_payload(
        _birth_of, "birth", True
    ),
    "tck-id-payloads-state-birth-payload": _state_payload(_birth_of, "birth", True),
    "tck-id-host-topic-phid-birth-payload-timestamp": _host_birth_repeats_will_timestamp,
    "tck-id-message-flow-phid-sparkplug-state-publish-payload-timestamp": (
        _host_birth_repeats_will_timestamp
    ),
    "tck-id-host-topic-phid-birth-qos": _state_delivery(_birth_of, "birth", 1, None),
    "tck-id-operational-behavior-host-application-connect-birth-qos": _state_delivery(
        _birth_of, "birth", 1, None
    ),
    "tck-id-host-topic-phid-birth-retain": _state_delivery(_birth_of, "birth", None, True),
    "tck-id-operational-behavior-host-application-connect-birth-retained": _state_delivery(
        _birth_of, "birth", None, True
    ),
    "tck-id-message-flow-hid-sparkplug-state-message-delivered": (
        _host_answers_its_own_offline_state
    ),
    # ---------------------------------------------------------- the death
    "tck-id-operational-behavior-host-application-termination": _host_death_precedes_the_close,
    "tck-id-host-topic-phid-death-payload-timestamp-disconnect-clean": (
        _host_death_precedes_the_close
    ),
    "tck-id-host-topic-phid-death-payload-timestamp-disconnect-with-no-disconnect-packet": (
        _host_death_precedes_the_close
    ),
    "tck-id-operational-behavior-host-application-death-topic": _state_topic(_death_of, "death"),
    "tck-id-operational-behavior-host-application-death-payload": _state_payload(
        _death_of, "death", False
    ),
    "tck-id-operational-behavior-host-application-death-qos": _state_delivery(
        _death_of, "death", 1, None
    ),
    "tck-id-operational-behavior-host-application-death-retained": _state_delivery(
        _death_of, "death", None, True
    ),
    # ------------------------------------------- the deaths of edge nodes
    "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-node-offline": (
        _host_ndeath_node_offline
    ),
    "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-node-tags-stale": (
        _host_ndeath_node_metrics_stale
    ),
    "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-devices-offline": (
        _host_ndeath_devices_offline
    ),
    "tck-id-operational-behavior-edge-node-termination-host-action-ndeath-devices-tags-stale": (
        _host_ndeath_device_metrics_stale
    ),
    "tck-id-operational-behavior-edge-node-termination-host-action-ddeath-devices-offline": (
        _host_ddeath_device_offline
    ),
    "tck-id-operational-behavior-edge-node-termination-host-action-ddeath-devices-tags-stale": (
        _host_ddeath_device_metrics_stale
    ),
    # ------------------------------------------------ the order of messages
    "tck-id-operational-behavior-host-reordering-param": _host_reorder_timeout_is_configurable,
    "tck-id-operational-behavior-host-reordering-start": _host_reorder_timer_starts,
    "tck-id-operational-behavior-host-reordering-rebirth": _host_reorder_timeout_requests_rebirth,
    "tck-id-operational-behavior-host-reordering-success": _host_reorder_gap_filled_cancels,
    # -------------------------------------------------------- the commands
    "tck-id-topics-ncmd-mqtt": _command_delivery(_ncmd, 0, False),
    "tck-id-payloads-ncmd-qos": _command_delivery(_ncmd, 0, None),
    "tck-id-payloads-ncmd-retain": _command_delivery(_ncmd, None, False),
    "tck-id-topics-dcmd-mqtt": _command_delivery(_dcmd, 0, False),
    "tck-id-payloads-dcmd-qos": _command_delivery(_dcmd, 0, None),
    "tck-id-payloads-dcmd-retain": _command_delivery(_dcmd, None, False),
    "tck-id-topics-ncmd-timestamp": _command_timestamp(_ncmd),
    "tck-id-payloads-ncmd-timestamp": _command_timestamp(_ncmd),
    "tck-id-topics-dcmd-timestamp": _command_timestamp(_dcmd),
    "tck-id-payloads-dcmd-timestamp": _command_timestamp(_dcmd),
    "tck-id-topics-ncmd-payload": _command_payload(_ncmd, {"sf_dropped_records": 0}),
    "tck-id-topics-dcmd-payload": _command_payload(_dcmd, {"read_rate": 0.5}),
    "tck-id-payloads-ncmd-seq": _command_seq_absent(_ncmd),
    "tck-id-payloads-dcmd-seq": _command_seq_absent(_dcmd),
    "tck-id-payloads-name-cmd-requirement": _host_command_metrics_are_dated,
    "tck-id-operational-behavior-data-commands-ncmd-rebirth-verb": _command_verb(
        _rebirth_request, MessageType.NCMD, _NCMD_TOPIC
    ),
    "tck-id-operational-behavior-data-commands-ncmd-rebirth-name": _host_rebirth_request_name,
    "tck-id-operational-behavior-data-commands-ncmd-rebirth-value": _host_rebirth_request_value,
    "tck-id-operational-behavior-data-commands-ncmd-verb": _command_verb(
        _ncmd, MessageType.NCMD, _NCMD_TOPIC
    ),
    "tck-id-operational-behavior-data-commands-ncmd-metric-name": (
        _host_ncmd_names_a_declared_metric
    ),
    "tck-id-operational-behavior-data-commands-ncmd-metric-value": (
        _host_ncmd_value_fits_the_datatype
    ),
    "tck-id-operational-behavior-data-commands-dcmd-verb": _command_verb(
        _dcmd, MessageType.DCMD, _DCMD_TOPIC
    ),
    "tck-id-operational-behavior-data-commands-dcmd-metric-name": (
        _host_dcmd_names_a_declared_metric
    ),
    "tck-id-operational-behavior-data-commands-dcmd-metric-value": (
        _host_dcmd_value_fits_the_datatype
    ),
}

# ------------------------------------------------------------------ the report


@dataclass(frozen=True, slots=True)
class AssertionResult:
    """What the runner observed for one assertion."""

    assertion_id: str
    passed: bool
    observation: str


@dataclass(frozen=True, slots=True)
class Coverage:
    """The honest denominator, and what sits under it.

    `edge_node_total` and `host_total` are every assertion of each profile,
    whether or not this repository can answer it. `passed` and `failed` count
    the results of one run, which rules on one profile, and are never reported
    without the totals.
    """

    spec_version: str
    spec_total: int
    edge_node_total: int
    edge_node_in_scope: int
    #: Every in-scope assertion, of both profiles.
    in_scope_total: int
    passed: int
    failed: int
    out_of_scope: Mapping[Exclusion, int]
    host_total: int
    host_in_scope: int

    @property
    def edge_node_out_of_scope(self) -> int:
        """Edge-node assertions this repository cannot answer."""
        return self.edge_node_total - self.edge_node_in_scope

    @property
    def host_out_of_scope(self) -> int:
        """Host application assertions this repository cannot answer."""
        return self.host_total - self.host_in_scope


@dataclass(frozen=True, slots=True)
class ConformanceReport:
    """The result of every in-scope assertion of one profile, and the coverage around them."""

    results: tuple[AssertionResult, ...]
    coverage: Coverage
    #: The profile the run ruled on.
    profile: Profile

    @property
    def failures(self) -> tuple[AssertionResult, ...]:
        """The assertions the session did not satisfy."""
        return tuple(result for result in self.results if not result.passed)

    @property
    def conformant(self) -> bool:
        """Whether every in-scope assertion of the profile held.

        True here is not a conformance claim. It says the in-scope subset held,
        and the subset is smaller than the profile by exactly
        `coverage.edge_node_out_of_scope` or `coverage.host_out_of_scope`
        assertions.
        """
        return not self.failures


def _rule(checks: Mapping[str, Callable[[], str]]) -> tuple[AssertionResult, ...]:
    """Run every check of one table and keep what each observed."""
    results = []
    for assertion_id in sorted(checks):
        try:
            observation = checks[assertion_id]()
        except _CheckFailed as failure:
            results.append(AssertionResult(assertion_id, False, str(failure)))
        except Exception as error:  # noqa: BLE001
            # A session that raises where the assertion expects a message has
            # not satisfied the assertion, so the error is the observation
            # and not a crash that hides every other result.
            results.append(AssertionResult(assertion_id, False, f"{type(error).__name__}: {error}"))
        else:
            results.append(AssertionResult(assertion_id, True, observation))
    return tuple(results)


def run_edge_node_conformance(clock: Clock | None = None) -> ConformanceReport:
    """Play one edge-node session and rule on every in-scope edge-node assertion.

    The clock is injected so a caller can decide what the payload timestamps
    are read from. The default is the simulation clock this package's devices
    run on, which is what makes the two UTC assertions come out the way they
    do rather than being excluded quietly.
    """
    trace = _play(clock if clock is not None else SimClock())
    results = _rule({key: lambda check=check: check(trace) for key, check in _CHECKS.items()})
    return ConformanceReport(
        results=results, coverage=edge_node_coverage(results), profile=Profile.EDGE_NODE
    )


def run_host_application_conformance() -> ConformanceReport:
    """Play host sessions against an edge node and rule on every in-scope host assertion.

    It takes no clock. Most host assertions set one instant against another:
    the will against the birth, the death of a node against the payload that
    announced it, a held message against the reorder timeout. Each check moves
    a simulation clock of its own to make the two instants differ.
    """
    results = _rule(_HOST_CHECKS)
    return ConformanceReport(
        results=results,
        coverage=host_application_coverage(results),
        profile=Profile.HOST_APPLICATION,
    )


def _coverage(results: tuple[AssertionResult, ...]) -> Coverage:
    edge = assertions_for(Profile.EDGE_NODE)
    host = assertions_for(Profile.HOST_APPLICATION)
    by_reason: dict[Exclusion, int] = {}
    for assertion in ASSERTIONS.values():
        if assertion.exclusion is not None:
            by_reason[assertion.exclusion] = by_reason.get(assertion.exclusion, 0) + 1
    return Coverage(
        spec_version=SPEC_VERSION,
        spec_total=SPEC_ASSERTION_COUNT,
        edge_node_total=len(edge),
        edge_node_in_scope=sum(1 for a in edge if a.in_scope),
        in_scope_total=len(in_scope_assertions()),
        passed=sum(1 for r in results if r.passed),
        failed=sum(1 for r in results if not r.passed),
        out_of_scope=by_reason,
        host_total=len(host),
        host_in_scope=sum(1 for a in host if a.in_scope),
    )


def edge_node_coverage(results: tuple[AssertionResult, ...] = ()) -> Coverage:
    """The coverage statement of an edge-node run, with or without a run behind it."""
    return _coverage(results)


def host_application_coverage(results: tuple[AssertionResult, ...] = ()) -> Coverage:
    """The coverage statement of a host application run, with or without a run behind it."""
    return _coverage(results)


def format_report(report: ConformanceReport) -> str:
    """The report as lines, failures first, with the coverage beneath them."""
    cover = report.coverage
    lines = [
        f"Sparkplug B v{cover.spec_version} {report.profile.value} conformance",
        f"  specification assertions            {cover.spec_total}",
        f"  edge-node profile                   {cover.edge_node_total}",
        f"  edge-node in scope here             {cover.edge_node_in_scope}",
        f"  edge-node out of scope here         {cover.edge_node_out_of_scope}",
        f"  host-application profile            {cover.host_total}",
        f"  host-application in scope here      {cover.host_in_scope}",
        f"  host-application out of scope here  {cover.host_out_of_scope}",
        f"  checks run ({report.profile.value})".ljust(38) + f"{len(report.results)}",
        f"  passed                              {cover.passed}",
        f"  failed                              {cover.failed}",
        "",
    ]
    for result in report.failures:
        lines.append(f"FAIL {result.assertion_id}")
        lines.append(f"     {result.observation}")
    lines.append("")
    lines.append("out of scope, by reason:")
    for reason, count in sorted(cover.out_of_scope.items(), key=lambda item: -item[1]):
        lines.append(f"  {count:3d}  {reason.value}")
    return "\n".join(lines)


def _main() -> int:
    """Print both reports and exit non-zero when an in-scope assertion fails.

    The entry point a gate command calls, so the wiring is one line and the
    exit code is the gate's verdict rather than something a reader of the
    output has to decide.
    """
    reports = (run_edge_node_conformance(), run_host_application_conformance())
    print("\n\n".join(format_report(report) for report in reports))
    return 0 if all(report.conformant for report in reports) else 1


if __name__ == "__main__":
    raise SystemExit(_main())
