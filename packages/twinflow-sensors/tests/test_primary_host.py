"""The edge node's watch on its primary host application, held against a real host session.

A session given a `primary_host_id` holds its birth certificates until that
host says it is online, and leaves the server when the host says it is offline.
Each test hands the edge node the STATE messages `HostAppSession` publishes, or
one built by hand where the host of this repository never publishes it, and
reads what the edge node does. Gate VAL-GATE-SPARK-001 names the Eclipse
compatibility kit as the arbiter of the edge-node profile. These tests are the
part a unit tier can falsify without it.
"""

from __future__ import annotations

import json

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import (
    NAMESPACE,
    REBIRTH_METRIC,
    DataType,
    EdgeNodeSession,
    HostAppSession,
    MessageType,
    MetricSpec,
)

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
PORTAL = "portal-03"
HOST_ID = "scada-01"
STATE_TOPIC = f"{NAMESPACE}/STATE/{HOST_ID}"
#: 2026-01-01T00:00:00Z, so a timestamp on the wire reads as a UTC instant.
EPOCH_MS = 1_767_225_600_000

PORTAL_METRICS = (MetricSpec(name="read_rate", datatype=DataType.Float, unit="1"),)
NODE_METRICS = (MetricSpec(name="sf_dropped_records", datatype=DataType.UInt64, unit="1"),)


def make_clock() -> SimClock:
    return SimClock(tick_hz=1_000)


def advance(clock: SimClock, ms: int) -> None:
    clock.advance_to(SimInstant(int(clock.now()) + ms))


def make_edge(
    clock: SimClock, *, primary_host_id: str | None = HOST_ID, servers: tuple[str, ...] = ()
) -> EdgeNodeSession:
    return EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=clock,
        node_metrics=NODE_METRICS,
        devices={PORTAL: PORTAL_METRICS},
        epoch_ms=EPOCH_MS,
        primary_host_id=primary_host_id,
        servers=servers,
    )


def state(online: bool, timestamp: int) -> bytes:
    return json.dumps({"online": online, "timestamp": timestamp}).encode("utf-8")


def online_edge(
    clock: SimClock, at: int = EPOCH_MS, *, servers: tuple[str, ...] = ()
) -> EdgeNodeSession:
    """An edge node that is connected and has heard its primary host say it is online."""
    edge = make_edge(clock, servers=servers)
    edge.connect()
    assert edge.receive_state(STATE_TOPIC, state(True, at)) == ()
    return edge


def born_edge(
    clock: SimClock, at: int = EPOCH_MS, *, servers: tuple[str, ...] = ()
) -> EdgeNodeSession:
    edge = online_edge(clock, at, servers=servers)
    edge.node_birth()
    edge.device_birth(PORTAL)
    return edge


# ------------------------------------------------------------ the birth waits


def test_an_edge_node_with_a_primary_host_refuses_to_birth_before_it_hears_the_host() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    with pytest.raises(RuntimeError, match="has not said it is online"):
        edge.node_birth()

    assert edge.node_birth_count == 0
    assert not edge.primary_host_online


def test_an_online_state_message_releases_the_birth_sequence() -> None:
    edge = online_edge(make_clock())

    assert edge.primary_host_online
    assert edge.node_birth().message_type is MessageType.NBIRTH
    assert edge.device_birth(PORTAL).message_type is MessageType.DBIRTH


def test_the_birth_waits_on_the_state_message_a_real_host_session_publishes() -> None:
    clock = make_clock()
    host = HostAppSession(host_id=HOST_ID, clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    birth = host.birth()
    edge = make_edge(clock)
    edge.connect()

    assert edge.state_subscription == birth.topic
    assert edge.receive_state(birth.topic, birth.payload) == ()

    assert host.receive(edge.node_birth()) == ()
    assert host.node(GROUP, NODE).online


def test_an_edge_node_with_no_primary_host_births_at_once_and_reads_no_state() -> None:
    edge = make_edge(make_clock(), primary_host_id=None)
    edge.connect()

    assert edge.primary_host_id is None
    assert edge.state_subscription is None
    assert edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS)) == ()
    assert edge.is_connected
    assert edge.node_birth().message_type is MessageType.NBIRTH
    assert edge.server_walks == 0


def test_the_host_id_is_the_last_token_of_the_topic_and_another_host_is_not_heard() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    assert edge.receive_state(f"{NAMESPACE}/STATE/scada-02", state(True, EPOCH_MS)) == ()
    assert edge.receive_state(f"{NAMESPACE}/STATE/{HOST_ID}/extra", state(True, EPOCH_MS)) == ()
    assert edge.receive_state(f"other/STATE/{HOST_ID}", state(True, EPOCH_MS)) == ()

    assert not edge.primary_host_online
    with pytest.raises(RuntimeError):
        edge.node_birth()


