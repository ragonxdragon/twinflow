"""The monitor that tells out-of-order delivery from the arrivals alone.

docs/design/variability-and-faults.md C.4 names two detectors for fault
class F-NET-REORDER: a monotone source timestamp counter and a reorder rate
monitor. The first half holds each count on messages written by hand. The
second half runs an edge node of catalog devices through a `ReorderPath` and
holds what the monitor saw against the answer key of the path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    REORDER_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DeliveredMessage,
    FaultInstance,
    Message,
    MessageType,
    Payload,
    ReorderAlarm,
    ReorderBasis,
    ReorderCounts,
    ReorderMonitor,
    ReorderObservation,
    ReorderPath,
    SampleContext,
    SensorCatalog,
    SparkplugIds,
    TransportFaultError,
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


def msg(
    seq: int | None,
    timestamp: int = 0,
    kind: MessageType = MessageType.DDATA,
    node: str = NODE,
) -> Message:
    of_device = kind in (MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH)
    topic = f"spBv1.0/{GROUP}/{kind}/{node}" + ("/m01-vib" if of_device else "")
    return Message(topic, kind, Payload(EPOCH_MS + timestamp, (), seq), 0, False)


def monitor(
    basis: ReorderBasis = ReorderBasis.SEQ, window: int = 4, alarm_rate: float = 0.5
) -> ReorderMonitor:
    return ReorderMonitor(basis=basis, window=window, alarm_rate=alarm_rate)


def watch(watcher: ReorderMonitor, messages: list[Message]) -> list[ReorderObservation]:
    seen = [watcher.observe(float(index), one) for index, one in enumerate(messages)]
    assert all(one is not None for one in seen)
    return [one for one in seen if one is not None]


# The two counts.


def test_arrivals_in_the_order_they_were_sent_are_behind_nothing():
    watcher = monitor()

    seen = watch(watcher, [msg(seq, timestamp=seq * 10) for seq in range(6)])

    assert [one.arrival for one in seen] == [0, 1, 2, 3, 4, 5]
    assert not any(one.behind_seq or one.behind_timestamp for one in seen)
    assert all((one.group_id, one.edge_node_id) == (GROUP, NODE) for one in seen)
    assert watcher.counts(GROUP, NODE) == ReorderCounts(6, 0, 0, 0, False)


def test_a_message_whose_seq_is_behind_one_already_taken_is_counted():
    watcher = monitor()

    seen = watch(watcher, [msg(seq) for seq in (0, 1, 3, 2, 4)])

    assert [one.behind_seq for one in seen] == [False, False, False, True, False]
    assert watcher.counts(GROUP, NODE).behind_seq == 1


def test_a_seq_that_starts_again_at_zero_is_not_behind():
    watcher = monitor()

    seen = watch(watcher, [msg(seq) for seq in (254, 255, 0, 1, 255, 2)])

    assert [one.behind_seq for one in seen] == [False, False, False, False, True, False]


def test_a_node_birth_starts_the_count_of_seq_again():
    watcher = monitor()
    messages = [msg(200), msg(201), msg(0, kind=MessageType.NBIRTH), msg(1), msg(2)]

    seen = watch(watcher, messages)

    assert not any(one.behind_seq for one in seen)


def test_a_node_death_is_not_judged_and_ends_the_count_of_seq():
    watcher = monitor()
    watch(watcher, [msg(5), msg(6)])

    assert watcher.observe(2.0, msg(None, kind=MessageType.NDEATH)) is None
    # With no birth since the death there is no front to be behind.
    after = watcher.observe(3.0, msg(2))

    assert after is not None
    assert not after.behind_seq
    assert watcher.counts(GROUP, NODE).arrivals == 3


def test_a_source_timestamp_before_one_already_taken_is_counted():
    watcher = monitor()

    seen = watch(watcher, [msg(seq, timestamp=at) for seq, at in enumerate((10, 20, 15, 20, 30))])

    assert [one.behind_timestamp for one in seen] == [False, False, True, False, False]
    assert watcher.counts(GROUP, NODE).behind_timestamp == 1


def test_two_messages_of_one_timestamp_that_change_places_show_in_seq_alone():
    watcher = monitor()

    seen = watch(watcher, [msg(0, timestamp=10), msg(2, timestamp=10), msg(1, timestamp=10)])

    assert [one.behind_seq for one in seen] == [False, False, True]
    assert [one.behind_timestamp for one in seen] == [False, False, False]


def test_a_state_message_and_a_command_are_not_judged_or_counted():
    watcher = monitor()
    state = Message("spBv1.0/STATE/scada-01", MessageType.STATE, Payload(0, ()), 1, True)

    assert watcher.observe(0.0, state) is None
    assert watcher.observe(1.0, msg(0, kind=MessageType.NCMD)) is None
    assert watcher.observe(2.0, msg(0, kind=MessageType.DCMD)) is None
    assert watcher.counts(GROUP, NODE) == ReorderCounts(0, 0, 0, 0, False)


def test_each_edge_node_is_counted_apart():
    watcher = monitor()
    messages = [msg(0), msg(0, node="line-02"), msg(2), msg(1, node="line-02"), msg(1)]

    seen = watch(watcher, messages)

    assert [(one.edge_node_id, one.arrival, one.behind_seq) for one in seen] == [
        ("line-01", 0, False),
        ("line-02", 0, False),
        ("line-01", 1, False),
        ("line-02", 1, False),
        ("line-01", 2, True),
    ]
    assert watcher.counts(GROUP, "line-02").behind_seq == 0
    assert watcher.counts(GROUP, "line-09") == ReorderCounts(0, 0, 0, 0, False)


# The rate monitor.


def test_an_alarm_is_raised_when_the_share_of_a_full_window_reaches_the_limit():
    watcher = monitor(window=4, alarm_rate=0.5)
    # Arrival 2 and arrival 4 are behind: the last four arrivals hold both at arrival 4.
    messages = [msg(seq) for seq in (0, 2, 1, 4, 3, 5)]

    seen = watch(watcher, messages)

    assert [one.behind_seq for one in seen] == [False, False, True, False, True, False]
    assert [one.alarm is not None for one in seen] == [False, False, False, False, True, False]
    # The window is the last four arrivals, so the alarm rests on 1 s to 4 s.
    assert seen[4].alarm == ReorderAlarm(4.0, GROUP, NODE, 0.5, 4, ReorderBasis.SEQ, since_s=1.0)
    assert watcher.counts(GROUP, NODE) == ReorderCounts(6, 2, 0, 1, True)


def test_no_alarm_is_raised_before_the_window_is_full():
    watcher = monitor(window=4, alarm_rate=0.5)

    seen = watch(watcher, [msg(seq) for seq in (1, 0, 3)])

    assert [one.behind_seq for one in seen] == [False, True, False]
    assert not any(one.alarm for one in seen)


def test_one_alarm_is_raised_until_the_share_has_fallen_below_the_limit():
    watcher = monitor(window=2, alarm_rate=0.5)
    # Behind at arrivals 1, 3, 8.
    messages = [msg(seq) for seq in (1, 0, 3, 2, 4, 5, 6, 8, 7)]

    seen = watch(watcher, messages)

    assert [one.behind_seq for one in seen] == [
        False,
        True,
        False,
        True,
        False,
        False,
        False,
        False,
        True,
    ]
    # The share stays at the limit from arrival 1 to arrival 4, falls to zero
    # at arrival 5, and reaches the limit again at arrival 8.
    assert [index for index, one in enumerate(seen) if one.alarm] == [1, 8]
    assert watcher.counts(GROUP, NODE).alarms == 2


def test_the_rate_follows_the_basis_the_monitor_was_given():
    by_seq = monitor(ReorderBasis.SEQ, window=2, alarm_rate=0.5)
    by_timestamp = monitor(ReorderBasis.SOURCE_TIMESTAMP, window=2, alarm_rate=0.5)
    # One timestamp throughout, so only the seq shows the change of places.
    messages = [msg(seq, timestamp=10) for seq in (0, 2, 1)]

    assert [one.alarm is not None for one in watch(by_seq, messages)] == [False, False, True]
    assert not any(one.alarm for one in watch(by_timestamp, messages))
    assert by_timestamp.basis is ReorderBasis.SOURCE_TIMESTAMP


# What a monitor refuses.


@pytest.mark.parametrize("window", [0, -3, 2.0, True])
def test_a_window_is_a_whole_number_of_one_arrival_or_more(window):
    with pytest.raises(TransportFaultError, match="window"):
        ReorderMonitor(basis=ReorderBasis.SEQ, window=window, alarm_rate=0.5)


@pytest.mark.parametrize("alarm_rate", [0.0, -0.1, 1.5, True, "0.5"])
def test_an_alarm_limit_is_a_share_above_zero_and_at_most_one(alarm_rate):
    with pytest.raises(TransportFaultError, match="share"):
        ReorderMonitor(basis=ReorderBasis.SEQ, window=4, alarm_rate=alarm_rate)


def test_a_basis_is_one_of_the_two():
    with pytest.raises(ValueError, match="arrival_order"):
        ReorderMonitor(basis=cast(Any, "arrival_order"), window=4, alarm_rate=0.5)


def test_an_arrival_that_goes_back_in_time_is_refused():
    watcher = monitor()
    watcher.observe(10.0, msg(0))

    with pytest.raises(TransportFaultError, match="time order"):
        watcher.observe(9.0, msg(1))
    with pytest.raises(TransportFaultError, match="finite"):
        watcher.observe(float("inf"), msg(1))

    assert watcher.counts(GROUP, NODE).arrivals == 1


# A day of an edge node, with the monitor on the far side of the path.


class Streams:
    """The generator of a named stream of one seed."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed

    def __call__(self, stream: str) -> Any:
        return generator_for(stream, base_seed=self._seed)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(SHIPPED)


