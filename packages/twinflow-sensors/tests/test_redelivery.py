"""The QoS 1 redelivery fault of the mirror, and the reader that takes each record once.

The rules held here are the ones of MQTT 5.0 a sender and a receiver of QoS 1
follow: a message sent again keeps its packet identifier and sets DUP, it goes
in the order it was first sent, and a receiver takes a repeat of an
identifier it acknowledged as a new message.
"""

from __future__ import annotations

from typing import Any

import pytest

from twinflow.sensors import (
    MAX_INFLIGHT,
    MAX_PACKET_ID,
    MIRROR_QOS,
    REDELIVER_FAULT_ID,
    REDELIVER_MODE_ID,
    FaultInstance,
    MirrorDelivery,
    MirrorReader,
    MirrorRecord,
    RedeliveryPath,
    TransportFaultError,
)

INSTANCE = f"{REDELIVER_FAULT_ID}.0001"


def _fault(
    fraction: Any = 0.5,
    onset_s: float = 0.0,
    clear_s: float | None = None,
    instance_id: str = INSTANCE,
) -> FaultInstance:
    return FaultInstance(
        instance_id,
        REDELIVER_MODE_ID,
        onset_s,
        clear_s,
        params=(("redeliver_fraction", fraction),),
    )


def _record(index: int, *, points: int = 3, qos: int = MIRROR_QOS) -> MirrorRecord:
    return MirrorRecord(
        f"twinflow/dc-01/receiving/line-01/portal-{index % points:02d}/read_rate",
        {"value": index / 1_000, "ingest_ts": float(index), "seq": index % 256},
        qos=qos,
    )


def _retained(copies: list[MirrorDelivery]) -> dict[str, MirrorRecord]:
    return {copy.record.topic: copy.record for copy in copies}


# --------------------------------------------------------------- the path


def test_with_no_fault_every_record_arrives_once_and_a_reconnect_sends_nothing() -> None:
    path = RedeliveryPath()
    copies = [path.send(index, _record(index)) for index in range(10)]
    assert path.inflight == 10
    assert path.reconnect(10.0) == ()
    assert path.inflight == 0
    assert [copy.packet_id for copy in copies] == list(range(1, 11))
    assert not any(copy.dup for copy in copies)
    assert (path.sent, path.delivered, path.redelivered) == (10, 10, 0)
    assert path.ground_truth() == ()


def test_a_reconnect_sends_the_end_of_what_is_in_flight_again_in_order() -> None:
    path = RedeliveryPath([_fault(0.3)])
    first = [path.send(index, _record(index)) for index in range(10)]
    again = path.reconnect(12.0)

    assert [copy.position for copy in again] == [7, 8, 9]
    assert [copy.packet_id for copy in again] == [copy.packet_id for copy in first[7:]]
    assert [copy.record for copy in again] == [copy.record for copy in first[7:]]
    assert all(copy.dup and copy.instance_id == INSTANCE for copy in again)
    assert [(copy.sent_s, copy.arrived_s) for copy in again] == [(7, 12.0), (8, 12.0), (9, 12.0)]
    assert [copy.arrival for copy in again] == [10, 11, 12]
    assert (path.sent, path.delivered, path.redelivered) == (10, 13, 3)


@pytest.mark.parametrize(
    ("fraction", "inflight", "again"),
    [(0.1, 30, 3), (0.28, 25, 7), (0.1, 31, 4), (0.01, 10, 1), (1.0, 64, 64), (0.5, 0, 0)],
)
def test_a_part_of_a_message_counts_as_a_whole_one(
    fraction: float, inflight: int, again: int
) -> None:
    path = RedeliveryPath([_fault(fraction)])
    for index in range(inflight):
        path.send(index, _record(index))
    assert len(path.reconnect(inflight)) == again


