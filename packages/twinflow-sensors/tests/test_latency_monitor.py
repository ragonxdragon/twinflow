"""The monitor that tells a slow uplink from the arrivals alone.

docs/design/variability-and-faults.md C.4 names two detectors for fault
class F-NET-LATENCY: a latency SLO chart and a percentile monitor. A
`LatencyMonitor` is both. The first half holds each reading on messages
written by hand. The second half sends messages a second apart through a
`LatencyPath` and holds what the monitor made of a fault that moves the tail
and leaves the median where it was.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    LATENCY_MODE_ID,
    FaultInstance,
    LatencyAlarm,
    LatencyCounts,
    LatencyMonitor,
    LatencyObservation,
    LatencyPath,
    Message,
    MessageType,
    Payload,
    TransportFaultError,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
INSTANCE = "F-NET-LATENCY.0001"


def msg(sent_ms: int, kind: MessageType = MessageType.DDATA, node: str = NODE) -> Message:
    """A message stamped `sent_ms` milliseconds into the run."""
    of_device = kind in (MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH)
    topic = f"spBv1.0/{GROUP}/{kind}/{node}" + ("/m01-vib" if of_device else "")
    return Message(topic, kind, Payload(EPOCH_MS + sent_ms, (), 0), 0, False)


def monitor(window: int = 4, quantile: float = 0.5, limit_s: float = 0.1) -> LatencyMonitor:
    return LatencyMonitor(window=window, quantile=quantile, limit_s=limit_s, epoch_ms=EPOCH_MS)


def watch(watcher: LatencyMonitor, latencies_ms: list[int]) -> list[LatencyObservation]:
    """A message every ten seconds, each arriving the given milliseconds after its stamp."""
    seen = [
        watcher.observe(index * 10 + late / 1_000, msg(index * 10_000))
        for index, late in enumerate(latencies_ms)
    ]
    assert all(one is not None for one in seen)
    return [one for one in seen if one is not None]


def nearest_rank(values: list[float], quantile: float) -> float:
    """The least value that a share `quantile` of the values is at or under, by counting."""
    ordered = sorted(values)
    for value in ordered:
        if sum(other <= value for other in ordered) / len(ordered) >= quantile:
            return value
    raise AssertionError("a quantile of at most 1 has a nearest rank")


# The design row.


def test_the_two_readings_are_the_detectors_the_design_names_for_the_class():
    (row,) = [
        line
        for line in FAULT_DESIGN.read_text(encoding="utf-8").splitlines()
        if line.startswith("| F-NET-LATENCY ")
    ]
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]

    assert cells[6] == "latency SLO chart, percentile monitor"
    (seen,) = watch(monitor(), [40])
    assert {"percentile_s", "within"} <= set(LatencyObservation.__slots__)
    assert (seen.percentile_s, seen.within) == (pytest.approx(0.04), 1.0)


# The latency of one arrival.


def test_the_latency_is_the_arrival_less_the_source_timestamp():
    watcher = monitor()

    seen = watcher.observe(12.25, msg(12_000))

    assert seen is not None
    assert seen.latency_s == pytest.approx(0.25)
    assert (seen.arrival, seen.at_s, seen.group_id, seen.edge_node_id) == (0, 12.25, GROUP, NODE)


def test_the_epoch_is_taken_off_the_source_timestamp():
    plain = LatencyMonitor(window=4, quantile=0.5, limit_s=0.1)
    bare = Message(f"spBv1.0/{GROUP}/NDATA/{NODE}", MessageType.NDATA, Payload(5_000, ()), 0, False)

    seen = plain.observe(5.5, bare)

    assert seen is not None
    assert seen.latency_s == 0.5


def test_a_source_timestamp_after_the_arrival_gives_a_latency_below_zero():
    (seen,) = [monitor().observe(1.0, msg(1_200))]

    assert seen is not None
    assert seen.latency_s == pytest.approx(-0.2)
    assert seen.within == 1.0


# The percentile and the share within the limit.


@pytest.mark.parametrize(
    ("quantile", "expected_ms"),
    [(0.2, 10), (0.21, 20), (0.5, 30), (0.8, 40), (0.81, 50), (0.99, 50), (1.0, 50)],
)
def test_the_percentile_is_the_nearest_rank_of_the_window(quantile, expected_ms):
    watcher = monitor(window=5, quantile=quantile)

    seen = watch(watcher, [30, 50, 10, 40, 20])

    assert seen[-1].percentile_s == pytest.approx(expected_ms / 1_000)


def test_the_share_within_the_limit_counts_a_latency_at_the_limit_as_within():
    watcher = monitor(window=4, quantile=0.5, limit_s=0.25)

    seen = [watcher.observe(at_s, msg(sent_ms)) for at_s, sent_ms in [(1.25, 1_000), (2.5, 2_000)]]

    assert [one.latency_s for one in seen if one is not None] == [0.25, 0.5]
    assert [one.within for one in seen if one is not None] == [1.0, 0.5]


def test_a_window_that_is_not_full_is_read_over_the_arrivals_it_holds():
    seen = watch(monitor(window=4, quantile=0.5), [300, 50, 200])

    assert [one.percentile_s for one in seen] == pytest.approx([0.3, 0.05, 0.2])
    assert [one.within for one in seen] == pytest.approx([0.0, 0.5, 1 / 3])


def test_the_window_holds_the_last_arrivals_and_lets_the_older_ones_go():
    seen = watch(monitor(window=3, quantile=1.0), [900, 10, 20, 30, 40])

    assert [one.percentile_s for one in seen] == pytest.approx([0.9, 0.9, 0.9, 0.03, 0.04])
    assert [one.within for one in seen] == pytest.approx([0.0, 0.5, 2 / 3, 1.0, 1.0])


def test_two_equal_latencies_leave_the_window_one_at_a_time():
    seen = watch(monitor(window=2, quantile=1.0), [500, 500, 10, 20])

    assert [one.percentile_s for one in seen] == pytest.approx([0.5, 0.5, 0.5, 0.02])


LATENCIES_MS = st.lists(st.integers(min_value=0, max_value=2_000), min_size=1, max_size=40)


@given(
    latencies_ms=LATENCIES_MS,
    window=st.integers(min_value=1, max_value=12),
    quantile=st.floats(min_value=0.001, max_value=1.0),
)
def test_the_percentile_is_the_nearest_rank_of_the_last_window_by_counting(
    latencies_ms, window, quantile
):
    watcher = LatencyMonitor(window=window, quantile=quantile, limit_s=0.5, epoch_ms=EPOCH_MS)

    seen = watch(watcher, latencies_ms)

    for index, one in enumerate(seen):
        held = [other.latency_s for other in seen[max(0, index + 1 - window) : index + 1]]
        assert one.percentile_s == nearest_rank(held, quantile)
        assert one.within == sum(value <= 0.5 for value in held) / len(held)


@given(
    latencies_ms=LATENCIES_MS,
    window=st.integers(min_value=1, max_value=12),
    quantile=st.floats(min_value=0.001, max_value=1.0),
    limit_ms=st.integers(min_value=1, max_value=2_000),
)
def test_the_percentile_is_over_the_limit_exactly_when_the_share_within_is_below_the_quantile(
    latencies_ms, window, quantile, limit_ms
):
    limit_s = limit_ms / 1_000
    watcher = LatencyMonitor(window=window, quantile=quantile, limit_s=limit_s, epoch_ms=EPOCH_MS)

    for one in watch(watcher, latencies_ms):
        assert (one.percentile_s > limit_s) == (one.within < quantile)


# The alarm.


def test_an_alarm_is_raised_when_the_percentile_of_a_full_window_goes_over_the_limit():
    watcher = monitor(window=4, quantile=0.5, limit_s=0.1)

    seen = watch(watcher, [20, 30, 150, 160, 170])

    # Two of four within the limit is the half the objective asks for. One
    # of four is not.
    assert [one.alarm for one in seen[:4]] == [None, None, None, None]
    assert seen[3].within == 0.5
    assert seen[4].alarm == LatencyAlarm(
        at_s=seen[4].at_s,
        group_id=GROUP,
        edge_node_id=NODE,
        percentile_s=seen[4].percentile_s,
        within=0.25,
        window=4,
        quantile=0.5,
        limit_s=0.1,
        # The window is the last four arrivals, and the first has left it.
        since_s=seen[1].at_s,
    )
    assert seen[4].percentile_s == pytest.approx(0.15)
    assert watcher.counts(GROUP, NODE) == LatencyCounts(5, 3, 1, True)


def test_no_alarm_is_raised_before_the_window_is_full():
    watcher = monitor(window=4, quantile=0.5, limit_s=0.1)

    seen = watch(watcher, [900, 900, 900])

    assert [one.alarm for one in seen] == [None, None, None]
    assert all(one.percentile_s > 0.1 for one in seen)
    assert watcher.counts(GROUP, NODE) == LatencyCounts(3, 3, 0, False)


def test_one_alarm_is_raised_until_the_percentile_is_back_at_or_under_the_limit():
    watcher = monitor(window=2, quantile=1.0, limit_s=0.1)

    seen = watch(watcher, [10, 500, 500, 500, 10, 10, 500, 10, 10, 500])

    raised = [index for index, one in enumerate(seen) if one.alarm is not None]
    # Over at the second arrival and held over through the fifth. Back under
    # at the sixth, and over again at the seventh and the tenth.
    assert raised == [1, 6, 9]
    assert watcher.counts(GROUP, NODE) == LatencyCounts(10, 5, 3, True)


def test_a_percentile_at_the_limit_raises_no_alarm():
    watcher = monitor(window=2, quantile=1.0, limit_s=0.25)

    seen = [watcher.observe(at_s, msg(sent_ms)) for at_s, sent_ms in [(1.25, 1_000), (2.25, 2_000)]]

    assert [one.alarm for one in seen if one is not None] == [None, None]
    assert [one.percentile_s for one in seen if one is not None] == [0.25, 0.25]


def test_a_monitor_says_what_it_was_given():
    watcher = monitor(window=7, quantile=0.9, limit_s=0.2)

    assert (watcher.window, watcher.quantile, watcher.limit_s) == (7, 0.9, 0.2)


# Which messages are judged, and whose they are.


@pytest.mark.parametrize(
    "kind", [MessageType.NBIRTH, MessageType.DBIRTH, MessageType.NDATA, MessageType.DDATA]
)
def test_a_birth_and_a_data_message_are_judged(kind):
    watcher = monitor()

    seen = watcher.observe(3.05, msg(3_000, kind=kind))

    assert seen is not None
    assert seen.latency_s == pytest.approx(0.05)


def test_a_state_message_and_a_command_are_not_judged_or_counted():
    watcher = monitor()
    state = Message("spBv1.0/STATE/scada-01", MessageType.STATE, Payload(0, ()), 1, True)

    assert watcher.observe(0.0, state) is None
    assert watcher.observe(1.0, msg(0, kind=MessageType.NCMD)) is None
    assert watcher.observe(2.0, msg(0, kind=MessageType.DCMD)) is None
    assert watcher.counts(GROUP, NODE) == LatencyCounts(0, 0, 0, False)


def test_a_node_death_composed_long_before_it_is_published_is_not_judged():
    watcher = monitor(window=1, quantile=1.0, limit_s=0.1)

    # The will was stamped at the connection, an hour before the server
    # published it.
    assert watcher.observe(3_600.0, msg(0, kind=MessageType.NDEATH)) is None
    assert watcher.counts(GROUP, NODE) == LatencyCounts(0, 0, 0, False)


def test_each_edge_node_has_its_own_window():
    watcher = monitor(window=2, quantile=1.0, limit_s=0.1)

    slow = [watcher.observe(index + 0.5, msg(index * 1_000)) for index in range(2)]
    quick = [watcher.observe(index + 0.01, msg(index * 1_000, node="line-02")) for index in (2, 3)]

    assert [one.alarm is not None for one in slow if one is not None] == [False, True]
    assert [one.alarm for one in quick if one is not None] == [None, None]
    assert [one.arrival for one in quick if one is not None] == [0, 1]
    assert watcher.counts(GROUP, NODE) == LatencyCounts(2, 2, 1, True)
    assert watcher.counts(GROUP, "line-02") == LatencyCounts(2, 0, 0, False)
    assert watcher.counts(GROUP, "line-03") == LatencyCounts(0, 0, 0, False)


# What a monitor refuses.


@pytest.mark.parametrize("window", [0, -3, 2.0, True])
def test_a_window_is_a_whole_number_of_one_arrival_or_more(window):
    with pytest.raises(TransportFaultError, match="window"):
        LatencyMonitor(window=window, quantile=0.5, limit_s=0.1)


@pytest.mark.parametrize("quantile", [0.0, -0.1, 1.5, True, "0.5", float("nan")])
def test_a_quantile_is_above_zero_and_at_most_one(quantile):
    with pytest.raises(TransportFaultError, match="quantile"):
        LatencyMonitor(window=4, quantile=quantile, limit_s=0.1)


@pytest.mark.parametrize("limit_s", [0.0, -0.1, True, "0.1", float("inf"), float("nan")])
def test_a_limit_is_a_finite_number_of_seconds_above_zero(limit_s):
    with pytest.raises(TransportFaultError, match="limit"):
        LatencyMonitor(window=4, quantile=0.5, limit_s=limit_s)


@pytest.mark.parametrize("epoch_ms", [1.5, True, "0"])
def test_an_epoch_is_a_whole_number_of_milliseconds(epoch_ms):
    with pytest.raises(TransportFaultError, match="epoch"):
        LatencyMonitor(window=4, quantile=0.5, limit_s=0.1, epoch_ms=cast(Any, epoch_ms))


def test_an_arrival_that_goes_back_in_time_is_refused():
    watcher = monitor()
    watcher.observe(10.0, msg(10_000))

    with pytest.raises(TransportFaultError, match="time order"):
        watcher.observe(9.0, msg(9_000))
    with pytest.raises(TransportFaultError, match="finite"):
        watcher.observe(float("inf"), msg(11_000))

    assert watcher.counts(GROUP, NODE).arrivals == 1


def test_a_topic_too_short_to_name_an_edge_node_is_refused():
    short = Message("spBv1.0/DDATA", MessageType.DDATA, Payload(EPOCH_MS, ()), 0, False)

    with pytest.raises(TransportFaultError, match="not the topic"):
        monitor().observe(0.0, short)


# A long run through a path, with a monitor of the median and one of the tail.

#: A window of 500 arrivals, and the two limits, are this file's numbers.
WINDOW = 500
MEDIAN_LIMIT_S = 0.020
TAIL_LIMIT_S = 0.150
ONSET_S = 5_000.0
CLEAR_S = 15_000.0


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _fault(median_multiplier: float, sigma_log_delta: float, ramp_h: float = 0.0) -> FaultInstance:
    return FaultInstance(
        INSTANCE,
        LATENCY_MODE_ID,
        ONSET_S,
        CLEAR_S,
        (
            ("median_multiplier", median_multiplier),
            ("ramp_h", ramp_h),
            ("sigma_log_delta", sigma_log_delta),
        ),
    )


def _long_run(faults: list[FaultInstance], count: int = 20_000):
    """Messages a second apart through a path: what each of two monitors saw."""
    path = LatencyPath(NODE, _streams, faults=faults)
    median = LatencyMonitor(window=WINDOW, quantile=0.5, limit_s=MEDIAN_LIMIT_S, epoch_ms=EPOCH_MS)
    tail = LatencyMonitor(window=WINDOW, quantile=0.99, limit_s=TAIL_LIMIT_S, epoch_ms=EPOCH_MS)
    seen_median: list[LatencyObservation] = []
    seen_tail: list[LatencyObservation] = []
    for index in range(count):
        delivery = path.send(float(index), msg(index * 1_000))
        for watcher, seen in ((median, seen_median), (tail, seen_tail)):
            one = watcher.observe(delivery.arrived_s, delivery.message)
            assert one is not None
            assert one.latency_s == pytest.approx(delivery.arrived_s - delivery.sent_s)
            seen.append(one)
    return seen_median, seen_tail


def _alarms(seen: list[LatencyObservation]) -> list[LatencyAlarm]:
    return [one.alarm for one in seen if one.alarm is not None]


def _full(seen: list[LatencyObservation]) -> list[float]:
    return [one.percentile_s for one in seen[WINDOW - 1 :]]


def test_a_clean_path_raises_no_alarm_from_either_monitor():
    seen_median, seen_tail = _long_run([])

    assert _alarms(seen_median) == []
    assert _alarms(seen_tail) == []
    # The most either reading showed over the run, in milliseconds.
    assert round(1_000 * max(_full(seen_median)), 1) == 16.6
    assert round(1_000 * max(_full(seen_tail)), 1) == 98.5


def test_a_fault_of_the_tail_alone_is_caught_by_the_tail_monitor_and_missed_by_the_median():
    seen_median, seen_tail = _long_run([_fault(1.0, 0.6)])

    # The median of a window never goes far from where a clean path has it.
    assert _alarms(seen_median) == []
    assert round(1_000 * max(_full(seen_median)), 1) == 17.2
    # The 99th percentile goes over the limit 96 seconds after the onset and
    # is over it until the window has left the fault behind.
    (alarm,) = _alarms(seen_tail)
    assert round(alarm.at_s - ONSET_S, 1) == 96.4
    assert alarm.percentile_s > TAIL_LIMIT_S
    assert alarm.within < 0.99
    inside = [one.percentile_s for one in seen_tail if alarm.at_s <= one.at_s < CLEAR_S]
    assert min(inside) > TAIL_LIMIT_S
    assert seen_tail[-1].percentile_s <= TAIL_LIMIT_S


def test_a_fault_of_the_median_is_caught_by_both_monitors():
    seen_median, seen_tail = _long_run([_fault(4.0, 0.0)])

    (of_median,) = _alarms(seen_median)
    (of_tail,) = _alarms(seen_tail)
    # Seconds from the onset to each alarm, with a message a second. Six
    # slow messages in five hundred take the tail over, and the median waits
    # for half a window to be over its limit.
    assert round(of_tail.at_s - ONSET_S, 1) == 60.2
    assert round(of_median.at_s - ONSET_S, 1) == 124.0
    assert (of_tail.within, of_median.within) == (0.988, 0.498)


def _since_onset(seen: list[LatencyObservation]) -> list[float]:
    return [round(alarm.at_s - ONSET_S, 1) for alarm in _alarms(seen)]


def test_under_a_ramp_of_half_an_hour_the_median_monitor_is_first():
    seen_median, seen_tail = _long_run([_fault(4.0, 0.0, ramp_h=0.5)])

    # A step is caught by the tail monitor first, 60 seconds in. A ramp is
    # caught by the median monitor first, at about a quarter of the ramp,
    # and by the tail monitor at about four tenths of it.
    assert _since_onset(seen_median) == [473.0]
    assert _since_onset(seen_tail) == [768.2]


def test_a_ramp_of_the_tail_alone_is_caught_half_way_up():
    seen_median, seen_tail = _long_run([_fault(1.0, 0.6, ramp_h=0.5)])

    assert _since_onset(seen_median) == []
    assert _since_onset(seen_tail) == [913.2]


def test_a_ramp_of_two_hours_makes_each_monitor_alarm_more_than_once():
    seen_median, seen_tail = _long_run([_fault(4.0, 0.0, ramp_h=2.0)])

    # The percentile of a window climbs through its limit slowly, so it goes
    # over, comes back under, and goes over again.
    assert _since_onset(seen_median) == [885.0, 930.0, 939.0, 953.0]
    assert _since_onset(seen_tail) == [2627.2, 3124.2, 3129.2]
    seen_median, seen_tail = _long_run([_fault(1.0, 0.6, ramp_h=2.0)])
    assert _since_onset(seen_median) == []
    assert _since_onset(seen_tail) == [3463.2, 3800.2, 4727.2, 5439.2]


def test_the_same_seed_gives_the_same_alarms():
    first = _alarms(_long_run([_fault(1.0, 0.6)], count=8_000)[1])
    again = _alarms(_long_run([_fault(1.0, 0.6)], count=8_000)[1])

    assert first == again != []
