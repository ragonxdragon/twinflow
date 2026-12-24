"""The delivery path of an edge node and its out-of-order delivery fault.

WP-P3-04, docs/design/iot-fleet.md 5.12 and variability-and-faults.md C.4,
fault class F-NET-REORDER. The first half scripts the draws to pin the
mechanics down. The second half draws from the named stream and checks the
answer key against the arrival order, and then runs an edge node of catalog
devices through the path to a host application.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    REORDER_FAULT_ID,
    REORDER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DeliveredMessage,
    FaultInstance,
    HostAppSession,
    Message,
    MessageType,
    Payload,
    ReorderPath,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    TransportFaultError,
    fault_stream,
    label_leaks,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0
SEED = 11

GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
VIBRATION = "vibration_velocity_iso"
INSTANCE = "F-NET-REORDER.0001"
STREAM = "fault.F-NET-REORDER.0001.progression"


class Streams:
    """The generator of a named stream of one seed, with the names asked for."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed
        self.asked: list[str] = []

    def __call__(self, stream: str) -> Any:
        self.asked.append(stream)
        return generator_for(stream, base_seed=self._seed)


class Scripted:
    """A generator that returns the draws it is given, and counts the ones taken."""

    def __init__(self, *draws: float) -> None:
        self._draws = list(draws)
        self.taken = 0

    def random(self) -> float:
        self.taken += 1
        return float(self._draws.pop(0))

    def integers(self, low: int, high: int) -> int:
        self.taken += 1
        value = int(self._draws.pop(0))
        assert low <= value < high
        return value


def reorder(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = INSTANCE,
    reorder_p: Any = 0.5,
    max_displacement: Any = 3,
) -> FaultInstance:
    return FaultInstance(
        instance_id,
        REORDER_MODE_ID,
        onset_s,
        clear_s,
        (("max_displacement", max_displacement), ("reorder_p", reorder_p)),
    )


def message(seq: int) -> Message:
    topic = f"spBv1.0/{GROUP}/DDATA/{NODE}/m01-vib"
    return Message(topic, MessageType.DDATA, Payload(EPOCH_MS + seq, (), seq), 0, False)


def scripted_path(
    *draws: float, fault: FaultInstance | None = None
) -> tuple[ReorderPath, Scripted]:
    rng = Scripted(*draws)
    return ReorderPath([fault or reorder()], lambda _stream: rng), rng


def positions(deliveries: tuple[DeliveredMessage, ...]) -> list[int]:
    return [delivery.position for delivery in deliveries]


# A path with no fault.


def test_a_path_with_no_fault_delivers_each_message_as_it_is_sent():
    path = ReorderPath()
    sent = [message(seq) for seq in range(4)]

    arrived = [path.send(float(seq), one) for seq, one in enumerate(sent)]

    assert all(len(step) == 1 for step in arrived)
    deliveries = [step[0] for step in arrived]
    assert positions(tuple(deliveries)) == [0, 1, 2, 3]
    assert [delivery.arrival for delivery in deliveries] == [0, 1, 2, 3]
    assert all(delivery.message is one for delivery, one in zip(deliveries, sent, strict=True))
    assert all(delivery.instance_id is None and not delivery.late for delivery in deliveries)
    assert (path.sent, path.delivered, path.reordered, path.held) == (4, 4, 0, 0)
    assert path.flush() == ()
    assert path.ground_truth() == ()


# What a fault instance is.


def test_a_path_with_a_fault_needs_streams_to_draw_from():
    with pytest.raises(TransportFaultError, match="no streams"):
        ReorderPath([reorder()])


def test_a_fault_of_another_mode_is_refused():
    fault = FaultInstance("F-NET-REDELIVER.0001", "mqtt_redelivery", 0.0)
    with pytest.raises(TransportFaultError, match="out_of_order_delivery"):
        ReorderPath([fault], Streams())