def test_no_more_than_max_inflight_is_sent_again() -> None:
    path = RedeliveryPath([_fault(1.0)], max_inflight=5)
    for index in range(20):
        path.send(index, _record(index))
    assert [copy.position for copy in path.reconnect(20.0)] == [15, 16, 17, 18, 19]


def test_a_second_reconnect_may_send_a_message_a_third_time() -> None:
    path = RedeliveryPath([_fault(1.0)])
    for index in range(3):
        path.send(index, _record(index))
    assert path.reconnect(3.0)
    path.send(4.0, _record(3))
    assert [copy.position for copy in path.reconnect(5.0)] == [0, 1, 2, 3]
    assert path.redelivered == 7


def test_the_fault_acts_on_the_reconnects_inside_its_window() -> None:
    path = RedeliveryPath([_fault(1.0, onset_s=10.0, clear_s=20.0)])
    again = {}
    for at_s in (5.0, 10.0, 19.0, 20.0):
        path.send(at_s, _record(int(at_s)))
        again[at_s] = len(path.reconnect(at_s))
    # The message of 10 s is in flight again at 19 s.
    assert again == {5.0: 0, 10.0: 1, 19.0: 2, 20.0: 0}


def test_a_record_at_qos_0_has_no_identifier_and_is_never_sent_again() -> None:
    path = RedeliveryPath([_fault(1.0)])
    copies = [path.send(index, _record(index, qos=index % 2)) for index in range(6)]
    assert [copy.packet_id for copy in copies] == [None, 1, None, 2, None, 3]
    assert [copy.position for copy in path.reconnect(6.0)] == [1, 3, 5]


def test_a_retained_topic_ends_a_reconnect_with_the_record_it_had() -> None:
    path = RedeliveryPath([_fault(0.4)])
    copies = [path.send(index, _record(index)) for index in range(25)]
    before = _retained(copies)
    copies.extend(path.reconnect(25.0))
    assert len(copies) == 35
    assert _retained(copies) == before


def test_the_answer_key_names_each_copy_that_was_sent_again() -> None:
    path = RedeliveryPath([_fault(0.5)])
    for index in range(4):
        path.send(index, _record(index))
    path.reconnect(9.0)
    truth = path.ground_truth()
    assert [entry["position"] for entry in truth] == [2, 3]
    assert truth[0] == {
        "fault_id": "F-NET-REDELIVER",
        "mode_id": "mqtt_redelivery",
        "instance_id": INSTANCE,
        "position": 2,
        "arrival": 4,
        "sent_s": 2,
        "arrived_s": 9.0,
        "packet_id": 3,
        "topic": _record(2).topic,
        "seq": 2,
    }


@pytest.mark.parametrize("fraction", [0.0, -0.1, 1.1, True, "half", None, float("nan")])
def test_a_fraction_that_is_not_one_is_refused(fraction: Any) -> None:
    with pytest.raises(TransportFaultError, match="redeliver_fraction"):
        RedeliveryPath([_fault(fraction)])


@pytest.mark.parametrize("params", [(), (("redeliver_fraction", 0.5), ("reorder_p", 0.1))])
def test_the_fault_takes_its_one_parameter_and_no_other(params: Any) -> None:
    with pytest.raises(TransportFaultError, match="no other"):
        RedeliveryPath([FaultInstance(INSTANCE, REDELIVER_MODE_ID, 0.0, params=params)])


def test_a_fault_of_another_mode_is_refused() -> None:
    fault = FaultInstance("F-NET-REORDER.0001", "out_of_order_delivery", 0.0)
    with pytest.raises(TransportFaultError, match="out_of_order_delivery"):
        RedeliveryPath([fault])


def test_two_faults_do_not_act_at_once_or_share_an_id() -> None:
    other = f"{REDELIVER_FAULT_ID}.0002"
    with pytest.raises(TransportFaultError, match="same time"):
        RedeliveryPath([_fault(clear_s=10.0), _fault(onset_s=9.0, instance_id=other)])
    with pytest.raises(TransportFaultError, match="one instance id"):
        RedeliveryPath([_fault(clear_s=10.0), _fault(onset_s=10.0)])
    assert (
        len(RedeliveryPath([_fault(clear_s=9), _fault(onset_s=9, instance_id=other)]).faults) == 2
    )


