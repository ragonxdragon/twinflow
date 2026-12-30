"""The QoS 1 path to a subscriber of the mirror, its redelivery fault, and the duplicate counter.

The second half runs scenario S-IOT-15 of docs/design/iot-fleet.md: one fleet
and one seed with the mirror at QoS 0 and at QoS 1. The figures of the
package README come from it.
"""

from __future__ import annotations

import math
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    MAX_PACKET_ID,
    REDELIVER_FAULT_ID,
    REDELIVER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DuplicateAlarm,
    DuplicateMonitor,
    FaultInstance,
    HostAppSession,
    MirrorArrival,
    MirrorDelivery,
    MirrorOutcome,
    MirrorPublisher,
    MirrorReader,
    MirrorRecord,
    RedeliveryError,
    RedeliveryPath,
    SampleContext,
    SparkplugIds,
    decode_mirror,
    encode_mirror,
    label_leaks,
    load_sensor_catalog,
)

SHIPPED = Path(__file__).resolve().parents[3] / "catalog" / "sensors"
SEED = 11
TOPIC = "twinflow/dc-01/conveyance/line-01/m01-vib/vibration_rms_mm_s"


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def fault(onset_s: float = 5.0, fraction: float = 1.0, serial: int = 1) -> FaultInstance:
    return FaultInstance(
        f"{REDELIVER_FAULT_ID}.{serial:04d}",
        REDELIVER_MODE_ID,
        onset_s,
        params=(("redeliver_fraction", fraction),),
    )


def record(seq: int, qos: int = 1) -> MirrorRecord:
    payload = {"uns_path": TOPIC, "value": 1.0, "ingest_ts": 100.0 + seq, "seq": seq}
    return MirrorRecord(topic=TOPIC, payload=payload, qos=qos)


def sent(path: RedeliveryPath, count: int, qos: int = 1) -> list[MirrorDelivery]:
    return [one for step in range(count) for one in path.send(float(step), record(step, qos))]


# The path.


def test_a_path_with_no_fault_delivers_each_record_once_and_draws_nothing() -> None:
    deliveries = sent(RedeliveryPath(in_flight=4), 10)
    assert [one.position for one in deliveries] == list(range(10))
    assert [one.packet_id for one in deliveries] == list(range(1, 11))
    assert not any(one.dup for one in deliveries)


def test_a_reconnect_repeats_the_records_in_flight_with_their_packet_ids_and_dup() -> None:
    path = RedeliveryPath([fault(5.0)], _streams, in_flight=3)
    deliveries = sent(path, 7)
    assert [(one.position, one.packet_id, one.dup) for one in deliveries] == [
        (0, 1, False),
        (1, 2, False),
        (2, 3, False),
        (3, 4, False),
        (4, 5, False),
        (2, 3, True),
        (3, 4, True),
        (4, 5, True),
        (5, 6, False),
        (6, 7, False),
    ]
    assert [one.arrival for one in deliveries] == list(range(10))
    assert deliveries[5].record is deliveries[2].record
    assert (path.sent, path.delivered, path.redelivered) == (7, 10, 3)


def test_a_reconnect_after_the_last_record_is_found_by_advance() -> None:
    path = RedeliveryPath([fault(50.0)], _streams, in_flight=2)
    sent(path, 3)
    assert path.advance(49.0) == ()
    assert [(one.position, one.at_s) for one in path.advance(60.0)] == [(1, 50.0), (2, 50.0)]
    assert path.advance(70.0) == ()


def test_a_record_of_qos_0_is_never_sent_again() -> None:
    path = RedeliveryPath([fault(5.0)], _streams, in_flight=10)
    deliveries = sent(path, 8, qos=0)
    assert {one.packet_id for one in deliveries} == {None}
    assert (path.redelivered, path.ground_truth()) == (0, ())


def test_the_answer_key_names_each_repeat_and_the_wire_names_none() -> None:
    held = fault(30.0, 0.5)
    path = RedeliveryPath([held], _streams, in_flight=20)
    deliveries = sent(path, 32)
    repeats = [one for one in deliveries if one.dup]
    key = path.ground_truth()
    assert 0 < len(repeats) < 20
    assert [(row["arrival"], row["seq"], row["packet_id"]) for row in key] == [
        (one.arrival, one.record.payload["seq"], one.packet_id) for one in repeats
    ]
    assert {row["instance_id"] for row in key} == {held.instance_id}
    wire = [(one.record, one.packet_id, one.dup) for one in deliveries]
    assert label_leaks(wire, labels=(held.instance_id, REDELIVER_FAULT_ID)) == ()


def test_the_share_repeated_is_the_fraction() -> None:
    """10,000 records at 0.6 have a standard deviation of 49, and this holds four of them."""
    path = RedeliveryPath([fault(1.0, 0.6)], _streams, in_flight=10_000)
    for seq in range(10_000):
        path.send(0.0, record(seq))
    assert abs(len(path.advance(1.0)) - 6_000) <= 196


