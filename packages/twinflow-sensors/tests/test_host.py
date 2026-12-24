"""The Sparkplug Host Application session, held against a real edge node session.

Each test hands the host the messages `EdgeNodeSession` publishes, or one built
by hand where an edge node of this repository refuses to publish it, and reads
what the host keeps and what it answers. Gate VAL-GATE-SPARK-002 names the
Eclipse compatibility kit as the arbiter of the host profile. These tests are
the part a unit tier can falsify without it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import (
    DEFAULT_REORDER_TIMEOUT_MS,
    NAMESPACE,
    REBIRTH_METRIC,
    DataType,
    EdgeNodeSession,
    HostAppSession,
    Message,
    MessageType,
    Metric,
    MetricSpec,
    Payload,
    Quality,
    StateMessage,
)

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
PORTAL = "portal-03"
CONVEYOR = "conveyor-02"
HOST_ID = "scada-01"
STATE_TOPIC = f"{NAMESPACE}/STATE/{HOST_ID}"
#: 2026-01-01T00:00:00Z, so a timestamp on the wire reads as a UTC instant.
EPOCH_MS = 1_767_225_600_000

PORTAL_METRICS = (
    MetricSpec(name="read_rate", datatype=DataType.Float, unit="1", eng_low=0.0, eng_high=1.0),
    MetricSpec(name="unique_epcs", datatype=DataType.UInt32, unit="1"),
)
CONVEYOR_METRICS = (MetricSpec(name="motor_temp_c", datatype=DataType.Float, unit="Cel"),)
NODE_METRICS = (MetricSpec(name="sf_dropped_records", datatype=DataType.UInt64, unit="1"),)


def make_clock() -> SimClock:
    return SimClock(tick_hz=1_000)


def advance(clock: SimClock, ms: int) -> None:
    clock.advance_to(SimInstant(int(clock.now()) + ms))


def now_ms(clock: SimClock) -> int:
    return EPOCH_MS + int(clock.now())


def make_edge(clock: SimClock, edge_node_id: str = NODE) -> EdgeNodeSession:
    return EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=edge_node_id,
        clock=clock,
        node_metrics=NODE_METRICS,
        devices={PORTAL: PORTAL_METRICS, CONVEYOR: CONVEYOR_METRICS},
        epoch_ms=EPOCH_MS,
    )


def births(edge: EdgeNodeSession) -> list[Message]:
    return [edge.node_birth(), edge.device_birth(CONVEYOR), edge.device_birth(PORTAL)]


def make_host(clock: SimClock, **options: Any) -> HostAppSession:
    return HostAppSession(host_id=HOST_ID, clock=clock, epoch_ms=EPOCH_MS, **options)


def online_host(clock: SimClock, **options: Any) -> HostAppSession:
    host = make_host(clock, **options)
    host.connect()
    host.subscribe()
    host.birth()
    return host


def deliver(host: HostAppSession, messages: list[Message]) -> list[Message]:
    commands: list[Message] = []
    for message in messages:
        commands.extend(host.receive(message))
    return commands


def born_pair(clock: SimClock, **options: Any) -> tuple[HostAppSession, EdgeNodeSession]:
    """A host that is online and an edge node whose births it has taken."""
    host = online_host(clock, **options)
    edge = make_edge(clock)
    edge.connect()
    assert deliver(host, births(edge)) == []
    return host, edge


def metric_of(host: HostAppSession, name: str, device_id: str | None = None):
    node = host.node(GROUP, NODE)
    metrics = node.metrics
    if device_id is not None:
        metrics = next(device for device in node.devices if device.device_id == device_id).metrics
    return next(metric for metric in metrics if metric.name == name)


def device_of(host: HostAppSession, device_id: str):
    return next(
        device for device in host.node(GROUP, NODE).devices if device.device_id == device_id
    )


def by_hand(
    kind: MessageType,
    seq: int | None,
    metrics: tuple[Metric, ...],
    *,
    device_id: str | None = None,
    timestamp: int = EPOCH_MS,
) -> Message:
    """A message an edge node of this repository would refuse to publish."""
    topic = f"{NAMESPACE}/{GROUP}/{kind}/{NODE}" + (f"/{device_id}" if device_id else "")
    return Message(
        topic=topic,
        message_type=kind,
        payload=Payload(timestamp=timestamp, metrics=metrics, seq=seq),
        qos=0,
        retain=False,
    )


# ------------------------------------------------------------------ its STATE


def test_the_will_is_the_death_certificate_with_the_instant_of_the_connect() -> None:
    clock = make_clock()
    advance(clock, 1_500)
    connect = make_host(clock).connect()
    assert connect.will == StateMessage(
        topic=STATE_TOPIC, online=False, timestamp=EPOCH_MS + 1_500, qos=1, retain=True
    )


def test_the_connect_asks_for_a_clean_session_that_does_not_outlive_the_connection() -> None:
    connect = make_host(make_clock()).connect()
    assert (connect.clean_session, connect.clean_start, connect.session_expiry_s) == (
        True,
        True,
        0,
    )


def test_a_state_payload_is_json_with_the_two_keys_and_nothing_else() -> None:
    will = make_host(make_clock()).connect().will
    assert json.loads(will.payload.decode("utf-8")) == {"online": False, "timestamp": EPOCH_MS}
    assert will.payload == b'{"online":false,"timestamp":1767225600000}'


def test_the_host_subscribes_to_its_own_state_topic_before_the_namespace() -> None:
    host = make_host(make_clock())
    host.connect()
    assert host.subscribe() == (STATE_TOPIC, f"{NAMESPACE}/#")


def test_the_filters_a_host_is_given_follow_its_own_state_topic() -> None:
    filters = (f"{NAMESPACE}/{GROUP}/#", f"{NAMESPACE}/STATE/+")
    host = make_host(make_clock(), subscriptions=filters)
    host.connect()
    assert host.subscribe() == (STATE_TOPIC, *filters)


def test_the_birth_carries_the_timestamp_of_the_will_and_not_the_instant_it_is_sent() -> None:
    clock = make_clock()
    host = make_host(clock)
    will = host.connect().will
    advance(clock, 250)
    host.subscribe()
    advance(clock, 250)
    birth = host.birth()
    assert birth == StateMessage(
        topic=STATE_TOPIC, online=True, timestamp=will.timestamp, qos=1, retain=True
    )
    assert host.is_online


def test_each_step_of_the_session_is_refused_out_of_its_order() -> None:
    clock = make_clock()
    host = make_host(clock)
    with pytest.raises(RuntimeError, match="straight after it connects"):
        host.subscribe()
    with pytest.raises(RuntimeError, match="after it has subscribed"):
        host.birth()
    host.connect()
    with pytest.raises(RuntimeError, match="already connected"):
        host.connect()
    with pytest.raises(RuntimeError, match="after it has subscribed"):
        host.birth()
    host.subscribe()
    with pytest.raises(RuntimeError, match="straight after it connects"):
        host.subscribe()


def test_nothing_is_received_or_sent_before_the_birth_is_published() -> None:
    clock = make_clock()
    host = make_host(clock)
    host.connect()
    host.subscribe()
    edge = make_edge(clock)
    edge.connect()
    with pytest.raises(RuntimeError, match="first message it publishes"):
        host.receive(edge.node_birth())
    with pytest.raises(RuntimeError, match="first message it publishes"):
        host.rebirth_request(GROUP, NODE)
    with pytest.raises(RuntimeError, match="first message it publishes"):
        host.disconnect()


def test_a_state_saying_the_host_is_offline_is_answered_with_the_birth_again() -> None:
    clock = make_clock()
    host = make_host(clock)
    will = host.connect().will
    host.subscribe()
    birth = host.birth()
    advance(clock, 4_000)
    assert host.receive_state(STATE_TOPIC, will.payload) == birth


def test_a_state_that_asks_for_no_answer_gets_none() -> None:
    clock = make_clock()
    host = make_host(clock)
    will = host.connect().will
    # Before its birth the host has nothing to publish again.
    assert host.receive_state(STATE_TOPIC, will.payload) is None
    host.subscribe()
    birth = host.birth()
    assert host.receive_state(STATE_TOPIC, birth.payload) is None
    assert host.receive_state(f"{NAMESPACE}/STATE/historian-02", will.payload) is None
    assert host.receive_state(STATE_TOPIC, b"OFFLINE") is None
    assert host.receive_state(STATE_TOPIC, b"\xff\xfe") is None
    assert host.receive_state(STATE_TOPIC, b"[false]") is None


def test_the_death_of_a_disconnect_carries_the_instant_of_the_disconnect() -> None:
    clock = make_clock()
    host = online_host(clock)
    advance(clock, 9_000)
    death = host.disconnect()
    assert death == StateMessage(
        topic=STATE_TOPIC, online=False, timestamp=EPOCH_MS + 9_000, qos=1, retain=True
    )
    assert not host.is_online


def test_a_disconnect_marks_every_metric_the_host_holds_stale() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    deliver(host, [edge.device_data(PORTAL, {"read_rate": 0.97})])
    advance(clock, 700)
    host.disconnect()
    for name, device_id in (("read_rate", PORTAL), ("motor_temp_c", CONVEYOR), ("bdSeq", None)):
        held = metric_of(host, name, device_id)
        assert (held.quality, held.stale_at) == (Quality.STALE, EPOCH_MS + 700)
    # The value is kept: stale says how far to trust it, not that it is gone.
    assert metric_of(host, "read_rate", PORTAL).value == 0.97


def test_a_host_that_connects_again_registers_a_will_with_the_new_instant() -> None:
    clock = make_clock()
    host = online_host(clock)
    advance(clock, 3_000)
    host.disconnect()
    advance(clock, 2_000)
    will = host.connect().will
    host.subscribe()
    assert will.timestamp == EPOCH_MS + 5_000
    assert host.birth().timestamp == EPOCH_MS + 5_000


def test_a_host_that_connects_again_holds_every_node_to_a_new_birth() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    host.disconnect()
    host.connect()
    host.subscribe()
    host.birth()
    commands = host.receive(edge.device_data(PORTAL, {"read_rate": 0.4}))
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    assert metric_of(host, "read_rate", PORTAL).value is None


def test_a_session_is_refused_a_filter_outside_the_namespace_or_a_negative_timeout() -> None:
    clock = make_clock()
    with pytest.raises(ValueError, match="not a filter on the spBv1.0 namespace"):
        make_host(clock, subscriptions=("factory/#",))
    with pytest.raises(ValueError, match="at least one namespace filter"):
        make_host(clock, subscriptions=())
    with pytest.raises(ValueError, match="zero or more"):
        make_host(clock, reorder_timeout_ms=-1)
    assert make_host(clock).reorder_timeout_ms == DEFAULT_REORDER_TIMEOUT_MS == 2_000


# ---------------------------------------------------------- the nodes it hears


def test_a_node_birth_puts_the_node_online_with_its_metrics_and_its_bdseq() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    edge.connect()
    assert host.receive(edge.node_birth()) == ()
    node = host.node(GROUP, NODE)
    assert (node.online, node.bd_seq, node.offline_at) == (True, 0, None)
    assert [metric.name for metric in node.metrics] == [
        REBIRTH_METRIC,
        "bdSeq",
        "sf_dropped_records",
    ]
    assert node.devices == ()


def test_a_device_birth_puts_the_device_online_with_what_it_declared() -> None:
    host, _edge = born_pair(make_clock())
    node = host.node(GROUP, NODE)
    assert [device.device_id for device in node.devices] == [CONVEYOR, PORTAL]
    portal = device_of(host, PORTAL)
    assert portal.online
    assert [(metric.name, metric.datatype) for metric in portal.metrics] == [
        ("read_rate", DataType.Float),
        ("unique_epcs", DataType.UInt32),
    ]
    assert all(metric.quality is Quality.GOOD for metric in portal.metrics)


def test_device_data_reaches_the_metric_its_alias_names() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    advance(clock, 40)
    message = edge.device_data(PORTAL, {"read_rate": 0.97})
    # The edge node sent an alias and no name, so the host resolved it.
    assert [(metric.name, metric.alias is None) for metric in message.payload.metrics] == [
        (None, False)
    ]
    assert host.receive(message) == ()
    held = metric_of(host, "read_rate", PORTAL)
    assert (held.value, held.timestamp, held.quality) == (0.97, EPOCH_MS + 40, Quality.GOOD)
    assert metric_of(host, "unique_epcs", PORTAL).value is None


def test_node_data_reaches_a_node_metric() -> None:
    host, edge = born_pair(make_clock())
    assert host.receive(edge.node_data({"sf_dropped_records": 12})) == ()
    assert metric_of(host, "sf_dropped_records").value == 12


def test_a_device_death_is_dated_by_the_payload_the_edge_node_wrote() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    advance(clock, 100)
    death = edge.device_death(PORTAL)
    advance(clock, 900)
    assert host.receive(death) == ()
    portal = device_of(host, PORTAL)
    assert (portal.online, portal.offline_at) == (False, EPOCH_MS + 100)
    assert {(metric.quality, metric.stale_at) for metric in portal.metrics} == {
        (Quality.STALE, EPOCH_MS + 100)
    }
    conveyor = device_of(host, CONVEYOR)
    assert conveyor.online
    assert all(metric.quality is Quality.GOOD for metric in conveyor.metrics)
    assert host.node(GROUP, NODE).online


def test_a_node_death_is_dated_by_the_host_and_takes_the_devices_with_it() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    will = edge.connect().message
    deliver(host, births(edge))
    advance(clock, 6_000)
    # The will was written at the CONNECT, six seconds before the broker sent it.
    assert will.payload.timestamp == EPOCH_MS
    assert host.receive(will) == ()
    node = host.node(GROUP, NODE)
    assert (node.online, node.offline_at) == (False, EPOCH_MS + 6_000)
    assert {metric.quality for metric in node.metrics} == {Quality.STALE}
    assert {metric.stale_at for metric in node.metrics} == {EPOCH_MS + 6_000}
    for device in node.devices:
        assert (device.online, device.offline_at) == (False, EPOCH_MS + 6_000)
        assert {metric.stale_at for metric in device.metrics} == {EPOCH_MS + 6_000}


def test_a_will_of_an_earlier_session_does_not_take_the_node_offline() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    earlier = edge.connect().message
    edge.disconnect()
    edge.connect()
    deliver(host, births(edge))
    assert host.node(GROUP, NODE).bd_seq == 1
    assert host.receive(earlier) == ()
    assert host.node(GROUP, NODE).online
    assert host.ignored_deaths == 1


def test_a_second_death_with_the_same_bdseq_changes_nothing() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    will = edge.connect().message
    deliver(host, births(edge))
    advance(clock, 1_000)
    host.receive(will)
    first = host.node(GROUP, NODE)
    advance(clock, 1_000)
    host.receive(edge.disconnect())
    assert host.node(GROUP, NODE) == first
    assert host.ignored_deaths == 1


def test_a_node_that_is_born_again_is_online_with_fresh_metrics() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    deliver(host, [edge.device_data(PORTAL, {"read_rate": 0.8})])
    host.receive(edge.disconnect())
    advance(clock, 5_000)
    edge.connect()
    assert deliver(host, births(edge)) == []
    node = host.node(GROUP, NODE)
    assert (node.online, node.bd_seq, node.offline_at) == (True, 1, None)
    held = metric_of(host, "read_rate", PORTAL)
    assert (held.value, held.quality, held.stale_at) == (None, Quality.GOOD, None)


def test_a_node_birth_forgets_the_devices_of_the_birth_before_it() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    reborn = edge.rebirth()
    assert host.receive(reborn[0]) == ()
    assert host.node(GROUP, NODE).devices == ()
    deliver(host, list(reborn[1:]))
    assert [device.device_id for device in host.node(GROUP, NODE).devices] == [CONVEYOR, PORTAL]


def test_a_metric_that_carries_a_quality_is_held_with_it() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    alias = edge.alias_table()[(PORTAL, "read_rate")]
    bad = Metric(value=0.1, alias=alias, properties={"Quality": int(Quality.BAD)})
    host.receive(by_hand(MessageType.DDATA, 3, (bad,), device_id=PORTAL))
    assert metric_of(host, "read_rate", PORTAL).quality is Quality.BAD
    stale = Metric(value=0.1, alias=alias, timestamp=EPOCH_MS + 5, properties={"Quality": 500})
    host.receive(by_hand(MessageType.DDATA, 4, (stale,), device_id=PORTAL))
    held = metric_of(host, "read_rate", PORTAL)
    assert (held.quality, held.stale_at) == (Quality.STALE, EPOCH_MS + 5)
    unknown = Metric(value=0.2, alias=alias, properties={"Quality": 7})
    host.receive(by_hand(MessageType.DDATA, 5, (unknown,), device_id=PORTAL))
    held = metric_of(host, "read_rate", PORTAL)
    assert (held.quality, held.stale_at) == (Quality.GOOD, None)


def test_two_nodes_are_kept_apart_and_listed_in_order() -> None:
    clock = make_clock()
    host = online_host(clock)
    for edge_node_id in ("outbound-line-02", NODE):
        edge = make_edge(clock, edge_node_id)
        edge.connect()
        deliver(host, births(edge))
        deliver(host, [edge.node_data({"sf_dropped_records": len(edge_node_id)})])
    assert [node.edge_node_id for node in host.nodes()] == [NODE, "outbound-line-02"]
    assert metric_of(host, "sf_dropped_records").value == len(NODE)


def test_a_snapshot_does_not_move_when_the_host_hears_more() -> None:
    host, edge = born_pair(make_clock())
    before = host.node(GROUP, NODE)
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.5}))
    assert before != host.node(GROUP, NODE)
    assert next(d for d in before.devices if d.device_id == PORTAL).metrics[0].value is None


def test_a_node_the_host_has_not_heard_is_not_invented() -> None:
    host = online_host(make_clock())
    assert host.nodes() == ()
    with pytest.raises(KeyError, match="heard nothing"):
        host.node(GROUP, NODE)


# ------------------------------------------------------- the order of messages


def test_messages_in_order_start_no_timer_and_draw_no_command() -> None:
    host, edge = born_pair(make_clock())
    commands = deliver(
        host, [edge.device_data(PORTAL, {"read_rate": value / 10}) for value in range(10)]
    )
    assert commands == []
    node = host.node(GROUP, NODE)
    assert (node.held, node.reorder_deadline, node.rebirth_requested) == (0, None, False)
    assert host.rebirth_requests == 0


def test_the_sequence_wraps_past_255_without_reading_as_a_gap() -> None:
    host, edge = born_pair(make_clock())
    messages = [edge.device_data(PORTAL, {"unique_epcs": count}) for count in range(600)]
    assert {message.payload.seq for message in messages} == set(range(256))
    assert deliver(host, messages) == []
    assert metric_of(host, "unique_epcs", PORTAL).value == 599
    assert host.rebirth_requests == 0


def test_a_message_ahead_of_its_turn_is_held_and_starts_the_reorder_timer() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    advance(clock, 10)
    edge.device_data(PORTAL, {"read_rate": 0.5})
    second = edge.device_data(PORTAL, {"read_rate": 0.9})
    assert host.receive(second) == ()
    node = host.node(GROUP, NODE)
    assert (node.held, node.reorder_deadline) == (1, EPOCH_MS + 10 + 2_000)
    # Nothing is processed out of its order.
    assert metric_of(host, "read_rate", PORTAL).value is None


def test_the_missing_message_arriving_in_time_stops_the_timer_and_order_is_kept() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    first = edge.device_data(PORTAL, {"read_rate": 0.5})
    second = edge.device_data(PORTAL, {"read_rate": 0.9})
    third = edge.device_data(PORTAL, {"unique_epcs": 41})
    assert deliver(host, [third, second]) == []
    assert host.node(GROUP, NODE).held == 2
    advance(clock, 1_999)
    assert host.receive(first) == ()
    node = host.node(GROUP, NODE)
    assert (node.held, node.reorder_deadline, node.rebirth_requested) == (0, None, False)
    # 0.5 then 0.9: the held message was taken after the one it followed.
    assert metric_of(host, "read_rate", PORTAL).value == 0.9
    assert metric_of(host, "unique_epcs", PORTAL).value == 41
    advance(clock, 5_000)
    assert host.poll() == ()


def test_the_timer_running_out_draws_one_rebirth_request() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    edge.device_data(PORTAL, {"read_rate": 0.5})
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.9}))
    advance(clock, 1_999)
    assert host.poll() == ()
    advance(clock, 1)
    (request,) = host.poll()
    assert request.topic == f"{NAMESPACE}/{GROUP}/NCMD/{NODE}"
    assert request.message_type is MessageType.NCMD
    assert (request.qos, request.retain) == (0, False)
    assert (request.payload.seq, request.payload.timestamp) == (None, EPOCH_MS + 2_000)
    (metric,) = request.payload.metrics
    assert (metric.name, metric.value, metric.datatype, metric.alias) == (
        REBIRTH_METRIC,
        True,
        DataType.Boolean,
        None,
    )
    node = host.node(GROUP, NODE)
    assert (node.held, node.reorder_deadline, node.rebirth_requested) == (0, None, True)
    assert host.poll() == ()
    assert host.rebirth_requests == 1


def test_a_timer_that_ran_out_is_answered_when_the_next_message_arrives() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    edge.device_data(PORTAL, {"read_rate": 0.5})
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.9}))
    advance(clock, 2_500)
    commands = host.receive(edge.device_data(PORTAL, {"read_rate": 0.7}))
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    assert metric_of(host, "read_rate", PORTAL).value is None


def test_the_edge_node_answers_the_request_and_the_host_takes_the_rebirth() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    edge.device_data(PORTAL, {"read_rate": 0.5})
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.9}))
    advance(clock, 2_000)
    (request,) = host.poll()
    # What the node sends before it is born again is dropped.
    assert host.receive(edge.device_data(PORTAL, {"read_rate": 0.6})) == ()
    assert metric_of(host, "read_rate", PORTAL).value is None
    command = {
        metric.name: metric.value for metric in request.payload.metrics if metric.name is not None
    }
    reborn = edge.handle_node_command(command)
    assert [message.message_type for message in reborn] == ["NBIRTH", "DBIRTH", "DBIRTH"]
    assert deliver(host, list(reborn)) == []
    assert not host.node(GROUP, NODE).rebirth_requested
    assert host.receive(edge.device_data(PORTAL, {"read_rate": 0.75})) == ()
    assert metric_of(host, "read_rate", PORTAL).value == 0.75
    assert host.rebirth_requests == 1


def test_a_timeout_of_zero_asks_for_a_rebirth_at_once() -> None:
    host, edge = born_pair(make_clock(), reorder_timeout_ms=0)
    edge.device_data(PORTAL, {"read_rate": 0.5})
    commands = host.receive(edge.device_data(PORTAL, {"read_rate": 0.9}))
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    node = host.node(GROUP, NODE)
    assert (node.held, node.reorder_deadline, node.rebirth_requested) == (0, None, True)


def test_a_late_message_does_not_move_a_timer_that_is_running() -> None:
    clock = make_clock()
    host, edge = born_pair(clock)
    edge.device_data(PORTAL, {"read_rate": 0.1})
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.2}))
    advance(clock, 1_500)
    host.receive(edge.device_data(PORTAL, {"read_rate": 0.3}))
    assert host.node(GROUP, NODE).reorder_deadline == EPOCH_MS + 2_000
    advance(clock, 500)
    assert len(host.poll()) == 1


def test_one_request_is_outstanding_for_a_node_however_much_it_sends() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    edge.connect()
    births(edge)
    messages = [edge.device_data(PORTAL, {"unique_epcs": count}) for count in range(5)]
    commands = deliver(host, messages)
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    assert host.rebirth_requests == 1


# ----------------------------------------------- what makes it ask for a rebirth


def test_data_from_a_node_with_no_birth_draws_a_rebirth_request() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    edge.connect()
    births(edge)
    (request,) = host.receive(edge.device_data(PORTAL, {"read_rate": 0.5}))
    assert request.topic == f"{NAMESPACE}/{GROUP}/NCMD/{NODE}"
    node = host.node(GROUP, NODE)
    assert (node.online, node.metrics, node.devices, node.rebirth_requested) == (
        False,
        (),
        (),
        True,
    )


def test_a_device_birth_before_the_node_birth_draws_a_rebirth_request() -> None:
    clock = make_clock()
    host = online_host(clock)
    edge = make_edge(clock)
    edge.connect()
    edge.node_birth()
    commands = host.receive(edge.device_birth(PORTAL))
    assert [command.message_type for command in commands] == [MessageType.NCMD]


def test_a_node_birth_with_no_sequence_number_is_not_taken_as_a_birth() -> None:
    host = online_host(make_clock())
    named = Metric(value=0, name="bdSeq", datatype=DataType.Int64)
    commands = host.receive(by_hand(MessageType.NBIRTH, None, (named,)))
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    assert not host.node(GROUP, NODE).online


def test_data_for_a_device_with_no_birth_draws_a_rebirth_request() -> None:
    host, _edge = born_pair(make_clock())
    stray = Metric(value=1.0, name="read_rate")
    commands = host.receive(by_hand(MessageType.DDATA, 3, (stray,), device_id="portal-09"))
    assert [command.message_type for command in commands] == [MessageType.NCMD]


def test_data_for_a_device_that_died_draws_a_rebirth_request() -> None:
    host, edge = born_pair(make_clock())
    host.receive(edge.device_death(PORTAL))
    alias = edge.alias_table()[(PORTAL, "read_rate")]
    late = by_hand(MessageType.DDATA, 4, (Metric(value=0.5, alias=alias),), device_id=PORTAL)
    assert [command.message_type for command in host.receive(late)] == [MessageType.NCMD]


@pytest.mark.parametrize(
    "metric",
    [
        pytest.param(Metric(value=1.0, alias=999), id="an alias no birth declared"),
        pytest.param(Metric(value=1.0, name="tag_rssi_dbm"), id="a name no birth declared"),
        pytest.param(Metric(value=1.0), id="neither a name nor an alias"),
    ],
)
def test_a_metric_the_birth_did_not_declare_draws_a_rebirth_request(metric: Metric) -> None:
    host, _edge = born_pair(make_clock())
    commands = host.receive(by_hand(MessageType.DDATA, 3, (metric,), device_id=PORTAL))
    assert [command.message_type for command in commands] == [MessageType.NCMD]


def test_the_alias_of_another_device_is_not_resolved_for_this_one() -> None:
    host, edge = born_pair(make_clock())
    conveyor_alias = edge.alias_table()[(CONVEYOR, "motor_temp_c")]
    crossed = Metric(value=71.5, alias=conveyor_alias)
    commands = host.receive(by_hand(MessageType.DDATA, 3, (crossed,), device_id=PORTAL))
    assert [command.message_type for command in commands] == [MessageType.NCMD]
    assert metric_of(host, "motor_temp_c", CONVEYOR).value is None


def test_a_message_with_one_undeclared_metric_changes_none_of_the_others() -> None:
    host, edge = born_pair(make_clock())
    alias = edge.alias_table()[(PORTAL, "read_rate")]
    metrics = (Metric(value=0.9, alias=alias), Metric(value=1.0, alias=999))
    host.receive(by_hand(MessageType.DDATA, 3, metrics, device_id=PORTAL))
    assert metric_of(host, "read_rate", PORTAL).value is None


def test_a_device_death_for_a_device_with_no_birth_draws_a_rebirth_request() -> None:
    host, _edge = born_pair(make_clock())
    commands = host.receive(by_hand(MessageType.DDEATH, 3, (), device_id="portal-09"))
    assert [command.message_type for command in commands] == [MessageType.NCMD]


def test_a_device_born_again_loses_the_aliases_of_its_earlier_birth() -> None:
    host, edge = born_pair(make_clock())
    old_alias = edge.alias_table()[(PORTAL, "read_rate")]
    host.receive(edge.device_death(PORTAL))
    renumbered = Metric(value=None, name="read_rate", alias=77, datatype=DataType.Float)
    host.receive(by_hand(MessageType.DBIRTH, 4, (renumbered,), device_id=PORTAL))
    host.receive(by_hand(MessageType.DDATA, 5, (Metric(value=0.6, alias=77),), device_id=PORTAL))
    assert metric_of(host, "read_rate", PORTAL).value == 0.6
    stale_alias = by_hand(
        MessageType.DDATA, 6, (Metric(value=0.1, alias=old_alias),), device_id=PORTAL
    )
    assert [command.message_type for command in host.receive(stale_alias)] == [MessageType.NCMD]


# ------------------------------------------------- what it is handed by mistake


def test_the_commands_of_host_applications_change_nothing_the_host_holds() -> None:
    host, _edge = born_pair(make_clock())
    before = host.nodes()
    request = host.rebirth_request(GROUP, NODE)
    assert host.receive(request) == ()
    write = host.device_command(GROUP, NODE, PORTAL, {"read_rate": 0.5})
    assert host.receive(write) == ()
    assert host.nodes() == before


def test_a_state_message_is_refused_where_a_sparkplug_payload_is_expected() -> None:
    host = online_host(make_clock())
    state = Message(
        topic=STATE_TOPIC,
        message_type=MessageType.STATE,
        payload=Payload(timestamp=EPOCH_MS, metrics=()),
        qos=1,
        retain=True,
    )
    with pytest.raises(ValueError, match="receive_state"):
        host.receive(state)


@pytest.mark.parametrize(
    ("kind", "topic"),
    [
        (MessageType.NDATA, f"{NAMESPACE}/{GROUP}/DDATA/{NODE}"),
        (MessageType.NDATA, f"{NAMESPACE}/{GROUP}/NDATA/{NODE}/{PORTAL}"),
        (MessageType.DDATA, f"{NAMESPACE}/{GROUP}/DDATA/{NODE}"),
        (MessageType.NBIRTH, f"spAv1.0/{GROUP}/NBIRTH/{NODE}"),
        (MessageType.NBIRTH, f"{NAMESPACE}//NBIRTH/{NODE}"),
    ],
)
def test_a_topic_that_is_not_the_topic_of_its_message_type_is_refused(
    kind: MessageType, topic: str
) -> None:
    host = online_host(make_clock())
    message = Message(
        topic=topic,
        message_type=kind,
        payload=Payload(timestamp=EPOCH_MS, metrics=(), seq=0),
        qos=0,
        retain=False,
    )
    with pytest.raises(ValueError, match="is not the topic of a"):
        host.receive(message)


# ------------------------------------------------------------- what it sends


def test_a_node_command_writes_a_metric_the_node_birth_declared() -> None:
    clock = make_clock()
    host, _edge = born_pair(clock)
    advance(clock, 300)
    command = host.node_command(GROUP, NODE, {"sf_dropped_records": 0})
    assert command.topic == f"{NAMESPACE}/{GROUP}/NCMD/{NODE}"
    assert (command.message_type, command.qos, command.retain) == (MessageType.NCMD, 0, False)
    assert (command.payload.seq, command.payload.timestamp) == (None, EPOCH_MS + 300)
    (metric,) = command.payload.metrics
    assert (metric.name, metric.value, metric.datatype, metric.timestamp) == (
        "sf_dropped_records",
        0,
        DataType.UInt64,
        EPOCH_MS + 300,
    )


def test_a_device_command_is_addressed_to_the_device_and_sorted_by_name() -> None:
    host, _edge = born_pair(make_clock())
    command = host.device_command(GROUP, NODE, PORTAL, {"unique_epcs": 0, "read_rate": 1})
    assert command.topic == f"{NAMESPACE}/{GROUP}/DCMD/{NODE}/{PORTAL}"
    assert command.message_type is MessageType.DCMD
    assert [(metric.name, metric.datatype) for metric in command.payload.metrics] == [
        ("read_rate", DataType.Float),
        ("unique_epcs", DataType.UInt32),
    ]


def test_a_command_on_a_metric_the_birth_did_not_declare_is_refused() -> None:
    host, _edge = born_pair(make_clock())
    with pytest.raises(KeyError, match="was not in the birth certificate"):
        host.node_command(GROUP, NODE, {"read_rate": 0.5})
    with pytest.raises(KeyError, match="was not in the birth certificate"):
        host.device_command(GROUP, NODE, PORTAL, {"motor_temp_c": 20.0})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("read_rate", "0.5"),
        ("read_rate", True),
        ("unique_epcs", -1),
        ("unique_epcs", 2**32),
        ("unique_epcs", 1.5),
    ],
)
def test_a_command_value_the_datatype_cannot_hold_is_refused(name: str, value: Any) -> None:
    host, _edge = born_pair(make_clock())
    with pytest.raises(ValueError, match="cannot hold"):
        host.device_command(GROUP, NODE, PORTAL, {name: value})


@pytest.mark.parametrize(
    ("datatype", "accepted", "refused"),
    [
        (DataType.Int8, -128, 128),
        (DataType.Int64, -(2**63), 2**63),
        (DataType.UInt8, 255, 256),
        (DataType.UInt64, 2**64 - 1, 2**64),
        (DataType.DateTime, EPOCH_MS, -1),
        (DataType.Double, 3, "3"),
        (DataType.Boolean, False, 0),
        (DataType.String, "open", 1),
        (DataType.Bytes, b"\x00", "00"),
    ],
)
def test_each_scalar_datatype_takes_its_own_values_and_refuses_the_next(
    datatype: DataType, accepted: Any, refused: Any
) -> None:
    host, _edge = born_pair(make_clock())
    declared = Metric(value=None, name="setpoint", alias=90, datatype=datatype)
    host.receive(by_hand(MessageType.DBIRTH, 3, (declared,), device_id="valve-04"))
    command = host.device_command(GROUP, NODE, "valve-04", {"setpoint": accepted})
    assert command.payload.metrics[0].value == accepted
    with pytest.raises(ValueError, match="cannot hold"):
        host.device_command(GROUP, NODE, "valve-04", {"setpoint": refused})


def test_a_command_needs_a_birth_to_write_against_and_something_to_write() -> None:
    clock = make_clock()
    host = online_host(clock)
    with pytest.raises(KeyError, match="holds no NBIRTH"):
        host.node_command(GROUP, NODE, {"sf_dropped_records": 0})
    edge = make_edge(clock)
    edge.connect()
    deliver(host, births(edge))
    with pytest.raises(KeyError, match="holds no DBIRTH"):
        host.device_command(GROUP, NODE, "portal-09", {"read_rate": 0.5})
    with pytest.raises(ValueError, match="at least one metric"):
        host.node_command(GROUP, NODE, {})
    host.receive(edge.device_death(PORTAL))
    with pytest.raises(KeyError, match="holds no DBIRTH"):
        host.device_command(GROUP, NODE, PORTAL, {"read_rate": 0.5})
    host.receive(edge.disconnect())
    with pytest.raises(KeyError, match="holds no NBIRTH"):
        host.node_command(GROUP, NODE, {"sf_dropped_records": 0})


def test_a_rebirth_can_be_asked_of_a_node_the_host_has_never_heard() -> None:
    host = online_host(make_clock())
    request = host.rebirth_request("plant-a", "press-7")
    assert request.topic == f"{NAMESPACE}/plant-a/NCMD/press-7"
    assert host.nodes() == ()


@pytest.mark.parametrize("group_id", ["", "plant/a", "plant+", "#"])
def test_a_command_is_refused_an_identifier_a_topic_cannot_carry(group_id: str) -> None:
    host = online_host(make_clock())
    with pytest.raises(ValueError, match="cannot be one level of a topic"):
        host.rebirth_request(group_id, NODE)


def test_two_hosts_given_the_same_messages_hold_the_same_state() -> None:
    def run() -> tuple[object, ...]:
        clock = make_clock()
        host, edge = born_pair(clock)
        advance(clock, 25)
        deliver(host, [edge.device_data(PORTAL, {"read_rate": 0.93, "unique_epcs": 40})])
        advance(clock, 25)
        deliver(host, [edge.node_data({"sf_dropped_records": 2}), edge.device_death(CONVEYOR)])
        return (host.nodes(), host.disconnect())

    assert run() == run()
