"""An edge node that hosts devices of the catalog, and the nodes of a fleet.

WP-P3-04, docs/design/iot-fleet.md 3.3 and 4.1. A Sparkplug edge node is one
MQTT client session, and a device is a logical child of it with no session
of its own. A `CatalogEdgeNode` is that pair for devices built from the
catalog: one `EdgeNodeSession`, born with the metrics its `CatalogDevice`
children declare, and the step that samples every device whose cadence has
come round and publishes what the deadband lets through.

The session is built from the devices, so the metrics of a birth
certificate and the metrics a device publishes cannot differ. Devices are
kept in order of device id, and every list a step returns follows that
order, so two runs of one seed return the same messages in the same order
(D-03).

`catalog_fleet` builds the nodes of a fleet from a list of placements: which
device is of which catalog type and reports through which edge node. A fault
schedule gives each device its faults. A device id is unique in the fleet,
as 3.3 has it, and a scheduled fault names a device the fleet holds, as the
type it holds it as.

A node samples only while its session is born. A device with a session that
is down would buffer its samples, and store and forward is not built, so the
node refuses the step and takes no draw.

Not here: `EdgeNodeSpec` and the facility file it is read from, with the
agent kind, the gateway, and the MQTT client id of 3.3. Store and forward.
The node metrics of 5.6, such as `sf_dropped_records`. Step 1 of 5.2, so the
caller gives the state each device samples under.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from twinflow.kernel import Clock
from twinflow.sensors.catalog import SensorCatalog
from twinflow.sensors.deadband import BufferCounters, DeadbandPolicy
from twinflow.sensors.device import CatalogDevice, CatalogDeviceError, ChannelOutcome
from twinflow.sensors.device_clock import DeviceClock
from twinflow.sensors.records import Disposition
from twinflow.sensors.signal_models import SampleContext
from twinflow.sensors.sparkplug import EdgeNodeSession, Message, MetricSpec, SparkplugIds

if TYPE_CHECKING:
    # The schedule module reads the list of node fault modes, whose
    # connection module imports this one.
    from twinflow.sensors.fault_schedule import SensorFaultSchedule

__all__ = [
    "CatalogEdgeNode",
    "DevicePlacement",
    "NodeStep",
    "catalog_fleet",
]


@dataclass(frozen=True, slots=True)
class DevicePlacement:
    """Where one device of a fleet is: its catalog type and the edge node that hosts it."""

    device_id: str
    type_id: str
    edge_node_id: str


@dataclass(frozen=True, slots=True)
class NodeStep:
    """What one instant produced on one edge node."""

    #: `(device_id, outcome)` of every sample taken, in order of device id and
    #: then of channel. An outcome holds the answer key of its sample.
    outcomes: tuple[tuple[str, ChannelOutcome], ...]
    #: One DDATA for each device that published a sample, in order of device id.
    messages: tuple[Message, ...]
    #: How many DDATA the node did not send for want of a connection: one
    #: for each device with a sample that is `unsent`.
    unsent: int = 0


class CatalogEdgeNode:
    """One edge node session and the catalog devices it hosts.

    Every device carries the `group_id` and the `edge_node_id` of the node in
    its `SparkplugIds`. `clock`, `epoch_ms`, `node_metrics`,
    `primary_host_id`, and `servers` are those of `EdgeNodeSession`.
    """

    def __init__(
        self,
        group_id: str,
        edge_node_id: str,
        devices: Sequence[CatalogDevice],
        *,
        clock: Clock,
        epoch_ms: int = 0,
        node_metrics: Sequence[MetricSpec] = (),
        primary_host_id: str | None = None,
        servers: Sequence[str] = (),
    ) -> None:
        if not devices:
            raise CatalogDeviceError(
                f"edge node {edge_node_id!r} was given no device, and it hosts at least one"
            )
        hosted: dict[str, CatalogDevice] = {}
        for device in devices:
            ids = device.ids
            if (ids.group_id, ids.edge_node_id) != (group_id, edge_node_id):
                raise CatalogDeviceError(
                    f"device {device.device_id!r} is addressed below "
                    f"{ids.group_id}/{ids.edge_node_id}, and was given to edge node "
                    f"{group_id}/{edge_node_id}"
                )
            if device.device_id in hosted:
                raise CatalogDeviceError(
                    f"edge node {edge_node_id!r} was given two devices named {device.device_id!r}"
                )
            hosted[device.device_id] = device
        # The order of the session, which sorts a device id by its bytes.
        self._devices = {
            device_id: hosted[device_id] for device_id in sorted(hosted, key=str.encode)
        }
        self._clock = clock
        self._session = EdgeNodeSession(
            group_id=group_id,
            edge_node_id=edge_node_id,
            clock=clock,
            node_metrics=node_metrics,
            devices={device_id: device.metric_specs for device_id, device in self._devices.items()},
            epoch_ms=epoch_ms,
            primary_host_id=primary_host_id,
            servers=servers,
        )

    @property
    def session(self) -> EdgeNodeSession:
        """The Sparkplug session of the node. The caller connects it."""
        return self._session

    @property
    def ids(self) -> SparkplugIds:
        return self._session.ids

    @property
    def devices(self) -> tuple[CatalogDevice, ...]:
        """The devices the node hosts, in order of device id."""
        return tuple(self._devices.values())

    def device(self, device_id: str) -> CatalogDevice:
        if device_id not in self._devices:
            raise CatalogDeviceError(
                f"edge node {self.ids.edge_node_id!r} hosts no device {device_id!r}; "
                f"it hosts {', '.join(self._devices)}"
            )
        return self._devices[device_id]

    @property
    def counters(self) -> BufferCounters:
        """The counts of INV-SF-1 summed over the devices of the node."""
        total = BufferCounters()
        for device in self._devices.values():
            total.generated += device.counters.generated
            total.published += device.counters.published
            total.dropped += device.counters.dropped
            total.buffered += device.counters.buffered
            total.deadbanded += device.counters.deadbanded
        return total

    def births(self) -> tuple[Message, ...]:
        """The NBIRTH of the node and then the DBIRTH of each device, in order of device id.

        The session is connected first, and a node with a primary host has
        heard it say it is online.
        """
        birth = self._session.node_birth()
        return (birth, *(self._session.device_birth(device_id) for device_id in self._devices))

    def sample(
        self,
        contexts: SampleContext | Mapping[str, SampleContext],
        *,
        connected: bool = True,
    ) -> NodeStep:
        """Sample every channel that is due, and publish what the deadband lets through.

        `contexts` is one context for every device, or a context for each
        device id it names. A device it does not name takes no sample. Each
        device is asked which of its channels are due at the instant of its
        context, and a device with none takes no sample and no draw.

        A node whose clock is a `DeviceClock` stamps the records of each
        sample with the time that clock believes and its clock epoch, which
        is the time the session writes on the DDATA.

        `connected` false is a node with no connection. Its devices take
        their samples and their draws as on any other instant, no DDATA is
        built, and the step counts the ones that were not sent. Rule R6 of
        docs/design/variability-and-faults.md C.1 has a fault gate a publish
        and never change the draws a stream takes.
        """
        if connected and not self._session.is_born:
            raise RuntimeError(
                f"edge node {self.ids.edge_node_id!r} has not published its birth certificates; "
                "a sample taken now has no session to go out on, and nothing here buffers it"
            )
        if isinstance(contexts, SampleContext):
            by_device = dict.fromkeys(self._devices, contexts)
        else:
            for device_id in contexts:
                self.device(device_id)
            by_device = {
                device_id: contexts[device_id]
                for device_id in self._devices
                if device_id in contexts
            }
        outcomes: list[tuple[str, ChannelOutcome]] = []
        messages: list[Message] = []
        unsent = 0
        for device_id, ctx in by_device.items():
            device = self._devices[device_id]
            due = device.due(ctx.at_s)
            if not due:
                continue
            stamp = self._clock.stamp(device_id) if isinstance(self._clock, DeviceClock) else None
            sampled = device.sample(ctx, due, stamp=stamp, connected=connected)
            outcomes.extend((device_id, outcome) for outcome in sampled)
            if not connected:
                unsent += any(outcome.disposition is Disposition.UNSENT for outcome in sampled)
                continue
            message = device.ddata(self._session, sampled)
            if message is not None:
                messages.append(message)
        return NodeStep(tuple(outcomes), tuple(messages), unsent)


def catalog_fleet(
    catalog: SensorCatalog,
    group_id: str,
    placements: Sequence[DevicePlacement],
    streams: Callable[[str], Any],
    *,
    clock: Clock | Mapping[str, Clock],
    epoch_ms: int = 0,
    schedule: SensorFaultSchedule | None = None,
    deadband: DeadbandPolicy | Mapping[str, DeadbandPolicy] | None = None,
    primary_host_id: str | None = None,
    servers: Sequence[str] = (),
) -> tuple[CatalogEdgeNode, ...]:
    """The edge nodes of a fleet, in order of edge node id, each with its devices.

    `streams` returns the generator of a named stream, as `CatalogDevice`
    takes it. `schedule` gives each device its faults. Its node faults are
    not applied here: `scheduled_fleet` builds the path, the clock, and the
    connection driver of each node from them. `deadband` is one
    policy for every channel of every device, or a policy for each `type_id`
    it names. `clock` is one clock for every edge node, or the clock of each
    edge node by its id, which is how one node drifts and the next does not.

    Raises `CatalogDeviceError` when two placements share a device id, when a
    placement names a type the catalog does not hold, when a scheduled fault
    is on a device the fleet does not hold or holds as another type, when a
    node fault is on an edge node no placement is on, when
    `deadband` names a type no placement is of, and when `clock` leaves an
    edge node out or names one no placement is on.
    """
    types: dict[str, str] = {}
    for placement in placements:
        if placement.device_id in types:
            raise CatalogDeviceError(
                f"two devices of the fleet are named {placement.device_id!r}, "
                "and a device id is unique in the fleet"
            )
        known = [entry.type_id for entry in catalog.entries]
        if placement.type_id not in known:
            raise CatalogDeviceError(
                f"device {placement.device_id!r} is of type {placement.type_id!r}, which the "
                f"catalog does not hold; it holds {', '.join(known) or 'none'}"
            )
        types[placement.device_id] = placement.type_id
    for fault in schedule.faults if schedule is not None else ():
        held = types.get(fault.device_id)
        if held is None:
            raise CatalogDeviceError(
                f"{fault.instance_id} is on device {fault.device_id!r}, which the fleet "
                "does not hold"
            )
        if held != fault.type_id:
            raise CatalogDeviceError(
                f"{fault.instance_id} is on device {fault.device_id!r} as a {fault.type_id}, "
                f"and the fleet holds it as a {held}"
            )
    hosting = {placement.edge_node_id for placement in placements}
    for fault in schedule.node_faults if schedule is not None else ():
        if fault.edge_node_id not in hosting:
            raise CatalogDeviceError(
                f"{fault.instance_id} is on edge node {fault.edge_node_id!r}, which no "
                "placement of the fleet is on"
            )
    by_type: Mapping[str, DeadbandPolicy] = {}
    if isinstance(deadband, DeadbandPolicy):
        by_type = dict.fromkeys(types.values(), deadband)
    elif deadband is not None:
        for type_id in deadband:
            if type_id not in types.values():
                raise CatalogDeviceError(
                    f"a deadband was given for type {type_id!r}, which no device of the fleet is of"
                )
        by_type = deadband
    by_node: dict[str, list[CatalogDevice]] = {}
    for placement in placements:
        ids = SparkplugIds(
            group_id=group_id, edge_node_id=placement.edge_node_id, device_id=placement.device_id
        )
        device = CatalogDevice(
            catalog.entry(placement.type_id),
            ids,
            streams,
            faults=schedule.for_device(placement.device_id) if schedule is not None else (),
            deadband=by_type.get(placement.type_id),
        )
        by_node.setdefault(placement.edge_node_id, []).append(device)
    if isinstance(clock, Mapping):
        without = sorted(set(by_node) - set(clock), key=str.encode)
        unplaced = sorted(set(clock) - set(by_node), key=str.encode)
        if without or unplaced:
            raise CatalogDeviceError(
                "a clock is given for each edge node of the fleet and for no other; "
                f"without one: {', '.join(without) or 'none'}; "
                f"on no placement: {', '.join(unplaced) or 'none'}"
            )
        clocks: Mapping[str, Clock] = clock
    else:
        clocks = dict.fromkeys(by_node, clock)
    return tuple(
        CatalogEdgeNode(
            group_id,
            edge_node_id,
            by_node[edge_node_id],
            clock=clocks[edge_node_id],
            epoch_ms=epoch_ms,
            primary_host_id=primary_host_id,
            servers=servers,
        )
        for edge_node_id in sorted(by_node, key=str.encode)
    )