def test_a_second_reconnect_leaves_the_draws_of_the_first() -> None:
    def positions(faults: list[FaultInstance]) -> list[int]:
        path = RedeliveryPath(faults, _streams, in_flight=20)
        sent(path, 60)
        return [
            row["position"]
            for row in path.ground_truth()
            if row["instance_id"] == faults[0].instance_id
        ]

    alone = positions([fault(30.0, 0.5)])
    assert alone
    assert positions([fault(30.0, 0.5), fault(10.0, 0.5, serial=2)]) == alone


def test_a_packet_id_starts_again_at_one_and_is_never_zero() -> None:
    path = RedeliveryPath(in_flight=1)
    ids = [path.send(0.0, record(0))[0].packet_id for _ in range(MAX_PACKET_ID + 1)]
    assert (ids[0], ids[-2], ids[-1]) == (1, 65_535, 1)


def _with(**changed: Any) -> FaultInstance:
    given: dict[str, Any] = {
        "instance_id": "F-NET-REDELIVER.0001",
        "mode_id": REDELIVER_MODE_ID,
        "onset_s": 1.0,
        "params": (("redeliver_fraction", 0.5),),
    }
    return FaultInstance(**{**given, **changed})


@pytest.mark.parametrize(
    ("faults", "said"),
    [
        ([_with(mode_id="link_flap")], "takes 'mqtt_redelivery'"),
        ([_with(clear_s=9.0)], "has no clear_s"),
        ([_with(params=())], "redeliver_fraction and no other"),
        ([_with(params=(("redeliver_fraction", 0.0),))], "above 0 and at most 1"),
        ([_with(params=(("redeliver_fraction", True),))], "above 0 and at most 1"),
        ([_with(), _with(onset_s=2.0)], "one instance id"),
        ([_with(), _with(instance_id="F-NET-REDELIVER.0002")], "same reconnect"),
    ],
    ids=["mode", "clear", "missing", "zero", "bool", "same-id", "same-instant"],
)
def test_a_fault_the_path_cannot_run_is_refused(faults: list[FaultInstance], said: str) -> None:
    with pytest.raises(RedeliveryError, match=said):
        RedeliveryPath(faults, _streams, in_flight=1)


def test_a_path_refuses_what_it_cannot_carry() -> None:
    with pytest.raises(RedeliveryError, match="no streams"):
        RedeliveryPath([fault()], in_flight=1)
    for in_flight in (0, MAX_PACKET_ID + 1):
        with pytest.raises(RedeliveryError, match="in flight"):
            RedeliveryPath(in_flight=in_flight)
    path = RedeliveryPath(in_flight=1)
    with pytest.raises(RedeliveryError, match="QoS 0 and 1"):
        path.send(0.0, record(0, qos=2))
    path.send(2.0, record(0))
    with pytest.raises(RedeliveryError, match="time order"):
        path.send(1.0, record(1))
    with pytest.raises(RedeliveryError, match="finite"):
        path.advance(math.nan)


def test_a_reader_goes_by_the_record_and_not_by_the_flag_or_the_packet_id() -> None:
    """VG-VAR-09's rule for a receiver: a repeated packet identifier is a new message."""
    reader = MirrorReader()
    path = RedeliveryPath([fault(3.0)], _streams, in_flight=1)
    (first,) = path.send(0.0, record(0))
    (repeat,) = path.advance(3.0)
    assert (repeat.dup, repeat.packet_id) == (True, first.packet_id)
    # The first try was lost: the repeat is news, though its DUP flag is set.
    assert reader.take(3.0, repeat.record).outcome is MirrorOutcome.FRESH
    # Another record under a packet id already used is news as well.
    other = RedeliveryPath(in_flight=1).send(4.0, record(1))[0]
    assert other.packet_id == first.packet_id
    assert reader.take(4.0, other.record).outcome is MirrorOutcome.FRESH
    assert reader.take(5.0, first.record).outcome is MirrorOutcome.DUPLICATE


# The monitor.


def arrivals(flags: str) -> list[MirrorArrival]:
    return [
        MirrorArrival(
            place,
            float(place),
            TOPIC,
            0.0,
            place,
            MirrorOutcome.DUPLICATE if flag == "d" else MirrorOutcome.FRESH,
        )
        for place, flag in enumerate(flags)
    ]


def test_the_counter_alarms_once_until_the_share_falls() -> None:
    monitor = DuplicateMonitor(window=4, alarm_rate=0.5)
    raised = [monitor.observe(one) for one in arrivals("ffddddffffdd")]
    assert [place for place, alarm in enumerate(raised) if alarm is not None] == [3, 11]
    assert raised[3] == DuplicateAlarm(3.0, 0.5, 4, 0.0)
    assert (monitor.arrivals, monitor.duplicates) == (12, 6)


