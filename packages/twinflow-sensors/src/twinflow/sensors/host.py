"""A Sparkplug B v3.0.0 Host Application: its own STATE, and the edge nodes it hears.

WP-P3-04. `twinflow.sensors.sparkplug` is the edge node. This module is the
other end: the application that subscribes to the namespace, says whether it
is online, and keeps the state of every edge node and device from the
messages they publish. Like the edge node it is the session model the
specification fixes. It holds no MQTT client: each method returns what a
client would send, and `receive` takes what a client was delivered.

A session runs in the order chapter 5 of the specification lays down, and a
step out of order is refused:

    connect      the CONNECT packet, as a `HostConnect`. Its will is the
                 death certificate: STATE with `online` false and the UTC
                 instant of the CONNECT, at QoS 1 with the retain flag set.
    subscribe    the topic filters: the host's own STATE topic first, then
                 the namespace.
    birth        the birth certificate, the first message the host publishes:
                 STATE with `online` true and the timestamp of the will.
    disconnect   the death certificate to publish before the connection
                 closes, with the instant of the disconnect.

A STATE payload is JSON with the two keys `online` and `timestamp`, and is
not a Sparkplug payload. When the host is delivered a STATE on its own topic
that says it is offline, `receive_state` returns the birth to publish again:
a will from an earlier connection can arrive after the new one is up.

`receive` takes each NBIRTH, DBIRTH, NDATA, DDATA, DDEATH, and NDEATH and
returns the commands the host answers with. What it keeps for an edge node:

- An NBIRTH puts the node online, with the metrics, the aliases, and the
  `bdSeq` it carries. The devices of an earlier birth are forgotten: a node
  that is born again births its devices again.
- An NDEATH whose `bdSeq` is the one of that NBIRTH puts the node and its
  devices offline and marks their metrics stale, at the host's own clock,
  since a broker may have published the death on the node's behalf. An
  NDEATH with another `bdSeq`, or a second one with the same, is ignored.
- A DDEATH puts one device offline and marks its metrics stale, at the
  timestamp of the payload, which the edge node wrote.
- A data message updates the metrics it names, by alias or by name.

The host checks the order of what it hears by `seq`. A message that is not
the next one is held and starts the reorder timer. When the missing ones
arrive inside `reorder_timeout_ms` the held messages are taken in order and
the timer stops. When the timer runs out, `receive` or `poll` returns a
rebirth request, an NCMD writing true to `Node Control/Rebirth`, and the held
messages are dropped. The specification leaves to the application whether a
message is processed out of order. This one never does.

The host also asks for a rebirth when a message arrives for a node it holds
no NBIRTH for in this session, for a device it holds no DBIRTH for, or naming
a metric or an alias no birth declared. One request is outstanding for a
node at a time, and what the node sends before its next NBIRTH is dropped.

`node_command` and `device_command` write metrics through NCMD and DCMD. The
payload carries the instant it was sent and no sequence number, and goes out
at QoS 0 with the retain flag clear. A name the birth did not declare is
refused, which is stricter than the specification, where it is a SHOULD. A
value the datatype of the metric cannot hold is refused.

Three choices are this module's and not the specification's: the default
reorder timeout of two seconds, where the specification asks for a timeout
that can be configured and fixes no value; one outstanding rebirth request
for a node; and the refusal of a command on an undeclared metric.

A metric that carries a `Quality` property is held with that quality. One
that carries none is held as good until a death or a disconnect makes it
stale.

`on_update` is called with a `HostUpdate` for each message the host applies,
in the order it applies them, with every metric under the name its birth
gave it. A message that is held is told when it is taken, and one that is
dropped or ignored is not told at all. An NDEATH takes the devices of the
node down with it, so it is told once for the node and once for each device
that was online.

Not here: a live MQTT client, the Primary Host rules for several MQTT
servers, and the uniqueness of a host id across an infrastructure, which one
session cannot observe. Gate VAL-GATE-SPARK-002 names the Eclipse
compatibility kit as its arbiter, and that kit has not been run against this
module.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.kernel import Clock
from twinflow.sensors.sparkplug import (
    BDSEQ_METRIC,
    DEVICE_MESSAGE_TYPES,
    NAMESPACE,
    QOS_BY_TOPIC_CLASS,
    REBIRTH_METRIC,
    RESERVED_IN_TOPIC,
    SEQUENCE_MODULUS,
    DataType,
    Message,
    MessageType,
    Metric,
    Payload,
    Quality,
    state_topic_for,
)

__all__ = [
    "DEFAULT_REORDER_TIMEOUT_MS",
    "HostAppSession",
    "HostConnect",
    "HostDeviceState",
    "HostMetricState",
    "HostNodeState",
    "HostUpdate",
    "StateMessage",
]

#: The reorder timeout a session has unless it is given another, in
#: milliseconds. A choice of this module: the specification asks for a timeout
#: that can be configured and fixes no value.
DEFAULT_REORDER_TIMEOUT_MS = 2000


_SIGNED_BITS = {DataType.Int8: 8, DataType.Int16: 16, DataType.Int32: 32, DataType.Int64: 64}
_UNSIGNED_BITS = {
    DataType.UInt8: 8,
    DataType.UInt16: 16,
    DataType.UInt32: 32,
    DataType.UInt64: 64,
    DataType.DateTime: 64,
}


@dataclass(frozen=True, slots=True)
class StateMessage:
    """One STATE message of a Host Application: its birth or its death certificate."""

    topic: str
    online: bool
    #: UTC, milliseconds since the epoch.
    timestamp: int
    qos: int
    retain: bool

    @property
    def payload(self) -> bytes:
        """The payload on the wire: JSON in UTF-8 with the keys `online` and `timestamp`."""
        document = {"online": self.online, "timestamp": self.timestamp}
        return json.dumps(document, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class HostConnect:
    """What the CONNECT packet of a Host Application carries."""

    #: The death certificate, registered as the will.
    will: StateMessage
    #: The clean-session flag of MQTT 3.1.1.
    clean_session: bool = True
    #: The clean-start flag of MQTT 5.0.
    clean_start: bool = True
    #: The session expiry interval of MQTT 5.0, seconds.
    session_expiry_s: int = 0


@dataclass(frozen=True, slots=True)
class HostMetricState:
    """What the host holds for one metric of a node or a device."""

    name: str
    datatype: DataType | None
    alias: int | None
    value: Any
    #: The timestamp of the last message that carried the metric, UTC milliseconds.
    timestamp: int
    quality: Quality
    #: When the metric was marked stale, UTC milliseconds. None while it is not.
    stale_at: int | None = None
    #: The `engUnit` property the birth gave the metric. None when it gave none.
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class HostDeviceState:
    """What the host holds for one device below an edge node."""

    device_id: str
    online: bool
    #: When the device went offline, UTC milliseconds. None while it is online.
    offline_at: int | None
    #: Sorted by name.
    metrics: tuple[HostMetricState, ...]


@dataclass(frozen=True, slots=True)
class HostNodeState:
    """What the host holds for one edge node."""

    group_id: str
    edge_node_id: str
    online: bool
    #: The `bdSeq` of the NBIRTH the host holds. None before the first.
    bd_seq: int | None
    #: When the node went offline, UTC milliseconds. None while it is online.
    offline_at: int | None
    #: Sorted by name.
    metrics: tuple[HostMetricState, ...]
    #: Sorted by device id.
    devices: tuple[HostDeviceState, ...]
    #: When the reorder timer runs out, UTC milliseconds. None while none runs.
    reorder_deadline: int | None
    #: How many messages are held for a missing one to arrive.
    held: int
    #: Whether a rebirth request is outstanding.
    rebirth_requested: bool


@dataclass(frozen=True, slots=True)
class HostUpdate:
    """One message the host applied, with its metrics under their names."""

    #: NBIRTH, DBIRTH, NDATA, DDATA, DDEATH, or NDEATH.
    message_type: MessageType
    group_id: str
    edge_node_id: str
    #: The device the update is of. None for the edge node itself.
    device_id: str | None
    #: The instant of the update, UTC milliseconds: the timestamp of the
    #: payload, and for an NDEATH the host's own clock.
    at: int
    #: The `seq` of the message. None for an NDEATH, which carries none.
    seq: int | None
    #: The metrics the message carried, as the host holds them after it, in
    #: the order of the payload. For a death, every metric of the owner,
    #: sorted by name.
    metrics: tuple[HostMetricState, ...]


class _Metric:
    __slots__ = ("alias", "datatype", "name", "quality", "stale_at", "timestamp", "unit", "value")

    def __init__(self, metric: Metric, name: str, payload: Payload) -> None:
        self.name = name
        self.datatype = metric.datatype
        self.alias = metric.alias
        unit = metric.properties.get("engUnit")
        self.unit = unit if isinstance(unit, str) else None
        self.value = metric.value
        self.timestamp = payload.timestamp
        self.quality = Quality.GOOD
        self.stale_at: int | None = None
        self.take(metric, payload)

    def take(self, metric: Metric, payload: Payload) -> None:
        """Hold the value, the instant, and the quality one message gave the metric."""
        self.value = metric.value
        self.timestamp = payload.timestamp if metric.timestamp is None else metric.timestamp
        self.quality = _quality(metric)
        self.stale_at = self.timestamp if self.quality is Quality.STALE else None

    def stale(self, at: int) -> None:
        if self.quality is not Quality.STALE:
            self.quality = Quality.STALE
            self.stale_at = at

    def snapshot(self) -> HostMetricState:
        return HostMetricState(
            self.name,
            self.datatype,
            self.alias,
            self.value,
            self.timestamp,
            self.quality,
            self.stale_at,
            self.unit,
        )


class _Device:
    __slots__ = ("metrics", "offline_at", "online")

    def __init__(self) -> None:
        self.online = True
        self.offline_at: int | None = None
        self.metrics: dict[str, _Metric] = {}

    def offline(self, at: int) -> None:
        if self.online:
            self.online = False
            self.offline_at = at
        for metric in self.metrics.values():
            metric.stale(at)


class _Node:
    __slots__ = (
        "aliases",
        "bd_seq",
        "born",
        "deadline",
        "devices",
        "expected",
        "held",
        "metrics",
        "offline_at",
        "online",
        "requested",
    )

    def __init__(self) -> None:
        self.online = False
        #: Whether an NBIRTH was heard in this session of the host.
        self.born = False
        self.bd_seq: int | None = None
        self.offline_at: int | None = None
        self.metrics: dict[str, _Metric] = {}
        self.devices: dict[str, _Device] = {}
        #: Alias to `(device_id, name)`, with None for the node itself.
        self.aliases: dict[int, tuple[str | None, str]] = {}
        self.expected: int | None = None
        self.held: dict[int, Message] = {}
        self.deadline: int | None = None
        self.requested = False

    def stale(self, at: int) -> None:
        for metric in self.metrics.values():
            metric.stale(at)
        for device in self.devices.values():
            for metric in device.metrics.values():
                metric.stale(at)


class HostAppSession:
    """One MQTT client session of one Sparkplug Host Application.

    The clock is injected, as it is for an edge node, and `epoch_ms` is the
    UTC instant sim time is counted from. `subscriptions` are the namespace
    filters the host subscribes to beside its own STATE topic.
    `reorder_timeout_ms` is the reorder timeout, and 0 asks for a rebirth as
    soon as a message arrives out of order. `on_update` is called with each
    message the host applies, as a `HostUpdate`.
    """

    def __init__(
        self,
        *,
        host_id: str,
        clock: Clock,
        epoch_ms: int = 0,
        subscriptions: Sequence[str] = (f"{NAMESPACE}/#",),
        reorder_timeout_ms: int = DEFAULT_REORDER_TIMEOUT_MS,
        on_update: Callable[[HostUpdate], None] | None = None,
    ) -> None:
        self._topic = state_topic_for(host_id)
        self._host_id = host_id
        self._clock = clock
        self._epoch_ms = epoch_ms
        if not subscriptions:
            raise ValueError("a host application subscribes to at least one namespace filter")
        for topic_filter in subscriptions:
            if topic_filter.split("/")[0] != NAMESPACE:
                raise ValueError(
                    f"{topic_filter!r} is not a filter on the {NAMESPACE} namespace, which is "
                    "the one a host application subscribes to"
                )
        self._subscriptions = tuple(subscriptions)
        if isinstance(reorder_timeout_ms, bool) or reorder_timeout_ms < 0:
            raise ValueError(f"a reorder timeout is zero or more, and got {reorder_timeout_ms!r}")
        self._reorder_timeout_ms = int(reorder_timeout_ms)
        self._on_update = on_update
        self._phase = "closed"
        self._connected_at = 0
        self._nodes: dict[tuple[str, str], _Node] = {}
        #: How many rebirth requests this host has made.
        self.rebirth_requests = 0
        #: How many NDEATH messages matched no live NBIRTH and were ignored.
        self.ignored_deaths = 0

    # ------------------------------------------------------------- its own state

    @property
    def host_id(self) -> str:
        return self._host_id

    @property
    def state_topic(self) -> str:
        """`spBv1.0/STATE/<host_id>`, the topic of the birth, the death, and the will."""
        return self._topic

    @property
    def is_online(self) -> bool:
        """Whether the host has published its birth and not its death."""
        return self._phase == "online"

    @property
    def reorder_timeout_ms(self) -> int:
        return self._reorder_timeout_ms

    def connect(self) -> HostConnect:
        """Open a session and return the CONNECT, whose will is the death certificate."""
        if self._phase != "closed":
            raise RuntimeError(f"host {self._host_id!r} is already connected")
        self._phase = "connected"
        self._connected_at = self._now()
        # A new connection hears nothing of the old one, so every node is
        # held to a new NBIRTH before its data is taken.
        for node in self._nodes.values():
            node.born = False
            node.expected = None
            node.held = {}
            node.deadline = None
            node.requested = False
        return HostConnect(will=self._state(False, self._connected_at))

    def subscribe(self) -> tuple[str, ...]:
        """The topic filters to subscribe to, the host's own STATE topic first."""
        if self._phase != "connected":
            raise RuntimeError(
                f"host {self._host_id!r} subscribes once, straight after it connects"
            )
        self._phase = "subscribed"
        return (self._topic, *self._subscriptions)

    def birth(self) -> StateMessage:
        """The birth certificate, which carries the timestamp of the will."""
        if self._phase != "subscribed":
            raise RuntimeError(
                f"host {self._host_id!r} publishes its birth after it has subscribed, and "
                "before anything else"
            )
        self._phase = "online"
        return self._state(True, self._connected_at)

    def disconnect(self) -> StateMessage:
        """Close the session, handing back the death certificate to publish first.

        The timestamp is the instant of the disconnect. Every metric the host
        holds is marked stale: with no connection it cannot know one is
        current.
        """
        self._require_online("disconnects")
        now = self._now()
        for node in self._nodes.values():
            node.stale(now)
        self._phase = "closed"
        return self._state(False, now)

    def receive_state(self, topic: str, payload: bytes) -> StateMessage | None:
        """Take a STATE message, and return the birth to publish again when it is owed.

        It is owed when the message is on this host's own topic and says the
        host is offline while it is online. Any other STATE message, and one
        that is not the JSON the specification gives, returns None.
        """
        if topic != self._topic or self._phase != "online":
            return None
        try:
            document = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if isinstance(document, dict) and document.get("online") is False:
            return self._state(True, self._connected_at)
        return None

    # --------------------------------------------------------- what it hears

    def receive(self, message: Message) -> tuple[Message, ...]:
        """Take one message of an edge node, and return the commands to publish.

        A command returned is a rebirth request. The reorder timers of every
        node are checked first, so a timer that ran out is answered here as
        well as in `poll`.
        """
        self._require_online("receives")
        if message.message_type is MessageType.STATE:
            raise ValueError(
                "a STATE message carries JSON and not a Sparkplug payload; hand its topic "
                "and its bytes to receive_state"
            )
        commands = list(self.poll())
        if message.message_type in (MessageType.NCMD, MessageType.DCMD):
            # A subscription to the whole namespace delivers the commands of
            # every host application, this one included. They change nothing
            # the host holds: the edge node answers with data.
            return tuple(commands)
        key, device_id = self._address(message)
        node = self._nodes.setdefault(key, _Node())

        if message.message_type is MessageType.NDEATH:
            self._node_death(node, message)
            return tuple(commands)
        if message.message_type is MessageType.NBIRTH and message.payload.seq is not None:
            self._node_birth(node, message)
            return tuple(commands)
        if message.message_type is MessageType.NBIRTH:
            # A birth with no sequence number gives the host nothing to count
            # the next message from, so it is not taken as a birth.
            node.born = False
            commands.extend(self._request(key, node))
            return tuple(commands)
        if not node.born:
            commands.extend(self._request(key, node))
            return tuple(commands)
        if node.requested:
            # The node was asked to be born again. What it sent before its
            # NBIRTH belongs to the state being replaced.
            return tuple(commands)

        seq = message.payload.seq
        if seq is None:
            commands.extend(self._request(key, node))
            return tuple(commands)
        if seq != node.expected:
            node.held[seq] = message
            if self._reorder_timeout_ms == 0:
                commands.extend(self._request(key, node))
            elif node.deadline is None:
                node.deadline = self._now() + self._reorder_timeout_ms
            return tuple(commands)

        commands.extend(self._take(key, node, message, device_id, seq))
        while not node.requested and node.expected in node.held:
            held = node.held.pop(node.expected)
            _, held_device = self._address(held)
            commands.extend(self._take(key, node, held, held_device, node.expected))
        if not node.held:
            node.deadline = None
        return tuple(commands)

    def poll(self) -> tuple[Message, ...]:
        """The rebirth requests owed for the reorder timers that have run out."""
        now = self._now()
        commands: list[Message] = []
        for key in sorted(self._nodes):
            node = self._nodes[key]
            if node.deadline is not None and now >= node.deadline:
                commands.extend(self._request(key, node))
        return tuple(commands)

    def nodes(self) -> tuple[HostNodeState, ...]:
        """Every edge node the host has heard from, by group id and then node id."""
        return tuple(
            self.node(group_id, edge_node_id) for group_id, edge_node_id in sorted(self._nodes)
        )

    def datatypes(self, group_id: str, edge_node_id: str) -> dict[int, DataType]:
        """The datatype each alias of one edge node was born with.

        A data message leaves the datatype off its metrics, so the wire codec
        is given this table to read one: `decode_payload(wire,
        datatypes=host.datatypes(group_id, edge_node_id))`. The table is the
        one the births the host holds gave, and it is empty for a node whose
        NBIRTH the host has not heard.
        """
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            raise KeyError(f"the host has heard nothing from {group_id}/{edge_node_id}")
        table: dict[int, DataType] = {}
        for alias, (device_id, name) in node.aliases.items():
            if device_id is None:
                held = node.metrics.get(name)
            else:
                device = node.devices.get(device_id)
                held = None if device is None else device.metrics.get(name)
            if held is not None and held.datatype is not None:
                table[alias] = held.datatype
        return table

    def node(self, group_id: str, edge_node_id: str) -> HostNodeState:
        """What the host holds for one edge node."""
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            raise KeyError(f"the host has heard nothing from {group_id}/{edge_node_id}")
        return HostNodeState(
            group_id=group_id,
            edge_node_id=edge_node_id,
            online=node.online,
            bd_seq=node.bd_seq,
            offline_at=node.offline_at,
            metrics=tuple(node.metrics[name].snapshot() for name in sorted(node.metrics)),
            devices=tuple(
                HostDeviceState(
                    device_id=device_id,
                    online=device.online,
                    offline_at=device.offline_at,
                    metrics=tuple(
                        device.metrics[name].snapshot() for name in sorted(device.metrics)
                    ),
                )
                for device_id, device in sorted(node.devices.items())
            ),
            reorder_deadline=node.deadline,
            held=len(node.held),
            rebirth_requested=node.requested,
        )

    # ------------------------------------------------------------- what it sends

    def rebirth_request(self, group_id: str, edge_node_id: str) -> Message:
        """An NCMD writing true to `Node Control/Rebirth`.

        The metric goes by name and never by alias, so the host can ask a
        node it holds no birth certificate for.
        """
        self._require_online("sends a command")
        return self._command(
            group_id,
            edge_node_id,
            None,
            (Metric(name=REBIRTH_METRIC, datatype=DataType.Boolean, value=True),),
        )

    def node_command(self, group_id: str, edge_node_id: str, writes: Mapping[str, Any]) -> Message:
        """An NCMD writing node metrics the NBIRTH declared."""
        self._require_online("sends a command")
        node = self._born_node(group_id, edge_node_id)
        owner = f"edge node {group_id}/{edge_node_id}"
        return self._command(
            group_id, edge_node_id, None, self._writes(node.metrics, writes, owner)
        )

    def device_command(
        self, group_id: str, edge_node_id: str, device_id: str, writes: Mapping[str, Any]
    ) -> Message:
        """A DCMD writing device metrics the DBIRTH declared."""
        self._require_online("sends a command")
        node = self._born_node(group_id, edge_node_id)
        device = node.devices.get(device_id)
        if device is None or not device.online:
            raise KeyError(
                f"the host holds no DBIRTH for {device_id!r} of {group_id}/{edge_node_id}, "
                "so it has no metric to write"
            )
        owner = f"device {device_id} of {group_id}/{edge_node_id}"
        return self._command(
            group_id, edge_node_id, device_id, self._writes(device.metrics, writes, owner)
        )

    # ------------------------------------------------------------------ inside

    def _now(self) -> int:
        """The current instant as UTC epoch milliseconds, as an edge node reads it."""
        elapsed_ms = int(self._clock.now()) * 1000 // self._clock.tick_hz
        return self._epoch_ms + elapsed_ms

    def _state(self, online: bool, timestamp: int) -> StateMessage:
        row = QOS_BY_TOPIC_CLASS[MessageType.STATE]
        return StateMessage(self._topic, online, timestamp, row.qos, row.retain)

    def _require_online(self, verb: str) -> None:
        if self._phase != "online":
            raise RuntimeError(
                f"host {self._host_id!r} {verb} only once its birth is published; the birth "
                "is the first message it publishes"
            )

    def _address(self, message: Message) -> tuple[tuple[str, str], str | None]:
        kind = message.message_type
        parts = message.topic.split("/")
        of_device = kind in DEVICE_MESSAGE_TYPES
        if (
            len(parts) != (5 if of_device else 4)
            or parts[0] != NAMESPACE
            or parts[2] != kind
            or not all(parts)
        ):
            shape = f"{NAMESPACE}/group_id/{kind}/edge_node_id" + (
                "/device_id" if of_device else ""
            )
            raise ValueError(f"{message.topic!r} is not the topic of a {kind}, which is {shape}")
        return ((parts[1], parts[3]), parts[4] if of_device else None)

    def _born_node(self, group_id: str, edge_node_id: str) -> _Node:
        node = self._nodes.get((group_id, edge_node_id))
        if node is None or not node.born:
            raise KeyError(
                f"the host holds no NBIRTH for {group_id}/{edge_node_id}, so it has no "
                "metric to write"
            )
        return node

    def _request(self, key: tuple[str, str], node: _Node) -> tuple[Message, ...]:
        """One rebirth request for a node, unless one is outstanding."""
        node.held = {}
        node.deadline = None
        if node.requested:
            return ()
        node.requested = True
        self.rebirth_requests += 1
        return (self.rebirth_request(*key),)

    def _node_birth(self, node: _Node, message: Message) -> None:
        payload = message.payload
        node.online = True
        node.born = True
        node.offline_at = None
        node.requested = False
        node.held = {}
        node.deadline = None
        node.devices = {}
        node.metrics = {}
        node.aliases = {}
        node.bd_seq = None
        # A consumer does not assume a session starts at 0: the next message
        # is the one after whatever the NBIRTH carried.
        node.expected = None if payload.seq is None else (payload.seq + 1) % SEQUENCE_MODULUS
        for metric in payload.metrics:
            if metric.name is None:
                continue
            node.metrics[metric.name] = _Metric(metric, metric.name, payload)
            if metric.alias is not None:
                node.aliases[metric.alias] = (None, metric.name)
            if metric.name == BDSEQ_METRIC and not isinstance(metric.value, bool):
                node.bd_seq = metric.value
        key, _ = self._address(message)
        self._tell(key, None, message, payload.timestamp, tuple(node.metrics.values()))

    def _node_death(self, node: _Node, message: Message) -> None:
        bd_seq = next(
            (metric.value for metric in message.payload.metrics if metric.name == BDSEQ_METRIC),
            None,
        )
        if not node.online or bd_seq is None or bd_seq != node.bd_seq:
            # A will from an earlier session, or the second death of this one.
            self.ignored_deaths += 1
            return
        # The host's own clock: a broker may have published this on the
        # node's behalf, so the payload does not say when the node was lost.
        now = self._now()
        node.online = False
        node.born = False
        node.offline_at = now
        node.expected = None
        node.held = {}
        node.deadline = None
        for metric in node.metrics.values():
            metric.stale(now)
        lost = [device_id for device_id, device in node.devices.items() if device.online]
        for device in node.devices.values():
            device.offline(now)
        key, _ = self._address(message)
        self._tell(key, None, message, now, _by_name(node.metrics))
        for device_id in sorted(lost):
            self._tell(key, device_id, message, now, _by_name(node.devices[device_id].metrics))

    def _tell(
        self,
        key: tuple[str, str],
        device_id: str | None,
        message: Message,
        at: int,
        metrics: Sequence[_Metric],
    ) -> None:
        """Hand one applied message to whoever asked for the updates."""
        if self._on_update is None:
            return
        self._on_update(
            HostUpdate(
                message_type=message.message_type,
                group_id=key[0],
                edge_node_id=key[1],
                device_id=device_id,
                at=at,
                seq=message.payload.seq,
                metrics=tuple(metric.snapshot() for metric in metrics),
            )
        )

    def _take(
        self,
        key: tuple[str, str],
        node: _Node,
        message: Message,
        device_id: str | None,
        seq: int,
    ) -> tuple[Message, ...]:
        """Apply the next message of a node in order."""
        payload = message.payload
        node.expected = (seq + 1) % SEQUENCE_MODULUS
        kind = message.message_type
        if kind is MessageType.DBIRTH and device_id is not None:
            # A device that is born again may carry other aliases, so the ones
            # of its earlier birth go first.
            node.aliases = {
                alias: owner for alias, owner in node.aliases.items() if owner[0] != device_id
            }
            device = _Device()
            for metric in payload.metrics:
                if metric.name is None:
                    continue
                device.metrics[metric.name] = _Metric(metric, metric.name, payload)
                if metric.alias is not None:
                    node.aliases[metric.alias] = (device_id, metric.name)
            node.devices[device_id] = device
            self._tell(key, device_id, message, payload.timestamp, tuple(device.metrics.values()))
            return ()
        if kind is MessageType.DDEATH and device_id is not None:
            device = node.devices.get(device_id)
            if device is None:
                return self._request(key, node)
            # The edge node wrote this timestamp, so it says when the device
            # was lost.
            device.offline(payload.timestamp)
            self._tell(key, device_id, message, payload.timestamp, _by_name(device.metrics))
            return ()
        if device_id is None:
            metrics = node.metrics
        else:
            device = node.devices.get(device_id)
            if device is None or not device.online:
                return self._request(key, node)
            metrics = device.metrics
        updates: list[tuple[_Metric, Metric]] = []
        for metric in payload.metrics:
            name = metric.name
            if name is None and metric.alias is not None:
                owner, name = node.aliases.get(metric.alias, (device_id, None))
                if owner != device_id:
                    name = None
            if name is None or name not in metrics:
                return self._request(key, node)
            updates.append((metrics[name], metric))
        for held, metric in updates:
            held.take(metric, payload)
        self._tell(key, device_id, message, payload.timestamp, tuple(held for held, _ in updates))
        return ()

    def _writes(
        self, declared: Mapping[str, _Metric], writes: Mapping[str, Any], owner: str
    ) -> tuple[Metric, ...]:
        if not writes:
            raise ValueError(f"a command to {owner} writes at least one metric")
        metrics = []
        for name in sorted(writes):
            held = declared.get(name)
            if held is None:
                raise KeyError(
                    f"{name!r} was not in the birth certificate of {owner}; it declared "
                    f"{', '.join(sorted(declared)) or 'nothing'}"
                )
            value = writes[name]
            if held.datatype is not None and not _holds(held.datatype, value):
                raise ValueError(
                    f"{name!r} of {owner} is a {held.datatype.name}, which cannot hold {value!r}"
                )
            metrics.append(Metric(name=name, datatype=held.datatype, value=value))
        return tuple(metrics)

    def _command(
        self,
        group_id: str,
        edge_node_id: str,
        device_id: str | None,
        metrics: tuple[Metric, ...],
    ) -> Message:
        kind = MessageType.NCMD if device_id is None else MessageType.DCMD
        levels = [NAMESPACE, group_id, str(kind), edge_node_id]
        if device_id is not None:
            levels.append(device_id)
        for level in levels:
            # The host addresses whatever it hears, so an identifier is held
            # to what MQTT can publish on and not to the ISA-95 grammar the
            # edge nodes of this repo follow.
            if not level or "/" in level or any(mark in level for mark in RESERVED_IN_TOPIC):
                raise ValueError(
                    f"{level!r} cannot be one level of a topic a command is published on"
                )
        now = self._now()
        row = QOS_BY_TOPIC_CLASS[kind]
        stamped = tuple(
            Metric(
                value=metric.value,
                name=metric.name,
                datatype=metric.datatype,
                timestamp=now,
            )
            for metric in metrics
        )
        return Message(
            topic="/".join(levels),
            message_type=kind,
            # A command carries no sequence number: the sequence is the edge
            # node's count of what it published.
            payload=Payload(timestamp=now, metrics=stamped, seq=None),
            qos=row.qos,
            retain=row.retain,
        )