def test_another_hosts_offline_message_does_not_move_a_publishing_edge_node() -> None:
    edge = born_edge(make_clock())

    assert edge.receive_state(f"{NAMESPACE}/STATE/scada-02", state(False, EPOCH_MS + 5)) == ()

    assert edge.is_connected
    assert edge.server_walks == 0


def test_an_offline_flag_does_not_release_the_birth() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))
    edge.connect()

    assert not edge.primary_host_online
    with pytest.raises(RuntimeError):
        edge.node_birth()


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"ONLINE",
        b"\xff\xfe",
        b"[true, 1767225600000]",
        b'{"online": "true", "timestamp": 1767225600000}',
        b'{"online": 1, "timestamp": 1767225600000}',
        b'{"online": true}',
        b'{"online": true, "timestamp": "1767225600000"}',
        b'{"online": true, "timestamp": true}',
        b'{"online": true, "timestamp": 1767225600000.5}',
        b'{"timestamp": 1767225600000}',
    ],
)
def test_a_payload_that_is_not_a_state_document_releases_nothing(payload: bytes) -> None:
    edge = make_edge(make_clock())
    edge.connect()

    assert edge.receive_state(STATE_TOPIC, payload) == ()

    assert not edge.primary_host_online
    assert edge.is_connected
    assert edge.ignored_states == 1


def test_an_online_message_older_than_the_last_state_message_is_not_taken() -> None:
    edge = make_edge(make_clock())
    edge.connect()
    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 100))
    edge.connect()

    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS + 99))

    assert not edge.primary_host_online
    assert edge.ignored_states == 1


def test_an_online_message_with_the_timestamp_of_the_last_one_is_taken() -> None:
    edge = make_edge(make_clock())
    edge.connect()
    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 100))
    edge.connect()

    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS + 100))

    assert edge.primary_host_online
    assert edge.ignored_states == 0


def test_the_first_state_message_of_a_server_is_taken_whatever_its_timestamp() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    edge.receive_state(STATE_TOPIC, state(True, 1))

    assert edge.primary_host_online


def test_a_new_connection_waits_for_the_state_message_again() -> None:
    edge = born_edge(make_clock())

    edge.connect()

    assert not edge.primary_host_online
    with pytest.raises(RuntimeError):
        edge.node_birth()


def test_a_rebirth_is_held_like_a_birth() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    with pytest.raises(RuntimeError, match="has not said it is online"):
        edge.handle_node_command({REBIRTH_METRIC: True})


def test_a_state_message_cannot_reach_a_session_that_is_not_connected() -> None:
    edge = make_edge(make_clock())

    with pytest.raises(RuntimeError, match="has not been opened"):
        edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS))


# ------------------------------------------------------------ the host leaves


def test_an_offline_message_makes_a_publishing_edge_node_publish_its_death_and_leave() -> None:
    clock = make_clock()
    edge = born_edge(clock)
    will = edge.connect().message
    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS))
    edge.node_birth()
    edge.device_birth(PORTAL)
    advance(clock, 40)

    answer = edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))

    assert [message.message_type for message in answer] == [MessageType.NDEATH]
    assert answer[0].payload.metrics[0].value == will.payload.metrics[0].value
    assert not edge.is_connected
    assert edge.server_walks == 1
    with pytest.raises(RuntimeError, match="has not been opened"):
        edge.node_data({"sf_dropped_records": 1})


def test_an_offline_message_newer_than_the_online_one_makes_the_edge_node_leave() -> None:
    edge = born_edge(make_clock(), at=EPOCH_MS)

    answer = edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 1))

    assert len(answer) == 1
    assert not edge.is_connected


def test_an_offline_message_older_than_the_online_one_is_ignored() -> None:
    edge = born_edge(make_clock(), at=EPOCH_MS + 500)

    answer = edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 499))

    assert answer == ()
    assert edge.is_connected
    assert edge.primary_host_online
    assert edge.server_walks == 0
    assert edge.ignored_states == 1
    assert edge.node_data({"sf_dropped_records": 2}).message_type is MessageType.NDATA


def test_the_death_of_a_replaced_host_session_does_not_move_the_edge_node() -> None:
    """A host that reconnects stamps a new time, and its old will arrives late."""
    clock = make_clock()
    lost = HostAppSession(host_id=HOST_ID, clock=clock, epoch_ms=EPOCH_MS)
    old_will = lost.connect().will
    lost.subscribe()
    lost.birth()
    advance(clock, 3_000)
    host = HostAppSession(host_id=HOST_ID, clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    new_birth = host.birth()
    edge = make_edge(clock)
    edge.connect()
    edge.receive_state(new_birth.topic, new_birth.payload)
    edge.node_birth()

    answer = edge.receive_state(old_will.topic, old_will.payload)

    assert answer == ()
    assert edge.is_connected


def test_an_offline_message_as_the_first_one_heard_is_taken_as_it_stands() -> None:
    edge = make_edge(make_clock())
    edge.connect()

    answer = edge.receive_state(STATE_TOPIC, state(False, 1))

    assert answer == ()
    assert not edge.is_connected
    assert edge.server_walks == 1


def test_an_edge_node_that_leaves_before_its_birth_publishes_no_death() -> None:
    edge = online_edge(make_clock())

    answer = edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))

    assert answer == ()
    assert not edge.is_connected