def test_an_instance_names_both_parameters_and_no_other():
    missing = FaultInstance(INSTANCE, REORDER_MODE_ID, 0.0, None, (("reorder_p", 0.5),))
    extra = FaultInstance(
        INSTANCE,
        REORDER_MODE_ID,
        0.0,
        None,
        (("delay_s", 4.0), ("max_displacement", 2), ("reorder_p", 0.5)),
    )

    with pytest.raises(TransportFaultError, match=r"missing \['max_displacement'\]"):
        ReorderPath([missing], Streams())
    with pytest.raises(TransportFaultError, match=r"not known \['delay_s'\]"):
        ReorderPath([extra], Streams())


@pytest.mark.parametrize("value", [0.0, -0.1, 1.5, True, "0.5", float("nan")])
def test_a_reorder_probability_is_above_zero_and_at_most_one(value):
    with pytest.raises(TransportFaultError, match="reorder_p"):
        ReorderPath([reorder(reorder_p=value)], Streams())


@pytest.mark.parametrize("value", [0, -1, 2.0, True, "3"])
def test_a_largest_displacement_is_a_whole_number_of_one_or_more(value):
    with pytest.raises(TransportFaultError, match="max_displacement"):
        ReorderPath([reorder(max_displacement=value)], Streams())


def test_two_instances_that_act_at_the_same_time_are_refused():
    first = reorder(0.0, 100.0)
    open_ended = reorder(0.0)
    second = reorder(99.0, 200.0, instance_id="F-NET-REORDER.0002")
    later = reorder(500.0, 600.0, instance_id="F-NET-REORDER.0002")

    with pytest.raises(TransportFaultError, match="at the same time"):
        ReorderPath([first, second], Streams())
    with pytest.raises(TransportFaultError, match="at the same time"):
        ReorderPath([later, open_ended], Streams())


def test_two_instances_of_one_id_are_refused():
    with pytest.raises(TransportFaultError, match="instance id"):
        ReorderPath([reorder(0.0, 100.0), reorder(200.0, 300.0)], Streams())


def test_an_instance_may_start_at_the_instant_another_clears():
    second = reorder(100.0, 200.0, instance_id="F-NET-REORDER.0002")

    path = ReorderPath([second, reorder(0.0, 100.0)], Streams())

    assert [fault.instance_id for fault in path.faults] == [INSTANCE, "F-NET-REORDER.0002"]


# The mechanics, with the draws scripted.


def test_a_held_message_arrives_straight_after_the_send_its_displacement_names():
    # Message 1 is held with a displacement of 2, and the others are not held.
    path, rng = scripted_path(0.9, 0.1, 2, 0.9, 0.9)

    arrived = [positions(path.send(float(seq), message(seq))) for seq in range(4)]

    assert arrived == [[0], [], [2], [3, 1]]
    assert rng.taken == 5
    assert (path.sent, path.delivered, path.reordered, path.held) == (4, 4, 1, 0)


def test_a_late_delivery_names_its_instance_and_carries_the_message_that_was_sent():
    path, _ = scripted_path(0.9, 0.1, 2, 0.9, 0.9)
    sent = [message(seq) for seq in range(4)]

    deliveries = [d for seq, one in enumerate(sent) for d in path.send(float(seq), one)]

    late = deliveries[3]
    assert late == DeliveredMessage(1, 3, 1.0, 3.0, sent[1], INSTANCE, late=True)
    assert late.message is sent[1]
    assert [d.late for d in deliveries] == [False, False, False, True]
    assert [d.instance_id for d in deliveries] == [None, None, None, INSTANCE]
    assert [(d.sent_s, d.arrived_s) for d in deliveries] == [
        (0.0, 0.0),
        (2.0, 2.0),
        (3.0, 3.0),
        (1.0, 3.0),
    ]


def test_a_draw_equal_to_the_probability_does_not_hold_the_message():
    path, _ = scripted_path(0.5, 0.4999, 1, 0.9)

    arrived = [positions(path.send(float(seq), message(seq))) for seq in range(3)]

    assert arrived == [[0], [], [2, 1]]


