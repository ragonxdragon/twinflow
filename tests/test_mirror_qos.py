"""Scenario S-IOT-15: the mirror at QoS 0 and at QoS 1, and one event log from both.

A day of two edge nodes goes through a site gateway, which publishes the
mirror to a historian. The same day goes out twice, once at each QoS, and at
QoS 1 the connection drops each hour with the redelivery fault acting for
part of the day. The business events are the records a `MirrorReader` takes,
so the documented normalization is that a record byte for byte the same as
one already taken is one event. The two event logs hash the same.

The second arm of the scenario publishes DDATA at QoS 1, which the Sparkplug
specification does not allow, and the conformance runner names the rules it
breaks.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.schemas import Envelope
from twinflow.sensors import (
    DROP_FAULT_ID,
    LINK_FLAP_MODE_ID,
    QOS_BY_TOPIC_CLASS,
    REDELIVER_FAULT_ID,
    REDELIVER_MODE_ID,
    REORDER_FAULT_ID,
    REORDER_MODE_ID,
    CarriedMessage,
    DevicePlacement,
    FaultInstance,
    HostAppSession,
    HostUpdate,
    MessageType,
    MirrorDelivery,
    MirrorReader,
    MirrorRecord,
    NamespaceMirror,
    RedeliveryPath,
    SampleContext,
    ScheduledNodeFault,
    SensorFaultSchedule,
    label_leaks,
    load_sensor_catalog,
    run_edge_node_conformance,
    schedule_labels,
    scheduled_fleet,
)
from twinflow.storage import ConfigSnapshot, Historian, HistorianError

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads(
    (REPO_ROOT / "schemas" / "iot" / "uns_mirror" / "v1.json").read_text(encoding="utf-8")
)
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
TICK_HZ = 1_000
GROUP = "twinflow:dc-01:conveyance"
RUN_ID = "run_01jabcdefghijklmnopqrstuvw"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Three vibration sensors below each of two nodes, and a temperature sensor below the first.
PLACEMENTS = (
    *(
        DevicePlacement(
            f"m{motor:02d}-vib", "vibration_velocity_iso", f"line-0{1 + (motor - 1) // 3}"
        )
        for motor in range(1, 7)
    ),
    DevicePlacement("m01-temp", "rtd_pt100", "line-01"),
)
#: What the fleet has wrong with it, so the mirror is made of late messages and
#: of deaths as well as of readings.
SCHEDULE = SensorFaultSchedule(
    node_faults=(
        ScheduledNodeFault(
            f"{REORDER_FAULT_ID}.0001",
            "line-01",
            REORDER_MODE_ID,
            REORDER_FAULT_ID,
            2 * HOUR,
            10 * HOUR,
            (("max_displacement", 2), ("reorder_p", 0.4)),
        ),
        ScheduledNodeFault(
            f"{DROP_FAULT_ID}.0001",
            "line-02",
            LINK_FLAP_MODE_ID,
            DROP_FAULT_ID,
            6 * HOUR,
            12 * HOUR,
            (("mean_down_s", 1800.0), ("mean_up_s", 3600.0)),
        ),
    )
)
#: The gateway's own connection drops on every hour of the day, and the fault
#: acts on the reconnects from hour 6 to hour 18.
RECONNECTS = tuple(hour * HOUR for hour in range(1, 24))
REDELIVERY = FaultInstance(
    f"{REDELIVER_FAULT_ID}.0001",
    REDELIVER_MODE_ID,
    6 * HOUR,
    18 * HOUR,
    params=(("redeliver_fraction", 0.5),),
)


@cache
def _arrivals() -> tuple[CarriedMessage, ...]:
    """Every message of the day, in the order the gateway has them."""
    clock = SimClock(tick_hz=TICK_HZ)
    fleet = scheduled_fleet(
        load_sensor_catalog(REPO_ROOT / "catalog" / "sensors"),
        GROUP,
        PLACEMENTS,
        lambda stream: generator_for(stream, base_seed=SEED),
        clock=clock,
        schedule=SCHEDULE,
        until_s=DAY,
        epoch_ms=EPOCH_MS,
    )
    carried = list(fleet.start(0.0))
    for step in range(int(DAY / QUARTER)):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            clock.advance_to(SimInstant(int(change_s * TICK_HZ)))
            carried.extend(fleet.change())
        clock.advance_to(SimInstant(int(at_s * TICK_HZ)))
        for node in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            carried.extend(node.carried)
        carried.extend(fleet.flush(at_s))
    return tuple(sorted(carried, key=lambda message: message.arrived_s))


@dataclass(frozen=True)
class _Day:
    """What one day at one QoS sent to the historian, and what it recorded."""

    records: tuple[tuple[float, MirrorRecord], ...]
    copies: tuple[MirrorDelivery, ...]
    path: RedeliveryPath
    reader: MirrorReader
    historian: Historian
    rebirth_requests: int

    @property
    def retained(self) -> dict[str, MirrorRecord]:
        return {copy.record.topic: copy.record for copy in self.copies}


def _gateway(qos: int) -> tuple[tuple[tuple[float, MirrorRecord], ...], int]:
    """The records the gateway publishes, each with the instant it goes out."""
    clock = SimClock(tick_hz=TICK_HZ)
    mirror = NamespaceMirror(clock=clock, epoch_ms=EPOCH_MS, qos=qos)
    out: list[tuple[float, MirrorRecord]] = []

    def publish(update: HostUpdate) -> None:
        at_s = int(clock.now()) / TICK_HZ
        out.extend((at_s, record) for record in mirror.records(update))

    host = HostAppSession(host_id="site-gateway", clock=clock, epoch_ms=EPOCH_MS, on_update=publish)
    host.connect()
    host.subscribe()
    host.birth()
    for message in _arrivals():
        clock.advance_to(SimInstant(int(message.arrived_s * TICK_HZ)))
        host.receive(message.message)
    assert mirror.unmirrored == 0
    return tuple(out), host.rebirth_requests


def _copies(
    path: RedeliveryPath, records: tuple[tuple[float, MirrorRecord], ...]
) -> Iterator[MirrorDelivery]:
    drops = list(RECONNECTS)
    for at_s, record in records:
        while drops and drops[0] <= at_s:
            yield from path.reconnect(drops.pop(0))
        yield path.send(at_s, record)
    for at_s in drops:
        yield from path.reconnect(max(at_s, records[-1][0]))


def _event(copy: MirrorDelivery, seq: int) -> Envelope:
    """The business event of one record, whose id is the content of the record.

    The mirror is an MQTT payload and no producer puts it in an envelope. This
    one is made here, so that the historian can hash the day.
    """
    record = copy.record
    return Envelope(
        specversion="1.0",
        id=hashlib.sha256(record.topic.encode() + b"\0" + record.wire).hexdigest(),
        source="/twinflow/sensors/mirror",
        type="twinflow.iot.uns_mirror",
        time=datetime(2026, 1, 1, tzinfo=UTC),
        datacontenttype="application/json",
        subject=record.topic,
        dataschema=SCHEMA["$id"],
        twinflowsimts=str(int(copy.sent_s * TICK_HZ)),
        twinflowrunid=RUN_ID,
        twinflowproducerid="device-agent",
        twinflowseq=str(seq),
        data=dict(record.payload),
    )


def _historian() -> Historian:
    clock = SimClock(tick_hz=TICK_HZ)
    clock.advance_to(SimInstant(int(DAY * TICK_HZ)))
    snapshot = ConfigSnapshot(
        run_id=RUN_ID,
        seed=SEED,
        replication_index=0,
        mode="simulation",
        config_hash="b" * 64,
        schema_snapshot_hash="c" * 64,
        faults_hash="d" * 64,
        profile="profiles/midmarket_3pl.yaml",
        scenario="S-IOT-15",
        tick_hz=TICK_HZ,
        horizon_ticks=int(DAY * TICK_HZ),
        warmup_ticks=0,
    )
    return Historian(clock=clock, snapshot=snapshot)


def _day(qos: int, *faults: FaultInstance) -> _Day:
    records, requests = _gateway(qos)
    path, reader, historian = RedeliveryPath(faults), MirrorReader(), _historian()
    copies = tuple(_copies(path, records))
    for copy in copies:
        if reader.take(copy.record.topic, copy.record.wire, dup=copy.dup):
            historian.append(_event(copy, len(historian)))
    return _Day(records, copies, path, reader, historian, requests)


@pytest.fixture(scope="module")
def at_qos_0() -> _Day:
    return _day(0, REDELIVERY)


@pytest.fixture(scope="module")
def at_qos_1() -> _Day:
    return _day(1, REDELIVERY)


# --------------------------------------------------------------- the first arm


def test_the_event_log_is_the_same_at_qos_0_and_at_qos_1(at_qos_0: _Day, at_qos_1: _Day) -> None:
    assert len(at_qos_0.historian) == len(at_qos_0.records) > 0
    assert at_qos_1.historian.hash() == at_qos_0.historian.hash()
    assert at_qos_1.historian.violations() == []


def test_the_fault_is_what_makes_the_redelivery_count(at_qos_0: _Day, at_qos_1: _Day) -> None:
    """The counts section 5.3 of the design records for this day."""
    clean = _day(1)
    assert (at_qos_0.path.redelivered, clean.path.redelivered) == (0, 0)
    assert at_qos_1.path.redelivered == at_qos_1.reader.counts.repeats > 0
    assert len(at_qos_1.path.ground_truth()) == at_qos_1.path.redelivered
    assert {
        "records": len(at_qos_1.records),
        "tombstones": sum(record.payload["seq"] is None for _, record in at_qos_1.records),
        "redelivered": at_qos_1.path.redelivered,
        "rebirth_requests": at_qos_1.rebirth_requests,
    } == {"records": 588, "tombstones": 6, "redelivered": 268, "rebirth_requests": 0}


def test_without_the_reader_the_historian_refuses_the_first_repeat(at_qos_1: _Day) -> None:
    """The idempotency assertion C.4 names, in the writer: an event id is recorded once."""
    historian = _historian()
    with pytest.raises(HistorianError, match="TF-S012"):
        for copy in at_qos_1.copies:
            historian.append(_event(copy, len(historian)))
    first = at_qos_1.path.ground_truth()[0]
    assert len(historian) == first["arrival"]


def test_a_subscriber_that_arrives_after_the_day_is_handed_the_same_values(
    at_qos_0: _Day, at_qos_1: _Day
) -> None:
    held = {topic: record.wire for topic, record in at_qos_1.retained.items()}
    assert held == {topic: record.wire for topic, record in at_qos_0.retained.items()}
    assert len(held) == len(PLACEMENTS)


def test_every_record_of_the_day_is_one_the_schema_takes_and_holds_no_label(
    at_qos_1: _Day,
) -> None:
    validator = jsonschema.Draft202012Validator(SCHEMA)
    for _, record in at_qos_1.records:
        validator.validate(json.loads(record.wire))
    labels = (*schedule_labels(SCHEDULE), REDELIVER_FAULT_ID, REDELIVERY.instance_id)
    assert label_leaks([copy.record for copy in at_qos_1.copies], labels=labels) == ()
    assert label_leaks(at_qos_1.path.ground_truth(), labels=labels)


# --------------------------------------------------------------- the second arm


def test_ddata_at_qos_1_is_named_as_the_departure_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    def failed() -> dict[str, Any]:
        report = run_edge_node_conformance()
        return {row.assertion_id: row for row in report.results if not row.passed}

    before = failed()
    ddata = replace(QOS_BY_TOPIC_CLASS[MessageType.DDATA], qos=1)
    monkeypatch.setattr(
        "twinflow.sensors.sparkplug.QOS_BY_TOPIC_CLASS",
        {**QOS_BY_TOPIC_CLASS, MessageType.DDATA: ddata},
    )
    assert "tck-id-payloads-ddata-qos" not in before
    departed = set(failed()) - set(before)
    assert "tck-id-payloads-ddata-qos" in departed
    assert all("ddata" in rule for rule in departed)