def _fault() -> FaultInstance:
    return FaultInstance(
        INSTANCE,
        REORDER_MODE_ID,
        6 * HOUR,
        18 * HOUR,
        (("max_displacement", 2), ("reorder_p", 0.4)),
    )


def _day(catalog: SensorCatalog, watcher: ReorderMonitor, *, flush_each_step: bool):
    """A day of six vibration sensors: each delivery with what the monitor made of it."""
    clock = SimClock(tick_hz=1_000)
    streams = Streams()
    devices = [
        CatalogDevice(
            catalog.entry(VIBRATION),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            streams,
        )
        for motor in range(1, 7)
    ]
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
    path = ReorderPath([_fault()], Streams())
    pairs: list[tuple[DeliveredMessage, ReorderObservation]] = []

    def hear(deliveries: tuple[DeliveredMessage, ...]) -> None:
        for delivery in deliveries:
            seen = watcher.observe(delivery.arrived_s, delivery.message)
            assert seen is not None
            pairs.append((delivery, seen))

    node.session.connect()
    for birth in node.births():
        hear(path.send(0.0, birth))
    for step in range(97):
        at_s = step * QUARTER
        clock.advance_to(SimInstant(int(at_s * 1_000)))
        taken = node.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        for one in taken.messages:
            hear(path.send(at_s, one))
        if flush_each_step:
            hear(path.flush())
    hear(path.flush())
    return path, pairs