def test_a_held_message_that_no_later_message_overtakes_is_not_late():
    # Messages 0 and 1 are both held, by 1 and by 2, and message 2 is not.
    path, _ = scripted_path(0.1, 1, 0.1, 2, 0.9, 0.9)

    deliveries = [d for seq in range(4) for d in path.send(float(seq), message(seq))]

    assert positions(tuple(deliveries)) == [0, 2, 3, 1]
    assert [d.late for d in deliveries] == [False, False, False, True]
    assert [d.instance_id for d in deliveries] == [INSTANCE, None, None, INSTANCE]
    assert path.reordered == 1
    assert [record["position"] for record in path.ground_truth()] == [1]


def test_messages_whose_turn_comes_on_one_send_arrive_in_order_of_turn_and_then_of_send():
    # Message 0 waits 3 sends, message 1 waits 2, message 2 waits 1: all are due at send 3.
    path, _ = scripted_path(0.1, 3, 0.1, 2, 0.1, 1, 0.9)

    arrived = [positions(path.send(float(seq), message(seq))) for seq in range(4)]

    assert arrived == [[], [], [], [3, 0, 1, 2]]
    assert path.reordered == 3


def test_flush_delivers_what_is_held_in_the_order_the_turns_would_have_come():
    path, _ = scripted_path(0.1, 3, 0.1, 1, 0.9)
    for seq in range(2):
        assert path.send(float(seq), message(seq)) == ()
    assert path.held == 2

    flushed = path.flush()

    assert positions(flushed) == [1, 0]
    assert [d.late for d in flushed] == [False, True]
    assert (path.held, path.delivered) == (0, 2)
    assert [d.arrived_s for d in flushed] == [1.0, 1.0]
    assert path.flush() == ()
    assert positions(path.send(2.0, message(2))) == [2]


def test_a_flush_arrives_at_the_instant_it_is_given_and_not_before_the_last_send():
    path, _ = scripted_path(0.1, 3, 0.9, 0.1, 3)
    path.send(10.0, message(0))

    with pytest.raises(TransportFaultError, match="time order"):
        path.flush(9.0)
    with pytest.raises(TransportFaultError, match="finite"):
        path.flush(float("nan"))
    assert path.held == 1

    (flushed,) = path.flush(12.5)
    assert (flushed.sent_s, flushed.arrived_s) == (10.0, 12.5)
    with pytest.raises(TransportFaultError, match="time order"):
        path.send(12.0, message(1))
    assert positions(path.send(12.5, message(1))) == [1]


def test_a_send_outside_the_window_of_a_fault_takes_no_draw():
    path, rng = scripted_path(0.9, 0.9, fault=reorder(100.0, 200.0))

    for seq, at_s in enumerate([0.0, 99.9, 100.0, 199.9, 200.0, 300.0]):
        assert positions(path.send(at_s, message(seq))) == [seq]

    # Two sends are inside the window, and each took the one draw of a message not held.
    assert rng.taken == 2


def test_a_message_held_when_its_fault_clears_still_waits_for_its_turn():
    path, _ = scripted_path(0.1, 2, fault=reorder(0.0, 10.0))

    arrived = [
        positions(path.send(at_s, message(seq))) for seq, at_s in enumerate([5.0, 20.0, 30.0])
    ]

    assert arrived == [[], [1], [2, 0]]


def test_the_stream_of_an_instance_is_asked_for_at_the_first_send_it_acts_on():
    streams = Streams()
    path = ReorderPath([reorder(100.0, 200.0)], streams)

    path.send(0.0, message(0))
    assert streams.asked == []
    path.send(100.0, message(1))
    path.send(150.0, message(2))

    assert streams.asked == [STREAM]
    assert fault_stream(REORDER_FAULT_ID, INSTANCE) == STREAM


def test_a_send_that_goes_back_in_time_is_refused_before_any_draw():
    path, rng = scripted_path(0.9, 0.9)
    path.send(10.0, message(0))

    with pytest.raises(TransportFaultError, match="time order"):
        path.send(9.0, message(1))
    with pytest.raises(TransportFaultError, match="finite"):
        path.send(float("inf"), message(1))

    assert rng.taken == 1
    assert path.sent == 1
    assert positions(path.send(10.0, message(1))) == [1]


# The answer key, with the draws taken from the named stream.


