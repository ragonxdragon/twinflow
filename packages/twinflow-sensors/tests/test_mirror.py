"""The JSON mirror a site gateway publishes, held against the sessions on both sides of it.

An `EdgeNodeSession` publishes, a `HostAppSession` applies, and a
`NamespaceMirror` makes the records. Each test reads the records, or the last
one on each topic, which is what a broker that retains them hands a client
that subscribes late.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from twinflow.config import UnsPath
from twinflow.kernel import Frame, InMemoryBus, SimClock, SimInstant
from twinflow.sensors import (
    MIRROR_STALE_AFTER_S,
    DataType,
    EdgeNodeSession,
    HostAppSession,
    HostUpdate,
    Message,
    MessageType,
    Metric,
    MetricSpec,
    MirrorRecord,
    NamespaceMirror,
    Quality,
    SparkplugIds,
    mirror_topic_for,
    topic_for,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCHEMA = json.loads(
    (REPO_ROOT / "schemas" / "iot" / "uns_mirror" / "v1.json").read_text(encoding="utf-8")
)
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
PORTAL = "portal-03"
CONVEYOR = "conveyor-02"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
PREFIX = "twinflow/dc-01/receiving/inbound-line-01"
READ_RATE = f"{PREFIX}/portal-03/read_rate"
EPCS = f"{PREFIX}/portal-03/unique_epcs"
MOTOR = f"{PREFIX}/conveyor-02/motor_temp_c"


class Gateway:
    """A host session and the mirror it feeds, with what a broker would retain."""

    def __init__(self, clock: SimClock, **options: Any) -> None:
        self.updates: list[HostUpdate] = []
        self.records: list[MirrorRecord] = []
        self.mirror = NamespaceMirror(clock=clock, epoch_ms=EPOCH_MS, **options)
        self.host = HostAppSession(
            host_id="site-gateway", clock=clock, epoch_ms=EPOCH_MS, on_update=self._update
        )
        self.host.connect()
        self.host.subscribe()
        self.host.birth()

    def _update(self, update: HostUpdate) -> None:
        self.updates.append(update)
        self.records.extend(self.mirror.records(update))

    def hear(self, *messages: Message) -> tuple[Message, ...]:
        return tuple(command for message in messages for command in self.host.receive(message))

    @property
    def retained(self) -> dict[str, dict[str, Any]]:
        return {record.topic: dict(record.payload) for record in self.records}


def _clock() -> SimClock:
    return SimClock(tick_hz=1_000)


def _at(clock: SimClock, seconds: float) -> None:
    clock.advance_to(SimInstant(int(seconds * 1_000)))


def _edge(clock: SimClock) -> EdgeNodeSession:
    return EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=clock,
        node_metrics=(MetricSpec(name="sf_dropped_records", datatype=DataType.UInt64, unit="1"),),
        devices={
            PORTAL: (
                MetricSpec(name="read_rate", datatype=DataType.Float, unit="1"),
                MetricSpec(name="unique_epcs", datatype=DataType.UInt32, unit="1"),
            ),
            CONVEYOR: (MetricSpec(name="motor_temp_c", datatype=DataType.Float, unit="Cel"),),
        },
        epoch_ms=EPOCH_MS,
    )


def _births(edge: EdgeNodeSession) -> tuple[Message, ...]:
    return (edge.node_birth(), edge.device_birth(CONVEYOR), edge.device_birth(PORTAL))


def _born(clock: SimClock, **options: Any) -> tuple[Gateway, EdgeNodeSession]:
    gateway, edge = Gateway(clock, **options), _edge(clock)
    edge.connect()
    assert gateway.hear(*_births(edge)) == ()
    return gateway, edge


# --------------------------------------------------------------- what a reading makes


def test_a_reading_is_one_record_on_the_topic_of_its_point() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    _at(clock, 4.5)
    message = edge.device_data(PORTAL, {"read_rate": 0.987})
    _at(clock, 4.538)
    gateway.hear(message)

    (record,) = gateway.records
    assert record.topic == READ_RATE
    assert (record.qos, record.retain) == (1, True)
    assert record.payload == {
        "uns_path": READ_RATE,
        "value": 0.987,
        "unit": "1",
        "quality": "good",
        "device_ts": 4.5,
        "ingest_ts": 4.538,
        "device_id": PORTAL,
        "edge_node_id": NODE,
        "stale_after_s": MIRROR_STALE_AFTER_S,
        "seq": message.payload.seq,
    }
    VALIDATOR.validate(json.loads(record.wire))


def test_the_edge_node_and_the_gateway_render_one_record() -> None:
    """4.2 lets the mirror go out at either tier, and a subscriber sees no difference."""
    clock = _clock()
    gateway, edge = _born(clock)
    _at(clock, 60.0)
    message = edge.device_data(PORTAL, {"read_rate": 0.5, "unique_epcs": 12})
    gateway.hear(message)
    assert tuple(gateway.records) == edge.mirror_records(message)

    gateway.records.clear()
    gateway.hear(edge.device_death(PORTAL))
    assert tuple(gateway.records) == edge.mirror_tombstones(PORTAL)


def test_node_messages_make_no_record() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.node_data({"sf_dropped_records": 3}))
    assert gateway.updates[-1].message_type is MessageType.NDATA
    assert gateway.records == []


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_a_reading_that_is_not_a_number_goes_out_as_null_and_bad(value: float) -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.device_data(CONVEYOR, {"motor_temp_c": value}))
    (record,) = gateway.records
    assert (record.payload["value"], record.payload["quality"]) == (None, "bad")
    VALIDATOR.validate(json.loads(record.wire))


def test_the_quality_a_metric_carries_is_the_quality_of_its_record() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    message = edge.device_data(CONVEYOR, {"motor_temp_c": 71.4})
    (metric,) = message.payload.metrics
    stale = replace(metric, properties={"Quality": int(Quality.STALE)})
    gateway.hear(replace(message, payload=replace(message.payload, metrics=(stale,))))
    (record,) = gateway.records
    assert (record.payload["value"], record.payload["quality"]) == (71.4, "stale")
    VALIDATOR.validate(json.loads(record.wire))


# --------------------------------------------------------------- births and deaths


def test_a_dead_device_leaves_no_good_value_behind() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(
        edge.device_data(PORTAL, {"read_rate": 0.9, "unique_epcs": 40}),
        edge.device_data(CONVEYOR, {"motor_temp_c": 71.4}),
    )
    _at(clock, 30.0)
    gateway.hear(edge.device_death(PORTAL))

    for topic in (READ_RATE, EPCS):
        held = gateway.retained[topic]
        assert (held["value"], held["quality"], held["seq"]) == (None, "bad", None)
        assert held["device_ts"] == 30.0
        VALIDATOR.validate(held)
    # The device beside it is well.
    assert gateway.retained[MOTOR]["value"] == 71.4


def test_a_dead_node_takes_every_device_that_was_online_with_it() -> None:
    clock = _clock()
    gateway, edge = Gateway(clock), _edge(clock)
    will = edge.connect().message
    gateway.hear(*_births(edge))
    gateway.hear(
        edge.device_data(PORTAL, {"read_rate": 0.9, "unique_epcs": 40}),
        edge.device_data(CONVEYOR, {"motor_temp_c": 71.4}),
        edge.device_death(PORTAL),
    )
    gateway.records.clear()
    _at(clock, 100.0)
    edge.connection_lost()
    gateway.hear(will)

    # The will was written at the CONNECT, so the instant is the gateway's own.
    assert [(record.topic, record.payload["device_ts"]) for record in gateway.records] == [
        (MOTOR, 100.0)
    ]
    assert {held["quality"] for held in gateway.retained.values()} == {"bad"}

    # The same will twice is one death.
    gateway.records.clear()
    gateway.hear(will)
    assert gateway.records == []


def test_the_will_of_an_earlier_session_blanks_nothing() -> None:
    clock = _clock()
    gateway, edge = Gateway(clock), _edge(clock)
    old_will = edge.connect().message
    edge.connection_lost()
    edge.connect()
    gateway.hear(*_births(edge), edge.device_data(PORTAL, {"read_rate": 0.9}))
    gateway.hear(old_will)
    assert gateway.retained[READ_RATE]["value"] == 0.9


def test_a_rebirth_leaves_the_last_reading_standing() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    before = len(gateway.records)
    gateway.hear(*edge.rebirth())
    assert len(gateway.records) == before
    assert gateway.retained[READ_RATE]["value"] == 0.9


def test_a_birth_that_carries_a_value_is_a_reading() -> None:
    clock = _clock()
    gateway, edge = Gateway(clock), _edge(clock)
    edge.connect()
    node, conveyor, _ = _births(edge)
    (metric,) = conveyor.payload.metrics
    carried = replace(
        conveyor, payload=replace(conveyor.payload, metrics=(replace(metric, value=20.5),))
    )
    gateway.hear(node, carried)
    assert gateway.retained[MOTOR]["value"] == 20.5
    assert edge.mirror_records(carried)[0].payload == gateway.retained[MOTOR]


# --------------------------------------------------------------- what the host session is for


def test_a_late_reading_does_not_overwrite_a_newer_one() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    _at(clock, 1.0)
    first = edge.device_data(PORTAL, {"read_rate": 0.1})
    _at(clock, 1.5)
    second = edge.device_data(PORTAL, {"read_rate": 0.2})
    gateway.hear(second)
    assert gateway.records == []
    gateway.hear(first)
    assert [record.payload["value"] for record in gateway.records] == [0.1, 0.2]
    assert gateway.retained[READ_RATE]["device_ts"] == 1.5


def test_a_message_the_host_cannot_place_makes_no_record_and_a_rebirth_request() -> None:
    clock = _clock()
    gateway, edge = Gateway(clock), _edge(clock)
    edge.connect()
    _births(edge)
    (command,) = gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    assert command.message_type is MessageType.NCMD
    assert (gateway.records, gateway.updates) == ([], [])


def test_each_message_the_host_applies_is_one_update_with_the_names_its_birth_gave() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.device_data(PORTAL, {"unique_epcs": 4}))
    assert [(update.message_type, update.device_id) for update in gateway.updates] == [
        (MessageType.NBIRTH, None),
        (MessageType.DBIRTH, CONVEYOR),
        (MessageType.DBIRTH, PORTAL),
        (MessageType.DDATA, PORTAL),
    ]
    last = gateway.updates[-1]
    assert (last.group_id, last.edge_node_id, last.seq) == (GROUP, NODE, 3)
    assert [(metric.name, metric.value, metric.unit) for metric in last.metrics] == [
        ("unique_epcs", 4, "1")
    ]


# --------------------------------------------------------------- a foreign edge node


def test_a_metric_with_no_address_is_counted_and_the_ones_beside_it_are_mirrored() -> None:
    clock = _clock()
    gateway, edge = Gateway(clock), _edge(clock)
    edge.connect()
    node, conveyor, _ = _births(edge)
    (metric,) = conveyor.payload.metrics
    foreign = (
        replace(metric, value=20.5),
        Metric(name="Motor Status/Hours", alias=90, datatype=DataType.Float, value=12.0),
        Metric(name="image", alias=91, datatype=DataType.Bytes, value=b"\x00"),
        Metric(name="serial", alias=92, datatype=DataType.String, value="A-7"),
    )
    gateway.hear(node, replace(conveyor, payload=replace(conveyor.payload, metrics=foreign)))

    assert gateway.mirror.unmirrored == 2
    assert {topic.rsplit("/", 1)[1] for topic in gateway.retained} == {"motor_temp_c", "serial"}
    serial = gateway.retained[f"{PREFIX}/conveyor-02/serial"]
    # A birth that declares no unit gives the record none to carry.
    assert (serial["value"], serial["unit"]) == ("A-7", None)
    VALIDATOR.validate(serial)


# --------------------------------------------------------------- the settings


def test_a_root_is_a_level_in_front_of_the_six() -> None:
    """The topic form and the example of iot-fleet 4.2."""
    path = UnsPath.parse("acme/dc-01/receiving/dock-3/portal-a/ant_vswr")
    assert mirror_topic_for(path) == path.topic
    assert mirror_topic_for(path, "twinflow") == f"twinflow/{path.topic}"

    clock = _clock()
    gateway, edge = _born(clock, root="mirror", stale_after_s=60, qos=0)
    gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    (record,) = gateway.records
    assert record.topic == f"mirror/{READ_RATE}"
    assert record.payload["uns_path"] == READ_RATE
    assert (record.payload["stale_after_s"], record.qos, record.retain) == (60, 0, True)


@pytest.mark.parametrize(
    "options",
    [
        {"root": "two/levels"},
        {"root": "+"},
        {"root": ""},
        {"stale_after_s": 0},
        {"stale_after_s": math.nan},
        {"stale_after_s": True},
        {"qos": 2},
        {"qos": True},
    ],
)
def test_a_setting_the_mirror_cannot_publish_under_is_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        NamespaceMirror(clock=_clock(), **options)


def test_a_client_with_a_topic_filter_reads_an_area_with_no_birth_certificate() -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    bus = InMemoryBus()
    publisher, reader = bus.client(), bus.client()
    publisher.connect("site-gateway")
    reader.connect("shift-display")
    heard: list[Frame] = []
    reader.subscribe("twinflow/dc-01/receiving/#", heard.append)

    gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    for record in gateway.records:
        publisher.publish(Frame(record.topic, record.wire, record.qos, record.retain))

    (frame,) = heard
    assert json.loads(frame.payload)["value"] == 0.9


def _printed_topics(start: str) -> list[str]:
    """The topics section 5 of ARCHITECTURE.md prints inside its fences, with no template."""
    text = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
    section = text.split("\n## 5. ", 1)[1].split("\n## 6. ", 1)[0]
    lines = [line for block in section.split("```")[1::2] for line in block.splitlines()]
    return [line for line in lines if line.startswith(start) and "{" not in line]


def test_architecture_uns_examples_round_trip() -> None:
    """4.2: the page cannot print an address the code does not read back."""
    plain = _printed_topics("twinflow/")
    assert len(plain) >= 7
    for topic in plain:
        path = UnsPath.parse(topic)
        assert SparkplugIds.for_path(path).to_uns_path(path.parameter) == path
        assert mirror_topic_for(path) == topic

    sparkplug = _printed_topics("spBv1.0/")
    assert len(sparkplug) >= 5
    for topic in sparkplug:
        _, group_id, kind, edge_node_id, *device = topic.split("/")
        ids = SparkplugIds(group_id, edge_node_id, device[0] if device else "")
        assert topic_for(ids, MessageType(kind), device_id=device[0] if device else None) == topic


# --------------------------------------------------------------- the schema


@pytest.mark.parametrize(
    "change",
    [
        {"value": None},
        {"quality": None},
        {"seq": 256},
        {"uns_path": "twinflow/dc-01/receiving"},
        {"stale_after_s": 0},
        {"unit": ""},
        {"clean_value": 0.9},
    ],
)
def test_the_schema_refuses_a_record_a_subscriber_could_misread(change: dict[str, Any]) -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    good = gateway.retained[READ_RATE]
    VALIDATOR.validate(good)
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR.validate({**good, **change})


@pytest.mark.parametrize("key", SCHEMA["required"])
def test_every_field_of_the_record_is_required(key: str) -> None:
    clock = _clock()
    gateway, edge = _born(clock)
    gateway.hear(edge.device_data(PORTAL, {"read_rate": 0.9}))
    good = gateway.retained[READ_RATE]
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR.validate({name: value for name, value in good.items() if name != key})
