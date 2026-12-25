"""A fleet with the node faults of a schedule applied, built in one call.

WP-P3-04, docs/design/iot-fleet.md 5.12, and
docs/design/variability-and-faults.md C.2 and C.3. A fault schedule lists
the faults of a run, and `catalog_fleet` gives each device the sensor faults
listed for it. A node fault acts on a part of an edge node that the fleet
does not hold: the clock the node stamps with, its connection, and the path
its messages take. `scheduled_fleet` builds those parts for every edge node
from the schedule and puts them in the order a message meets them:

    DeviceClock        the node stamps a message with the time it believes
    DroppingEdgeNode   the node sends it only while it has a connection
    ReorderPath        the path may hold it behind later messages
    LatencyPath        the path delivers it after a latency

A `ScheduledEdgeNode` is one node with its four parts, and a
`ScheduledFleet` is the nodes of a run. The caller owns the clock of the
run, as it does with each part: it sets the clock to an instant and then
asks for the change or the sample of that instant.

The fleet also keeps the instant the run shows each node fault at, which the
answer key of the fault carries as `detectable_from_sim_ts`:

    F-NET-REORDER      the arrival of the first message that came after a
                       message sent later than it
    F-NET-LATENCY      the arrival of the first message the instance slowed
    F-DEV-DROP         the first loss of the connection
    F-DEV-CRASHLOOP    the first crash
    F-DEV-CLOCKDRIFT   the arrival of the first message whose stamp is not
                       the one the clock gives without the instance

An arrival is the instant a listener past both paths has the message. A
fault the run has not shown has None, and so does one it never shows: a
reorder instance that moved no message, a clock fault that moved no stamp
by a tick. `detectable_from` is what `write_fault_run_files` takes as
`node_detectable_from`.

Rule R6 of C.1 has a fault leave the draws of every stream but its own as
they are, and the fleet keeps a connection fault to it. While a node is
down its devices take their samples and their draws, nothing is sent, and
the latency path takes the draw of each message that was not sent. The will
and the births a connection fault causes take their latency from the stream
`fault.<fault_id>.<serial>.latency` of the instance. A sensor then reads
after an outage what it reads on a run with no fault, and a message of the
node takes the latency it takes there.

A stamp is judged at the send. The clock of the run is read then, and the
offset of the clock of the node is set against the offset of the same clock
with the instance left out, each rounded to a tick. The NDEATH of a loss is
left out of that: it is the will, which the session stamped when it
connected.

Not here: a node with a primary host application, which the connection
driver refuses. A reorder path that releases a held message on its own after
a time: the caller flushes. Limits for the monitors of a listener, which are
fitted on a clean run of the node they watch.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.kernel import Clock
from twinflow.sensors.catalog import SensorCatalog
from twinflow.sensors.connection import (
    CRASHLOOP_FAULT_ID,
    DROP_FAULT_ID,
    DroppingEdgeNode,
    down_windows,
)
from twinflow.sensors.deadband import DeadbandPolicy
from twinflow.sensors.device import ChannelOutcome
from twinflow.sensors.device_clock import (
    CLOCKDRIFT_FAULT_ID,
    ClockTrajectory,
    DeviceClock,
    clock_trajectory,
    provision_skew_ppm,
)
from twinflow.sensors.edge_node import DevicePlacement, catalog_fleet
from twinflow.sensors.fault_schedule import SensorFaultSchedule
from twinflow.sensors.faults import fault_stream
from twinflow.sensors.signal_models import SampleContext
from twinflow.sensors.sparkplug import Message, MessageType
from twinflow.sensors.transport import (
    INGEST_LATENCY_MEDIAN_S,
    INGEST_LATENCY_SIGMA_LOG,
    LATENCY_FAULT_ID,
    REORDER_FAULT_ID,
    DeliveredMessage,
    LatencyPath,
    ReorderPath,
)

__all__ = [
    "CarriedMessage",
    "CarriedStep",
    "ScheduledEdgeNode",
    "ScheduledFleet",
    "ScheduledFleetError",
    "scheduled_fleet",
]


class ScheduledFleetError(ValueError):
    """A fleet, or a call on one, that `scheduled_fleet` refuses."""


@dataclass(frozen=True, slots=True)
class CarriedMessage:
    """One message of an edge node as a listener past both paths has it."""

    #: Place in the order the edge node sent it, from zero.
    position: int
    #: Place in the order it arrived, from zero.
    arrival: int
    #: Sim time of the send, seconds.
    sent_s: float
    #: Sim time of the arrival, seconds: the instant the reorder path
    #: released the message, plus the latency of the path.
    arrived_s: float
    #: The message that was sent, unchanged.
    message: Message
    #: The reorder instance that held the message, or None.
    held_by: str | None
    #: The latency instance that slowed the message, or None.
    slowed_by: str | None
    #: Whether a message sent later arrived before this one.
    late: bool


@dataclass(frozen=True, slots=True)
class CarriedStep:
    """What one instant produced on one edge node, and what a listener has of it."""

    edge_node_id: str
    #: False when the node had no connection, and so took no sample.
    up: bool
    #: `(device_id, outcome)` of every sample taken, as `NodeStep` holds them.
    #: An outcome holds the answer key of its sample.
    outcomes: tuple[tuple[str, ChannelOutcome], ...]
    #: The messages that arrived, in order of arrival. A message the reorder
    #: path holds is not here, and arrives with a later send or a flush.
    carried: tuple[CarriedMessage, ...]


class ScheduledEdgeNode:
    """One edge node, its clock, its connection, and its two paths in a row.

    `scheduled_fleet` builds one. `without` maps each clock fault of the
    node to the trajectory of its clock with that instance left out, which
    is what a stamp is set against. `latency_streams` maps each connection
    fault of the node to the stream the latency of a will or a rebirth it
    causes is drawn from.

    The caller owns the clock of the run. Before `start`, `change`, and
    `sample` it sets that clock to the instant of the call, since the node
    stamps its messages with the time its own clock believes then.
    """

    def __init__(
        self,
        driver: DroppingEdgeNode,
        clock: DeviceClock,
        reorder: ReorderPath,
        latency: LatencyPath,
        *,
        instance_ids: Sequence[str] = (),
        without: Mapping[str, ClockTrajectory] | None = None,
        latency_streams: Mapping[str, str] | None = None,
    ) -> None:
        self._driver = driver
        self._clock = clock
        self._reorder = reorder
        self._latency = latency
        self._instance_ids = tuple(instance_ids)
        self._without = dict(without or {})
        self._latency_streams = dict(latency_streams or {})
        self._shown: dict[str, float] = {}
        self._stamped: dict[int, tuple[str, ...]] = {}
        self._caused: dict[int, str] = {}

    @property
    def edge_node_id(self) -> str:
        return self._driver.node.ids.edge_node_id

    @property
    def driver(self) -> DroppingEdgeNode:
        """The node and its down windows. Its `node` is the `CatalogEdgeNode`."""
        return self._driver

    @property
    def clock(self) -> DeviceClock:
        """The clock the node believes."""
        return self._clock

    @property
    def reorder(self) -> ReorderPath:
        """The first path, with the answer key of its reorder faults."""
        return self._reorder

    @property
    def latency(self) -> LatencyPath:
        """The second path, with the answer key of its latency faults."""
        return self._latency

    @property
    def next_change_s(self) -> float | None:
        """The next instant the connection changes. None when it does not change again."""
        return self._driver.next_change_s

    def start(self, at_s: float = 0.0) -> tuple[CarriedMessage, ...]:
        """Open the first session of the node at `at_s`, and return the births that arrive."""
        return self._carry(at_s, self._driver.start(at_s))

    def change(self) -> tuple[CarriedMessage, ...]:
        """Lose the connection or open it again, and return what arrives of it.

        The caller has set the clock of the run to `next_change_s`. A loss
        sends the will, and a return the birth certificates of a new session.
        """
        change = self._driver.change()
        if not change.up:
            self._shown.setdefault(change.instance_id, change.at_s)
        return self._carry(
            change.at_s, change.messages, stream=self._latency_streams[change.instance_id]
        )

    def sample(self, contexts: SampleContext | Mapping[str, SampleContext]) -> CarriedStep:
        """Sample the devices of the node, and send what they publish down the paths.

        `contexts` is as `CatalogEdgeNode.sample` takes it. The messages are
        sent at the latest instant the contexts name. A node with no
        connection takes its samples and sends none, and the latency path
        takes the draw of each message that was not sent.
        """
        up = self._driver.is_up
        step = self._driver.sample(contexts)
        self._latency.skip(step.unsent)
        given = [contexts] if isinstance(contexts, SampleContext) else list(contexts.values())
        if not step.messages:
            return CarriedStep(self.edge_node_id, up, step.outcomes, ())
        at_s = max(ctx.at_s for ctx in given)
        return CarriedStep(self.edge_node_id, up, step.outcomes, self._carry(at_s, step.messages))

    def flush(self, at_s: float | None = None) -> tuple[CarriedMessage, ...]:
        """Release every message the reorder path holds, and return them as they arrive.

        `at_s` is the instant of the release, and the instant of the last
        send when none is given.
        """
        return tuple(self._onward(self._reorder.flush(at_s)))

    def detectable_from(self) -> dict[str, float | None]:
        """The instant the run has shown each node fault of this node at, by instance id.

        None for a fault the run has not shown. The module docstring says
        what the instant is for each fault class.
        """
        return {instance_id: self._shown.get(instance_id) for instance_id in self._instance_ids}

    def _carry(
        self, at_s: float, messages: Sequence[Message], *, stream: str | None = None
    ) -> tuple[CarriedMessage, ...]:
        carried: list[CarriedMessage] = []
        for message in messages:
            position = self._reorder.sent
            moved = self._moved_stamp(message)
            if moved:
                self._stamped[position] = moved
            if stream is not None:
                self._caused[position] = stream
            carried.extend(self._onward(self._reorder.send(at_s, message)))
        return tuple(carried)

    def _onward(self, released: Sequence[DeliveredMessage]) -> Iterator[CarriedMessage]:
        for held in released:
            arrived = self._latency.send(
                held.arrived_s, held.message, stream=self._caused.pop(held.position, None)
            )
            if held.late and held.instance_id is not None:
                self._shown.setdefault(held.instance_id, arrived.arrived_s)
            if arrived.instance_id is not None:
                self._shown.setdefault(arrived.instance_id, arrived.arrived_s)
            for instance_id in self._stamped.pop(held.position, ()):
                self._shown.setdefault(instance_id, arrived.arrived_s)
            yield CarriedMessage(
                held.position,
                arrived.position,
                held.sent_s,
                arrived.arrived_s,
                held.message,
                held.instance_id,
                arrived.instance_id,
                held.late,
            )

    def _moved_stamp(self, message: Message) -> tuple[str, ...]:
        """The clock faults, not shown yet, that a stamp taken now is moved by."""
        pending = [instance_id for instance_id in self._without if instance_id not in self._shown]
        if not pending or message.message_type is MessageType.NDEATH:
            return ()
        tick_hz = self._clock.tick_hz
        true_s = int(self._clock.clock.now()) / tick_hz
        mine = round(self._clock.trajectory.offset_s(true_s) * tick_hz)
        return tuple(
            instance_id
            for instance_id in pending
            if round(self._without[instance_id].offset_s(true_s) * tick_hz) != mine
        )


class ScheduledFleet:
    """The edge nodes of a run, in order of edge node id.

    `scheduled_fleet` builds one. The caller owns the clock of the run and
    walks the run in time order: while `next_change_s` is at or before the
    next sample, it sets the clock to that instant and calls `change`, and
    then it sets the clock to the instant of the sample and calls `sample`.
    """

    def __init__(self, nodes: Sequence[ScheduledEdgeNode]) -> None:
        ordered = sorted(nodes, key=lambda node: node.edge_node_id.encode())
        for earlier, later in zip(ordered, ordered[1:], strict=False):
            if earlier.edge_node_id == later.edge_node_id:
                raise ScheduledFleetError(
                    f"two nodes of the fleet are named {later.edge_node_id!r}, and an edge "
                    "node id is unique in the fleet"
                )
        self._nodes = tuple(ordered)

    @property
    def nodes(self) -> tuple[ScheduledEdgeNode, ...]:
        return self._nodes

    def node(self, edge_node_id: str) -> ScheduledEdgeNode:
        for node in self._nodes:
            if node.edge_node_id == edge_node_id:
                return node
        held = ", ".join(node.edge_node_id for node in self._nodes) or "none"
        raise ScheduledFleetError(f"the fleet holds no edge node {edge_node_id!r}; it holds {held}")

    @property
    def next_change_s(self) -> float | None:
        """The next instant the connection of a node changes. None when none does again."""
        due = self._due()
        return None if due is None else due[0]

    def start(self, at_s: float = 0.0) -> tuple[CarriedMessage, ...]:
        """Open the first session of every node at `at_s`, and return the births that arrive."""
        return tuple(carried for node in self._nodes for carried in node.start(at_s))

    def change(self) -> tuple[CarriedMessage, ...]:
        """Perform the next connection change of the fleet, and return what arrives of it.

        The caller has set the clock of the run to `next_change_s`. Two
        nodes that change at one instant change in order of edge node id.
        """
        due = self._due()
        if due is None:
            raise ScheduledFleetError("no connection of the fleet changes again")
        return due[1].change()

    def sample(
        self, contexts: SampleContext | Mapping[str, SampleContext]
    ) -> tuple[CarriedStep, ...]:
        """Sample every node, and return the step of each in order of edge node id.

        `contexts` is one context for every device of the fleet, or a
        context for each device id it names. A device id no node of the
        fleet holds is refused before any sample is taken.
        """
        if isinstance(contexts, SampleContext):
            return tuple(node.sample(contexts) for node in self._nodes)
        homes = {
            device.ids.device_id: node.edge_node_id
            for node in self._nodes
            for device in node.driver.node.devices
        }
        unknown = sorted(device_id for device_id in contexts if device_id not in homes)
        if unknown:
            raise ScheduledFleetError(
                f"a context names {', '.join(unknown)}, which no edge node of the fleet holds"
            )
        return tuple(
            node.sample(
                {
                    device_id: ctx
                    for device_id, ctx in contexts.items()
                    if homes[device_id] == node.edge_node_id
                }
            )
            for node in self._nodes
        )

    def flush(self, at_s: float | None = None) -> tuple[CarriedMessage, ...]:
        """Release every message a reorder path of the fleet holds, node by node."""
        return tuple(carried for node in self._nodes for carried in node.flush(at_s))

    def detectable_from(self) -> dict[str, float | None]:
        """The instant the run has shown each node fault of the schedule at, by instance id.

        It is the `node_detectable_from` of `write_fault_run_files` and the
        argument of `SensorFaultSchedule.node_ground_truth`.
        """
        shown: dict[str, float | None] = {}
        for node in self._nodes:
            shown.update(node.detectable_from())
        return shown

    def _due(self) -> tuple[float, ScheduledEdgeNode] | None:
        due = [
            (change_s, node) for node in self._nodes if (change_s := node.next_change_s) is not None
        ]
        if not due:
            return None
        return min(due, key=lambda pair: (pair[0], pair[1].edge_node_id.encode()))


def _skew_of(
    skew_ppm: float | Mapping[str, float] | None,
    streams: Callable[[str], Any],
    edge_node_id: str,
) -> float:
    if skew_ppm is None:
        return provision_skew_ppm(streams, edge_node_id)
    if isinstance(skew_ppm, Mapping):
        if edge_node_id not in skew_ppm:
            raise ScheduledFleetError(
                f"skew_ppm gives a skew to {', '.join(sorted(skew_ppm)) or 'no edge node'}, "
                f"and leaves out edge node {edge_node_id!r}"
            )
        return skew_ppm[edge_node_id]
    return skew_ppm


def scheduled_fleet(
    catalog: SensorCatalog,
    group_id: str,
    placements: Sequence[DevicePlacement],
    streams: Callable[[str], Any],
    *,
    clock: Clock,
    schedule: SensorFaultSchedule,
    until_s: float,
    resync_interval_s: float | None = None,
    skew_ppm: float | Mapping[str, float] | None = None,
    epoch_ms: int = 0,
    deadband: DeadbandPolicy | Mapping[str, DeadbandPolicy] | None = None,
    servers: Sequence[str] = (),
    median_s: float = INGEST_LATENCY_MEDIAN_S,
    sigma_log: float = INGEST_LATENCY_SIGMA_LOG,
) -> ScheduledFleet:
    """The edge nodes of a fleet, each with the faults `schedule` lists for it.

    `catalog`, `group_id`, `placements`, `streams`, `epoch_ms`, `deadband`,
    and `servers` are those of `catalog_fleet`, which gives each device its
    sensor faults. `clock` is the clock of the run, which every node reads
    through a clock of its own. `until_s` is the end of the run: the clock
    of a node is not known past it, and no down window starts at or after
    it.

    `skew_ppm` is the skew of every clock, or the skew of each edge node by
    its id. None draws the skew of each node with `provision_skew_ppm`.
    `resync_interval_s` is how often a node sets its clock, and None is a
    fleet whose nodes never do. `median_s` and `sigma_log` are those of the
    `LatencyPath` of every node.

    Raises `CatalogDeviceError` for what `catalog_fleet` refuses,
    `ScheduledFleetError` when `skew_ppm` leaves an edge node out or names
    one no placement is on, and the error of a part for an instance the
    part refuses.
    """
    edge_node_ids = sorted({placement.edge_node_id for placement in placements})
    if isinstance(skew_ppm, Mapping):
        unknown = sorted(set(skew_ppm) - set(edge_node_ids))
        if unknown:
            raise ScheduledFleetError(
                f"skew_ppm names {', '.join(unknown)}, which no placement of the fleet is on"
            )

    clocks: dict[str, DeviceClock] = {}
    without: dict[str, dict[str, ClockTrajectory]] = {}
    for edge_node_id in edge_node_ids:
        skew = _skew_of(skew_ppm, streams, edge_node_id)
        faults = schedule.for_node(edge_node_id, CLOCKDRIFT_FAULT_ID)

        def trajectory(held: Sequence[Any], skew: float = skew) -> ClockTrajectory:
            return clock_trajectory(
                until_s=until_s,
                skew_ppm=skew,
                resync_interval_s=resync_interval_s,
                faults=held,
            )

        clocks[edge_node_id] = DeviceClock(clock, trajectory(faults))
        without[edge_node_id] = {
            fault.instance_id: trajectory([other for other in faults if other is not fault])
            for fault in faults
        }

    nodes = catalog_fleet(
        catalog,
        group_id,
        placements,
        streams,
        clock=clocks,
        epoch_ms=epoch_ms,
        schedule=schedule,
        deadband=deadband,
        servers=servers,
    )
    scheduled: list[ScheduledEdgeNode] = []
    for node in nodes:
        edge_node_id = node.ids.edge_node_id
        windows = [
            window
            for fault_id in (DROP_FAULT_ID, CRASHLOOP_FAULT_ID)
            for fault in schedule.for_node(edge_node_id, fault_id)
            for window in down_windows(fault, streams, until_s=until_s)
        ]
        scheduled.append(
            ScheduledEdgeNode(
                DroppingEdgeNode(node, windows),
                clocks[edge_node_id],
                ReorderPath(schedule.for_node(edge_node_id, REORDER_FAULT_ID), streams),
                LatencyPath(
                    edge_node_id,
                    streams,
                    median_s=median_s,
                    sigma_log=sigma_log,
                    faults=schedule.for_node(edge_node_id, LATENCY_FAULT_ID),
                ),
                instance_ids=[fault.instance_id for fault in schedule.for_node(edge_node_id)],
                without=without[edge_node_id],
                latency_streams={
                    fault.instance_id: fault_stream(fault_id, fault.instance_id, "latency")
                    for fault_id in (DROP_FAULT_ID, CRASHLOOP_FAULT_ID)
                    for fault in schedule.for_node(edge_node_id, fault_id)
                },
            )
        )
    return ScheduledFleet(scheduled)