def _by_name(metrics: Mapping[str, _Metric]) -> tuple[_Metric, ...]:
    return tuple(metrics[name] for name in sorted(metrics))


def _quality(metric: Metric) -> Quality:
    """The quality a metric carries as a property, and good when it carries none."""
    carried = metric.properties.get("Quality")
    if isinstance(carried, bool) or not isinstance(carried, int):
        return Quality.GOOD
    try:
        return Quality(carried)
    except ValueError:
        return Quality.GOOD


def _holds(datatype: DataType, value: Any) -> bool:
    """Whether a value is one a metric of this datatype can be written with."""
    if datatype is DataType.Boolean:
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if datatype in _SIGNED_BITS:
        bits = _SIGNED_BITS[datatype]
        return isinstance(value, int) and -(2 ** (bits - 1)) <= value < 2 ** (bits - 1)
    if datatype in _UNSIGNED_BITS:
        return isinstance(value, int) and 0 <= value < 2 ** _UNSIGNED_BITS[datatype]
    if datatype in (DataType.Float, DataType.Double):
        return isinstance(value, int | float)
    if datatype in (DataType.String, DataType.Text, DataType.UUID):
        return isinstance(value, str)
    if datatype in (DataType.Bytes, DataType.File):
        return isinstance(value, bytes)
    # The structured and array types are not modeled here, so nothing is
    # claimed about a value written to one.
    return True
