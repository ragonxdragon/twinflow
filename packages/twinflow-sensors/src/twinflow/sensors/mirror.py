"""The JSON mirror of the namespace, as the site gateway publishes it.

WP-P3-04, docs/design/iot-fleet.md 4.2. Sparkplug is the wire format of the
fleet, and a subscriber needs the birth certificates to read it. The mirror
is the same readings on the plain ISA-95 topics, one JSON record a metric,
retained, so a client with nothing but a topic filter can read them and one
that arrives late is handed the last value. The design has the site gateway
publish it, because publishing at the edge doubles the traffic of the
constrained link.

A `NamespaceMirror` is the gateway's half. The gateway hears the fleet as a
Sparkplug host application does, so it runs a `HostAppSession`, and the
mirror takes each `HostUpdate` of that session and returns the records to
publish. The session puts the messages of an edge node in order, drops what
it cannot place, and ignores a death that is not the live session's, so an
older reading never overwrites a newer one on a retained topic.

What each update makes:

- A DDATA makes one record for each metric it carries.
- A DBIRTH makes a record for each metric that carries a value and none for
  one whose value is null. A birth declares a metric before it has a reading,
  and a node asked for a rebirth births devices that are well, so a null
  there would blank a reading that still stands.
- A DDEATH makes a record for every metric of the device, with a null value
  and the quality `bad`. A retained value that outlives its device is what
  the design calls the classic failure of a namespace.
- An NDEATH takes the devices of the node with it, so it makes the same
  records for each device that was online. The design names the DDEATH alone.
- An NBIRTH and an NDATA make none. A node metric has no equipment level, so
  it has no six-level address.

The payload is `schemas/iot/uns_mirror/v1.json`, and `mirror_record` builds
it for this module and for `EdgeNodeSession.mirror_records`, which renders
the mirror at the edge node for a deployment that wants it at tier 1.

Four things the design leaves open, and what is done here:

- 4.2 puts a root level in front of the six, `twinflow` by default, and
  ARCHITECTURE.md section 5 fixes device telemetry at six levels with
  `twinflow` as the enterprise. The page is the normative one, so there is
  no root unless `root` gives one.
- 4.2 shows a `clock_epoch_id`. No Sparkplug message of an edge node carries
  the epoch of its clock, so a gateway has none to write and the key is left
  out.
- A record of a death has a null `seq`: no reading was numbered. Its
  `device_ts` is the instant of the death, which for an NDEATH is the
  gateway's own clock, since a broker may have published it for the node.
- A metric whose device or name is not a level of the ISA-95 grammar, or
  whose value JSON cannot carry, makes no record and is counted in
  `unmirrored`. A foreign edge node may birth one, and refusing the message
  would stop the metrics beside it.

Not here: the `uns.mirror` block of the facility file, so the caller gives
its three settings. What a gateway that loses its own connection does to the
topics it retained, which is why every record carries `stale_after_s`. A
device that is gone from the next birth of its node with no death before it:
its last record stands until a subscriber calls it stale.
"""

from __future__ import annotations

from twinflow.config import UnsPath
from twinflow.kernel import Clock
from twinflow.sensors.host import HostMetricState, HostUpdate
from twinflow.sensors.sparkplug import (
    MIRROR_QOS,
    MIRROR_STALE_AFTER_S,
    MessageType,
    MirrorRecord,
    Quality,
    SparkplugIds,
    mirror_record,
)

__all__ = ["NamespaceMirror"]

_DEATHS = frozenset({MessageType.DDEATH, MessageType.NDEATH})


class NamespaceMirror:
    """The records the site gateway publishes for what its host session applied.

    `clock` is the gateway's, and `epoch_ms` the UTC instant sim time is
    counted from, as the host session has them. `root` is a level in front of
    the six. `stale_after_s` goes into every record. `qos` is 1 in the matrix
    of 5.4, and may be 0.
    """

    def __init__(
        self,
        *,
        clock: Clock,
        epoch_ms: int = 0,
        root: str | None = None,
        stale_after_s: float = MIRROR_STALE_AFTER_S,
        qos: int = MIRROR_QOS,
    ) -> None:
        if isinstance(stale_after_s, bool) or not stale_after_s > 0:
            raise ValueError(
                f"stale_after_s is a number of seconds above zero, and got {stale_after_s!r}"
            )
        if isinstance(qos, bool) or qos not in (0, 1):
            raise ValueError(f"the mirror goes out at QoS 0 or QoS 1, and got {qos!r}")
        if root is not None and not UnsPath.is_identifier(root):
            raise ValueError(
                f"the mirror root {root!r} is not a lowercase kebab-case identifier, and it is "
                "one level of every topic the mirror publishes on"
            )
        self._clock = clock
        self._epoch_ms = epoch_ms
        self._root = root
        self._stale_after_s = stale_after_s
        self._qos = qos
        #: How many metrics made no record for want of an address or a JSON value.
        self.unmirrored = 0

    def records(self, update: HostUpdate) -> tuple[MirrorRecord, ...]:
        """The records to publish for one update, in the order of its metrics."""
        if update.device_id is None:
            return ()
        dead = update.message_type in _DEATHS
        records = []
        for metric in update.metrics:
            if metric.value is None and update.message_type is MessageType.DBIRTH:
                continue
            try:
                records.append(self._record(update, metric, dead=dead))
            except ValueError:
                self.unmirrored += 1
        return tuple(records)

    def _record(self, update: HostUpdate, metric: HostMetricState, *, dead: bool) -> MirrorRecord:
        ids = SparkplugIds(update.group_id, update.edge_node_id, update.device_id or "")
        return mirror_record(
            ids.to_uns_path(metric.name),
            value=None if dead else metric.value,
            unit=metric.unit,
            quality=Quality.BAD if dead else metric.quality,
            device_ts=self._since_epoch(update.at if dead else metric.timestamp),
            ingest_ts=int(self._clock.now()) / self._clock.tick_hz,
            seq=None if dead else update.seq,
            root=self._root,
            stale_after_s=self._stale_after_s,
            qos=self._qos,
        )

    def _since_epoch(self, utc_ms: int) -> float:
        return (utc_ms - self._epoch_ms) / 1000