@pytest.mark.parametrize("flush_each_step", [True, False])
def test_the_seq_count_is_the_answer_key_of_the_path(catalog, flush_each_step):
    watcher = monitor(window=30, alarm_rate=0.1)

    path, pairs = _day(catalog, watcher, flush_each_step=flush_each_step)

    assert path.reordered > 0
    assert [seen.behind_seq for _, seen in pairs] == [delivery.late for delivery, _ in pairs]
    assert watcher.counts(GROUP, NODE).behind_seq == path.reordered == len(path.ground_truth())


def test_the_timestamp_count_misses_every_message_late_inside_one_step(catalog):
    watcher = monitor(ReorderBasis.SOURCE_TIMESTAMP, window=30, alarm_rate=0.1)

    path, pairs = _day(catalog, watcher, flush_each_step=True)

    # Flushed at the end of its step, a late message is overtaken only by
    # messages of its own instant, which carry its own timestamp.
    assert path.reordered > 0
    assert watcher.counts(GROUP, NODE).behind_timestamp == 0
    assert watcher.counts(GROUP, NODE).alarms == 0
    assert not any(seen.alarm for _, seen in pairs)


def test_the_timestamp_count_is_right_about_each_message_it_counts(catalog):
    watcher = monitor(ReorderBasis.SOURCE_TIMESTAMP, window=30, alarm_rate=0.1)

    path, pairs = _day(catalog, watcher, flush_each_step=False)

    counted = [delivery for delivery, seen in pairs if seen.behind_timestamp]
    # A message carried into the next step arrives after messages of a later
    # timestamp. One late inside its own step still does not show.
    assert 0 < len(counted) < path.reordered
    assert all(delivery.late for delivery in counted)
    assert all(delivery.arrived_s > delivery.sent_s for delivery in counted)


def test_the_rate_monitor_alarms_inside_the_fault_and_not_outside_it(catalog):
    watcher = monitor(window=30, alarm_rate=0.1)

    path, pairs = _day(catalog, watcher, flush_each_step=True)

    alarms = [seen.alarm for _, seen in pairs if seen.alarm is not None]
    first_late = min(record["arrived_s"] for record in path.ground_truth())
    assert alarms
    assert all(6 * HOUR <= alarm.at_s < 18 * HOUR + 5 * QUARTER for alarm in alarms)
    assert alarms[0].at_s >= first_late
    assert alarms[0].rate >= 0.1
    assert not watcher.counts(GROUP, NODE).in_alarm


def test_a_clean_path_raises_no_alarm(catalog):
    watcher = monitor(window=30, alarm_rate=0.1)
    clock = SimClock(tick_hz=1_000)
    device = CatalogDevice(
        catalog.entry(VIBRATION),
        SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id="m01-vib"),
        Streams(),
    )
    node = CatalogEdgeNode(GROUP, NODE, [device], clock=clock, epoch_ms=EPOCH_MS)
    path = ReorderPath()
    node.session.connect()
    messages = list(node.births())
    for step in range(97):
        clock.advance_to(SimInstant(int(step * QUARTER * 1_000)))
        context = SampleContext(at_s=step * QUARTER, state="running", environment=18.0)
        messages.extend(node.sample(context).messages)

    for index, one in enumerate(messages):
        for delivery in path.send(float(index), one):
            seen = watcher.observe(delivery.arrived_s, delivery.message)
            assert seen is not None
            assert not seen.behind_seq and not seen.behind_timestamp and seen.alarm is None

    assert watcher.counts(GROUP, NODE) == ReorderCounts(len(messages), 0, 0, 0, False)