@pytest.mark.parametrize("max_inflight", [0, -1, 1.5, True, MAX_PACKET_ID + 1])
def test_a_max_inflight_mqtt_cannot_number_is_refused(max_inflight: Any) -> None:
    with pytest.raises(TransportFaultError, match="max_inflight"):
        RedeliveryPath(max_inflight=max_inflight)


def test_the_calls_come_in_time_order_and_at_finite_instants() -> None:
    path = RedeliveryPath()
    path.send(5.0, _record(0))
    with pytest.raises(TransportFaultError, match="time order"):
        path.send(4.0, _record(1))
    with pytest.raises(TransportFaultError, match="time order"):
        path.reconnect(4.0)
    with pytest.raises(TransportFaultError, match="finite"):
        path.reconnect(float("inf"))
    assert (path.sent, path.inflight) == (1, 1)


# --------------------------------------------------------------- the reader


def test_a_reader_takes_a_record_once_and_counts_the_repeats() -> None:
    path, reader = RedeliveryPath([_fault(0.5)]), MirrorReader()
    copies = [path.send(index, _record(index)) for index in range(8)]
    copies.extend(path.reconnect(8.0))
    taken = [
        copy.position
        for copy in copies
        if reader.take(copy.record.topic, copy.record.wire, dup=copy.dup)
    ]
    assert taken == list(range(8))
    counts = reader.counts
    assert (counts.taken, counts.repeats, counts.flagged) == (8, 4, 4)


def test_a_record_flagged_dup_that_is_new_is_taken() -> None:
    """DUP says the sender tried before. The first try may be the one that was lost."""
    reader = MirrorReader()
    record = _record(0)
    assert reader.take(record.topic, record.wire, dup=True)
    assert reader.counts.repeats == 0


def test_a_packet_identifier_comes_round_again_and_names_a_new_record() -> None:
    """The reason a reader does not key on the identifier."""
    path, reader = RedeliveryPath(), MirrorReader()
    ids: list[int | None] = []
    for index in range(MAX_PACKET_ID + 2):
        copy = path.send(index, _record(index))
        ids.append(copy.packet_id)
        assert reader.take(copy.record.topic, copy.record.wire, dup=copy.dup)
    assert ids[:2] == ids[-2:] == [1, 2]
    assert 0 not in ids
    assert ids[MAX_PACKET_ID - 1] == MAX_PACKET_ID


def test_two_points_with_one_payload_are_two_records() -> None:
    reader = MirrorReader()
    assert reader.take("a/b", b"{}")
    assert reader.take("a/c", b"{}")


def test_a_window_smaller_than_what_is_in_flight_takes_a_repeat() -> None:
    path, reader = RedeliveryPath([_fault(1.0)], max_inflight=8), MirrorReader(window=7)
    copies = [path.send(index, _record(index)) for index in range(8)]
    copies.extend(path.reconnect(8.0))
    taken = [copy for copy in copies if reader.take(copy.record.topic, copy.record.wire)]
    assert len(taken) > 8


@pytest.mark.parametrize("window", [0, -1, 1.5, True])
def test_a_window_that_remembers_nothing_is_refused(window: Any) -> None:
    with pytest.raises(ValueError, match="remembers"):
        MirrorReader(window=window)


def test_the_default_window_covers_the_default_inflight() -> None:
    path, reader = RedeliveryPath([_fault(1.0)]), MirrorReader()
    copies = [path.send(index, _record(index)) for index in range(3 * MAX_INFLIGHT)]
    copies.extend(path.reconnect(1_000.0))
    assert sum(reader.take(copy.record.topic, copy.record.wire) for copy in copies) == path.sent