def _run(seed: int, count: int, reorder_p: float, max_displacement: int) -> list[DeliveredMessage]:
    fault = reorder(reorder_p=reorder_p, max_displacement=max_displacement)
    path = ReorderPath([fault], Streams(seed))
    deliveries = [d for seq in range(count) for d in path.send(float(seq), message(seq))]
    deliveries.extend(path.flush())
    assert path.reordered == len(path.ground_truth())
    return deliveries


@settings(max_examples=60, deadline=None)
@given(
    seed=st.integers(min_value=0, max_value=2**32 - 1),
    count=st.integers(min_value=0, max_value=200),
    reorder_p=st.floats(min_value=0.01, max_value=1.0),
    max_displacement=st.integers(min_value=1, max_value=8),
)
def test_every_message_arrives_once_and_is_late_by_no_more_than_the_largest_displacement(
    seed, count, reorder_p, max_displacement
):
    deliveries = _run(seed, count, reorder_p, max_displacement)

    assert sorted(positions(tuple(deliveries))) == list(range(count))
    assert [d.arrival for d in deliveries] == list(range(count))
    assert all(d.arrival - d.position <= max_displacement for d in deliveries)
    # A message is late exactly when one sent after it arrived before it.
    front = -1
    for delivery in deliveries:
        assert delivery.late == (delivery.position < front)
        front = max(front, delivery.position)
    assert all(d.instance_id == INSTANCE for d in deliveries if d.late)


def test_the_answer_key_lists_each_message_that_arrived_out_of_order():
    fault = reorder(reorder_p=0.3, max_displacement=4)
    path = ReorderPath([fault], Streams())
    deliveries = [d for seq in range(500) for d in path.send(float(seq), message(seq))]
    deliveries.extend(path.flush())

    truth = path.ground_truth()

    late = [d for d in deliveries if d.late]
    assert 0 < len(late) < 500
    assert [record["position"] for record in truth] == [d.position for d in late]
    first = truth[0]
    assert first == {
        "fault_id": "F-NET-REORDER",
        "mode_id": "out_of_order_delivery",
        "instance_id": INSTANCE,
        "position": late[0].position,
        "arrival": late[0].arrival,
        "sent_s": float(late[0].position),
        "arrived_s": late[0].arrived_s,
        "topic": late[0].message.topic,
        "seq": late[0].position,
    }
    assert all(record["arrived_s"] > record["sent_s"] for record in truth)


def test_two_runs_of_one_seed_arrive_in_one_order_and_another_seed_does_not():
    first = positions(tuple(_run(SEED, 300, 0.3, 4)))
    second = positions(tuple(_run(SEED, 300, 0.3, 4)))
    other = positions(tuple(_run(SEED + 1, 300, 0.3, 4)))

    assert first == second
    assert first != other
    assert first != list(range(300))


def test_no_fault_label_is_in_what_arrives_and_the_answer_key_holds_them():
    labels = (INSTANCE, REORDER_FAULT_ID, REORDER_MODE_ID)
    path = ReorderPath([reorder(reorder_p=0.3, max_displacement=4)], Streams())
    arrived = [d.message for seq in range(200) for d in path.send(float(seq), message(seq))]
    arrived.extend(d.message for d in path.flush())

    assert label_leaks(arrived, labels=labels) == ()
    assert label_leaks(path.ground_truth(), labels=labels)


# An edge node of catalog devices through the path to a host application.


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(SHIPPED)


def _node(catalog: SensorCatalog, clock: SimClock) -> CatalogEdgeNode:
    """Six vibration sensors, each of which publishes every 900 s."""
    streams = Streams()
    devices = [
        CatalogDevice(
            catalog.entry(VIBRATION),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            streams,
        )
        for motor in range(1, 7)
    ]
    return CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)


def _host(clock: SimClock, **options: Any) -> HostAppSession:
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS, **options)
    host.connect()
    host.subscribe()
    host.birth()
    return host