def test_a_counter_refuses_settings_that_mean_nothing() -> None:
    with pytest.raises(RedeliveryError, match="window of 1"):
        DuplicateMonitor(window=0, alarm_rate=0.5)
    with pytest.raises(RedeliveryError, match="share above 0"):
        DuplicateMonitor(window=1, alarm_rate=0.0)
    monitor = DuplicateMonitor(window=1, alarm_rate=0.5)
    late, early = arrivals("ff")[::-1]
    monitor.observe(late)
    with pytest.raises(RedeliveryError, match="time order"):
        monitor.observe(early)


# S-IOT-15: one fleet and one seed, with the mirror at QoS 0 and at QoS 1.

QUARTER = 900.0
STEPS = 96
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
EPOCH_MS = 1_767_225_600_000
#: Two reconnects, at noon and at 18:00.
RECONNECTS = (43_200.0, 64_800.0)
IN_FLIGHT = 20
FRACTION = 0.6
WINDOW = 20
ALARM_RATE = 0.2


class Day:
    """A day of six vibration sensors through the host, the gateway, the path, and a reader."""

    def __init__(self, qos: int, *, faulty: bool = True) -> None:
        catalog = load_sensor_catalog(SHIPPED)
        clock = SimClock(tick_hz=1_000)
        devices = [
            CatalogDevice(
                catalog.entry("vibration_velocity_iso"),
                SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
                _streams,
            )
            for motor in range(1, 7)
        ]
        node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
        host = HostAppSession(host_id="site-01", clock=clock, epoch_ms=EPOCH_MS)
        host.connect()
        host.subscribe()
        host.birth()
        gateway = MirrorPublisher(host, qos=qos)
        faults = [fault(at_s, FRACTION, serial) for serial, at_s in enumerate(RECONNECTS, 1)]
        self.path = RedeliveryPath(faults if faulty else (), _streams, in_flight=IN_FLIGHT)
        self.reader = MirrorReader()
        self.monitor = DuplicateMonitor(window=WINDOW, alarm_rate=ALARM_RATE)
        self.alarms: list[DuplicateAlarm] = []
        #: The bytes of each record the reader had not seen before, in order.
        self.news: list[bytes] = []
        self.duplicates: list[int] = []

        node.session.connect()
        for birth in node.births():
            self._mirror(0.0, gateway.take(birth).records)
        for step in range(1, STEPS + 1):
            at_s = step * QUARTER
            clock.advance_to(SimInstant(int(at_s * 1_000)))
            taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
            for message in taken.messages:
                self._mirror(at_s, gateway.take(message).records)

    def _mirror(self, at_s: float, records: tuple[MirrorRecord, ...]) -> None:
        for one in records:
            for delivery in self.path.send(at_s, one):
                wire = encode_mirror(delivery.record)
                heard = decode_mirror(delivery.record.topic, wire)
                arrival = self.reader.take(delivery.at_s, heard)
                if arrival.outcome is MirrorOutcome.DUPLICATE:
                    self.duplicates.append(delivery.arrival)
                else:
                    self.news.append(wire)
                alarm = self.monitor.observe(arrival)
                if alarm is not None:
                    self.alarms.append(alarm)

    def held(self) -> dict[str, dict[str, Any]]:
        return {topic: self.reader.current(topic) for topic in self.reader.topics}


@cache
def day(qos: int, faulty: bool = True) -> Day:
    return Day(qos, faulty=faulty)


def test_both_levels_tell_the_reader_the_same_things_in_the_same_order() -> None:
    assert day(0).news == day(1).news
    assert day(0).held() == day(1).held()
    assert len(day(1).held()) == 6


def test_the_duplicates_of_the_reader_are_the_repeats_of_the_answer_key() -> None:
    held = day(1)
    assert held.duplicates == [row["arrival"] for row in held.path.ground_truth()]
    assert held.reader.counts.duplicate == held.path.redelivered > 0
    assert held.reader.counts.late == 0


def test_qos_0_has_nothing_to_repeat() -> None:
    assert (day(0).path.redelivered, day(0).reader.counts.duplicate) == (0, 0)


def test_the_counter_finds_each_reconnect_and_no_clean_day() -> None:
    assert [alarm.at_s for alarm in day(1).alarms] == list(RECONNECTS)
    assert day(0).alarms == []
    assert day(1, faulty=False).alarms == []


def test_the_figures_the_readme_states() -> None:
    held = day(1)
    assert (held.path.sent, held.path.redelivered, held.path.delivered) == (582, 17, 599)
    per_fault = [row["at_s"] for row in held.path.ground_truth()]
    assert [per_fault.count(at_s) for at_s in RECONNECTS] == [10, 7]
    assert [alarm.rate for alarm in held.alarms] == [0.2, 0.2]