def test_an_edge_node_whose_host_returns_births_again_with_the_next_bdseq() -> None:
    clock = make_clock()
    edge = born_edge(clock)
    first = edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 10))[0]
    will = edge.connect().message
    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS + 20))

    birth = edge.node_birth()

    bdseq = next(metric.value for metric in birth.payload.metrics if metric.name == "bdSeq")
    assert bdseq == will.payload.metrics[0].value
    assert bdseq == first.payload.metrics[0].value + 1
    assert birth.payload.seq == 0


# ---------------------------------------------------------------- the servers


def test_a_session_names_one_server_and_starts_on_the_first_of_its_list() -> None:
    edge = make_edge(make_clock(), servers=("mqtt-a", "mqtt-b", "mqtt-c"))

    assert edge.server == "mqtt-a"
    edge.connect()
    assert edge.server == "mqtt-a"


def test_an_offline_host_sends_the_edge_node_to_the_next_server_of_its_list() -> None:
    edge = born_edge(make_clock(), servers=("mqtt-a", "mqtt-b", "mqtt-c"))

    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))

    assert not edge.is_connected
    assert edge.server == "mqtt-b"


def test_the_walk_goes_around_the_list_until_a_server_has_the_host() -> None:
    edge = make_edge(make_clock(), servers=("mqtt-a", "mqtt-b", "mqtt-c"))
    visited = []
    for _ in range(4):
        edge.connect()
        visited.append(edge.server)
        edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))

    edge.connect()
    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS))

    assert visited == ["mqtt-a", "mqtt-b", "mqtt-c", "mqtt-a"]
    assert edge.server == "mqtt-b"
    assert edge.server_walks == 4
    assert edge.node_birth().message_type is MessageType.NBIRTH


def test_a_session_with_one_server_comes_back_to_it() -> None:
    edge = born_edge(make_clock())
    before = edge.server

    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS))

    assert edge.server == before
    assert edge.server_walks == 1


def test_each_server_keeps_its_own_state_timestamps() -> None:
    """A host stamps each server with the time it connected there.

    The edge node leaves the first server on a late timestamp and finds the
    host online on the second with an earlier one. That earlier time is the
    newest the second server has, so it is taken.
    """
    edge = born_edge(make_clock(), at=EPOCH_MS + 9_000, servers=("mqtt-a", "mqtt-b"))
    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 9_000))
    edge.connect()

    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS + 100))

    assert edge.server == "mqtt-b"
    assert edge.primary_host_online
    assert edge.ignored_states == 0


def test_a_server_remembers_its_timestamps_when_the_session_comes_back() -> None:
    edge = born_edge(make_clock(), at=EPOCH_MS + 500, servers=("mqtt-a", "mqtt-b"))
    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 500))
    edge.connect()
    edge.receive_state(STATE_TOPIC, state(False, EPOCH_MS + 100))
    edge.connect()
    assert edge.server == "mqtt-a"

    edge.receive_state(STATE_TOPIC, state(True, EPOCH_MS + 499))

    assert not edge.primary_host_online
    assert edge.ignored_states == 1


def test_a_connection_list_that_repeats_a_server_is_refused() -> None:
    with pytest.raises(ValueError, match="more than once"):
        make_edge(make_clock(), servers=("mqtt-a", "mqtt-b", "mqtt-a"))


def test_a_connection_list_with_an_unnamed_server_is_refused() -> None:
    with pytest.raises(ValueError, match="needs a label"):
        make_edge(make_clock(), servers=("mqtt-a", ""))


@pytest.mark.parametrize("host_id", ["", "scada/01", "scada+01", "scada#01"])
def test_a_primary_host_id_that_mqtt_cannot_carry_is_refused(host_id: str) -> None:
    with pytest.raises(ValueError):
        make_edge(make_clock(), primary_host_id=host_id)


# ------------------------------------------------------------- the same twice


def test_two_sessions_given_the_same_state_messages_end_in_the_same_place() -> None:
    script = [
        (True, EPOCH_MS + 10),
        (False, EPOCH_MS + 5),
        (False, EPOCH_MS + 10),
        (True, EPOCH_MS + 7),
        (False, EPOCH_MS + 7),
        (True, EPOCH_MS + 30),
    ]

    def run() -> tuple[str, bool, int, int]:
        edge = make_edge(make_clock(), servers=("mqtt-a", "mqtt-b"))
        for online, timestamp in script:
            if not edge.is_connected:
                edge.connect()
            edge.receive_state(STATE_TOPIC, state(online, timestamp))
        return edge.server, edge.primary_host_online, edge.server_walks, edge.ignored_states

    assert run() == run()
    assert run() == ("mqtt-a", True, 2, 1)