def _day(
    catalog: SensorCatalog,
    faults: list[FaultInstance],
    *,
    flush_each_step: bool = True,
    **host_options: Any,
):
    """A day of one node through a path to a host: the path, the host, and what was sent.

    The node answers a rebirth request once the step it was heard in is
    published. A session numbers every message of a step before the first
    one is sent, so a rebirth in the middle of a step would be followed by
    messages numbered before it.
    """
    clock = SimClock(tick_hz=1_000)
    node = _node(catalog, clock)
    host = _host(clock, **host_options)
    path = ReorderPath(faults, Streams())
    sent: list[Message] = []
    requests: list[Message] = []

    def hear(deliveries: tuple[DeliveredMessage, ...]) -> None:
        for delivery in deliveries:
            requests.extend(host.receive(delivery.message))

    def publish(messages: tuple[Message, ...]) -> None:
        at_s = clock.now() / 1_000
        for one in messages:
            sent.append(one)
            hear(path.send(at_s, one))

    def answer() -> None:
        heard = list(requests)
        requests.clear()
        for request in heard:
            command = {
                metric.name: metric.value
                for metric in request.payload.metrics
                if metric.name is not None
            }
            publish(node.session.handle_node_command(command))

    node.session.connect()
    publish(node.births())
    for step in range(97):
        clock.advance_to(SimInstant(int(step * QUARTER * 1_000)))
        context = SampleContext(at_s=step * QUARTER, state="running", environment=18.0)
        publish(node.sample(context).messages)
        if flush_each_step:
            hear(path.flush())
        answer()
    hear(path.flush())
    return path, host, node, sent


def _values(host: HostAppSession) -> dict[str, Any]:
    state = host.node(GROUP, NODE)
    return {device.device_id: device.metrics[0].value for device in state.devices}


def test_a_host_puts_back_in_order_what_arrives_inside_its_reorder_timeout(catalog):
    fault = reorder(6 * HOUR, 18 * HOUR, reorder_p=0.4, max_displacement=2)

    path, host, _, sent = _day(catalog, [fault])
    clean_path, clean_host, _, clean_sent = _day(catalog, [])

    # The fault changed the order of arrival and nothing that was sent.
    assert sent == clean_sent
    assert path.reordered > 0
    assert clean_path.reordered == 0
    assert all(6 * HOUR <= record["sent_s"] < 18 * HOUR for record in path.ground_truth())
    # The host waited for each late message, so it asked for no rebirth and
    # holds what a host on a clean path holds.
    assert host.rebirth_requests == 0
    assert host.nodes() == clean_host.nodes()
    assert host.node(GROUP, NODE).held == 0


def test_a_host_asks_for_a_rebirth_when_a_late_message_outlasts_its_reorder_timeout(catalog):
    fault = reorder(6 * HOUR, 18 * HOUR, reorder_p=0.4, max_displacement=2)

    path, host, node, sent = _day(catalog, [fault], flush_each_step=False)
    _, clean_host, _, clean_sent = _day(catalog, [], flush_each_step=False)

    # A message held from one step to the next arrives 900 s late, and the
    # reorder timeout is 2 s.
    assert path.reordered > 0
    assert host.rebirth_requests > 0
    assert len(sent) > len(clean_sent)
    assert sum(one.message_type is MessageType.NBIRTH for one in sent) > 1
    # Once the fault has cleared the node is born again, and the host ends the
    # day with every device online at the reading a clean path leaves it.
    state = host.node(GROUP, NODE)
    assert state.online and not state.rebirth_requested and state.held == 0
    assert node.session.is_born
    assert all(device.online for device in state.devices)
    assert _values(host) == _values(clean_host)


def test_a_host_with_no_reorder_timeout_asks_for_a_rebirth_at_the_first_late_message(catalog):
    fault = reorder(6 * HOUR, 18 * HOUR, reorder_p=0.4, max_displacement=2)

    path, host, _, _ = _day(catalog, [fault], reorder_timeout_ms=0)
    _, clean_host, _, _ = _day(catalog, [], reorder_timeout_ms=0)

    assert path.reordered > 0
    assert host.rebirth_requests > 0
    assert clean_host.rebirth_requests == 0
    state = host.node(GROUP, NODE)
    assert state.online and not state.rebirth_requested
    assert _values(host) == _values(clean_host)
