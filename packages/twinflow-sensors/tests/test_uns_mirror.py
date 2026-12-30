"""The mirror a site gateway publishes from the host session, and the reader of it."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import (
    DataType,
    EdgeNodeSession,
    HostAppSession,
    MetricSpec,
    MirrorCounts,
    MirrorError,
    MirrorOutcome,
    MirrorPublisher,
    MirrorReader,
    MirrorRecord,
    decode_mirror,
    encode_mirror,
)

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
PORTAL = "portal-03"
CONVEYOR = "conveyor-02"
EPOCH_MS = 1_767_225_600_000
EPOCH_S = EPOCH_MS / 1000
PREFIX = f"twinflow/dc-01/receiving/{NODE}"
RATE = f"{PREFIX}/{PORTAL}/read_rate"
EPCS = f"{PREFIX}/{PORTAL}/unique_epcs"
TEMP = f"{PREFIX}/{CONVEYOR}/motor_temp_c"

DEVICES = {
    PORTAL: (
        MetricSpec(name="read_rate", datatype=DataType.Double, unit="1"),
        MetricSpec(name="unique_epcs", datatype=DataType.UInt32, unit="1"),
    ),
    CONVEYOR: (MetricSpec(name="motor_temp_c", datatype=DataType.Double, unit="Cel"),),
}


class Site:
    """An edge node, a host, and a gateway on one clock."""

    def __init__(self, devices: dict[str, Any] | None = None, **options: Any) -> None:
        self.clock = SimClock(tick_hz=1_000)
        self.edge = EdgeNodeSession(
            group_id=GROUP,
            edge_node_id=NODE,
            clock=self.clock,
            devices=DEVICES if devices is None else devices,
            epoch_ms=EPOCH_MS,
        )
        self.host = HostAppSession(host_id="site-01", clock=self.clock, epoch_ms=EPOCH_MS)
        self.host.connect()
        self.host.subscribe()
        self.host.birth()
        self.gateway = MirrorPublisher(self.host, **options)
        self.will = self.edge.connect()

    def later(self, ms: int) -> None:
        self.clock.advance_to(SimInstant(int(self.clock.now()) + ms))

    def born(self) -> list[MirrorRecord]:
        records = list(self.gateway.take(self.edge.node_birth()).records)
        for device_id in sorted(DEVICES):
            records.extend(self.gateway.take(self.edge.device_birth(device_id)).records)
        return records

    def data(self, device_id: str, **changed: Any) -> tuple[MirrorRecord, ...]:
        return self.gateway.take(self.edge.device_data(device_id, changed)).records


@pytest.fixture
def site() -> Site:
    held = Site(stale_after_s=300.0)
    held.born()
    held.later(1_000)
    return held


# The gateway.


def test_a_reading_becomes_one_retained_record_on_its_own_topic(site: Site) -> None:
    (record,) = site.data(PORTAL, read_rate=0.98)
    assert (record.topic, record.qos, record.retain) == (RATE, 1, True)
    assert record.payload == {
        "uns_path": RATE,
        "value": 0.98,
        "unit": "1",
        "quality": "good",
        "device_ts": EPOCH_S + 1,
        "ingest_ts": EPOCH_S + 1,
        "device_id": PORTAL,
        "edge_node_id": NODE,
        "stale_after_s": 300.0,
        "seq": 1,
    }


def test_a_record_leaves_the_limit_out_when_the_gateway_has_none() -> None:
    held = Site()
    held.born()
    held.later(1)
    (record,) = held.data(PORTAL, read_rate=0.5)
    assert "stale_after_s" not in record.payload


def test_the_unit_of_a_data_message_is_the_one_the_birth_gave(site: Site) -> None:
    (record,) = site.data(CONVEYOR, motor_temp_c=41.5)
    assert record.payload["unit"] == "Cel"


def test_a_message_that_changes_nothing_makes_no_record(site: Site) -> None:
    assert len(site.data(PORTAL, read_rate=0.98)) == 1
    assert site.data(PORTAL, read_rate=0.98) == ()
    site.later(1)
    assert len(site.data(PORTAL, read_rate=0.98)) == 1


def test_seq_counts_the_records_of_one_topic(site: Site) -> None:
    seen = []
    for step in range(300):
        site.later(1)
        (record,) = site.data(PORTAL, unique_epcs=step)
        seen.append(record.payload["seq"])
    # Past 255, where the Sparkplug number starts again.
    assert seen == list(range(1, 301))


def test_the_death_of_a_device_takes_its_values_and_no_other(site: Site) -> None:
    site.data(PORTAL, read_rate=0.98)
    site.data(CONVEYOR, motor_temp_c=40.0)
    site.later(500)
    records = site.gateway.take(site.edge.device_death(PORTAL)).records
    assert [record.topic for record in records] == [RATE, EPCS]
    for record in records:
        assert (record.payload["value"], record.payload["quality"]) == (None, "bad")
        assert record.payload["device_ts"] == EPOCH_S + 1.5
        assert record.retain is True


def test_the_death_of_an_edge_node_takes_the_values_of_every_device(site: Site) -> None:
    site.later(500)
    records = site.gateway.take(site.will.message).records
    assert [record.topic for record in records] == [TEMP, RATE, EPCS]
    assert {record.payload["quality"] for record in records} == {"bad"}
    assert site.gateway.take(site.will.message).records == ()


def test_a_rebirth_marks_a_device_bad_until_it_reports_again(site: Site) -> None:
    site.data(PORTAL, read_rate=0.98, unique_epcs=75)
    site.data(CONVEYOR, motor_temp_c=40.0)
    site.later(10)
    node_birth, *device_births = site.edge.rebirth()
    gone = site.gateway.take(node_birth).records
    assert [record.payload["quality"] for record in gone] == ["bad"] * 3
    assert gone[0].payload["unit"] == "Cel"
    # A DBIRTH of the session carries no value, so it changes nothing here.
    assert [site.gateway.take(birth).records for birth in device_births] == [(), ()]
    (rate,) = site.data(PORTAL, read_rate=0.97)
    assert (rate.payload["value"], rate.payload["quality"]) == (0.97, "good")


def test_a_disconnected_host_leaves_every_value_stale(site: Site) -> None:
    site.data(PORTAL, read_rate=0.98)
    site.host.disconnect()
    records = {record.topic: record for record in site.gateway.refresh()}
    assert (records[RATE].payload["value"], records[RATE].payload["quality"]) == (0.98, "stale")
    assert site.gateway.refresh() == ()


def test_a_value_that_is_not_a_number_is_published_as_null(site: Site) -> None:
    (record,) = site.data(CONVEYOR, motor_temp_c=math.nan)
    assert (record.payload["value"], record.payload["quality"]) == (None, "bad")
    json.loads(encode_mirror(record))


def test_held_messages_released_together_make_one_record_of_the_last(site: Site) -> None:
    first = site.edge.device_data(CONVEYOR, {"motor_temp_c": 40.0})
    site.later(1)
    second = site.edge.device_data(PORTAL, {"read_rate": 0.91})
    site.later(1)
    third = site.edge.device_data(PORTAL, {"read_rate": 0.92})
    assert site.gateway.take(second).records == ()
    assert site.gateway.take(third).records == ()
    records = site.gateway.take(first).records
    assert [(record.topic, record.payload["value"]) for record in records] == [
        (TEMP, 40.0),
        (RATE, 0.92),
    ]


def test_the_commands_of_the_host_come_back(site: Site) -> None:
    fresh = Site()
    step = fresh.gateway.take(site.edge.device_data(PORTAL, {"read_rate": 0.9}))
    assert step.records == ()
    assert [command.message_type.value for command in step.commands] == ["NCMD"]


def test_a_metric_with_no_six_level_path_is_named_and_not_published() -> None:
    held = Site({PORTAL: (MetricSpec(name="Read Rate", datatype=DataType.Double, unit="1"),)})
    held.gateway.take(held.edge.node_birth())
    assert held.gateway.take(held.edge.device_birth(PORTAL)).records == ()
    assert held.gateway.unmirrored == (f"{GROUP}/{NODE}/{PORTAL}/Read Rate",)
    assert held.gateway.topics == ()


@pytest.mark.parametrize("qos", [2, True, -1], ids=["two", "bool", "negative"])
def test_a_gateway_refuses_another_qos(qos: Any) -> None:
    with pytest.raises(MirrorError, match="QoS 0 or 1"):
        Site(qos=qos)


@pytest.mark.parametrize("limit", [0.0, -1.0, math.inf, True], ids=["zero", "neg", "inf", "bool"])
def test_a_gateway_refuses_a_limit_that_is_not_a_time(limit: Any) -> None:
    with pytest.raises(MirrorError, match="goes stale"):
        Site(stale_after_s=limit)


# The bytes.


def test_a_record_round_trips_through_its_bytes(site: Site) -> None:
    (record,) = site.data(PORTAL, read_rate=0.98)
    assert decode_mirror(record.topic, encode_mirror(record)) == record


@pytest.mark.parametrize("payload", [b"\xff", b"{", b"[1]"], ids=["not-utf8", "cut", "list"])
def test_bytes_that_are_not_a_record_are_refused(payload: bytes) -> None:
    with pytest.raises(MirrorError, match="payload on"):
        decode_mirror(RATE, payload)


# The reader.


def record(seq: Any, ingest_ts: float = 100.0, **changed: Any) -> MirrorRecord:
    payload = {"uns_path": RATE, "value": seq, "ingest_ts": ingest_ts, "seq": seq}
    return MirrorRecord(topic=RATE, payload={**payload, **changed})


def test_a_reader_takes_a_repeat_once() -> None:
    reader = MirrorReader()
    outcomes = [reader.take(1.0, record(seq)).outcome for seq in (0, 1, 2, 1, 2)]
    assert outcomes == [MirrorOutcome.FRESH] * 3 + [MirrorOutcome.DUPLICATE] * 2
    assert reader.counts == MirrorCounts(fresh=3, late=0, duplicate=2)
    assert reader.current(RATE)["value"] == 2.0


def test_a_late_record_is_counted_and_does_not_replace_a_newer_one() -> None:
    reader = MirrorReader()
    reader.take(1.0, record(3))
    assert reader.take(2.0, record(1)).outcome is MirrorOutcome.LATE
    assert reader.take(3.0, record(1)).outcome is MirrorOutcome.DUPLICATE
    assert reader.current(RATE)["value"] == 3.0


def test_a_gateway_that_starts_again_is_heard() -> None:
    reader = MirrorReader()
    reader.take(1.0, record(900, 100.0))
    assert reader.take(2.0, record(0, 200.0)).outcome is MirrorOutcome.FRESH


def test_a_repeat_older_than_the_reader_remembers_is_late() -> None:
    reader = MirrorReader(remember=2)
    for seq in range(4):
        reader.take(1.0, record(seq))
    assert reader.take(2.0, record(2)).outcome is MirrorOutcome.DUPLICATE
    assert reader.take(2.0, record(0)).outcome is MirrorOutcome.LATE


def test_a_record_past_its_limit_is_stale_by_the_clock_of_the_gateway() -> None:
    reader = MirrorReader()
    reader.take(1.0, record(0, 100.0, stale_after_s=30.0, device_ts=5.0))
    assert reader.stale(130.0) == ()
    assert reader.stale(130.5) == (RATE,)


@pytest.mark.parametrize(
    "changed",
    [{"uns_path": TEMP}, {"ingest_ts": "now"}, {"stale_after_s": 0}],
    ids=["path", "text-time", "zero-limit"],
)
def test_a_record_that_does_not_name_itself_changes_nothing(changed: dict[str, Any]) -> None:
    reader = MirrorReader()
    with pytest.raises(MirrorError):
        reader.take(1.0, record(0, **changed))
    assert (reader.topics, reader.counts.arrivals) == ((), 0)


@pytest.mark.parametrize("seq", [None, -1, True, 1.0], ids=["none", "negative", "bool", "float"])
def test_a_record_with_no_count_is_refused(seq: Any) -> None:
    with pytest.raises(MirrorError, match="has the seq"):
        MirrorReader().take(1.0, record(seq))


def test_a_reader_takes_its_records_in_time_order() -> None:
    reader = MirrorReader()
    reader.take(2.0, record(0))
    with pytest.raises(MirrorError, match="time order"):
        reader.take(1.0, record(1))
    with pytest.raises(MirrorError, match="remembers 1 record"):
        MirrorReader(remember=0)
    with pytest.raises(KeyError):
        reader.current(TEMP)
