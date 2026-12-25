"""The two monitors that tell a lost connection and a crash loop from the arrivals.

docs/design/variability-and-faults.md C.4 names a message-gap monitor among
the detectors of fault class F-DEV-DROP and a births-per-hour chart among
those of F-DEV-CRASHLOOP. `MessageGapMonitor` and `BirthRateMonitor` are
those two. This file holds each on messages written by hand.
`tests/test_connection_detection.py`, at the root of the repository, runs
them on an edge node and scores the alarms.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.sensors import (
    BirthObservation,
    BirthRateAlarm,
    BirthRateCounts,
    BirthRateMonitor,
    ConnectionFaultError,
    Message,
    MessageGapAlarm,
    MessageGapCounts,
    MessageGapMonitor,
    MessageType,
    Payload,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000


def msg(kind: MessageType = MessageType.DDATA, node: str = NODE) -> Message:
    of_device = kind in (MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH)
    topic = f"spBv1.0/{GROUP}/{kind}/{node}" + ("/m01-vib" if of_device else "")
    return Message(topic, kind, Payload(EPOCH_MS, (), 0), 0, False)


STATE = Message("spBv1.0/STATE/scada-01", MessageType.STATE, Payload(0, ()), 1, True)
SHORT = Message("spBv1.0/DDATA", MessageType.DDATA, Payload(EPOCH_MS, ()), 0, False)


def _row(start: str) -> list[str]:
    (row,) = [
        line
        for line in FAULT_DESIGN.read_text(encoding="utf-8").splitlines()
        if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


def test_the_two_monitors_are_detectors_the_fault_table_names():
    assert _row("| F-DEV-DROP ")[6] == "fleet-health heartbeat timeout, message-gap monitor"
    assert (
        _row("| F-DEV-CRASHLOOP ")[6]
        == "births-per-hour chart, uptime monitor, config-compliance audit"
    )
    # The chart counts births in an hour unless it is told otherwise.
    assert BirthRateMonitor(limit=2).window_s == 3_600.0


# The message-gap monitor.


def test_a_node_heard_within_the_limit_raises_no_alarm():
    gaps = MessageGapMonitor(limit_s=100.0)

    seen = [gaps.observe(at_s, msg()) for at_s in (0.0, 100.0, 150.0, 250.0)]
    checked = [gaps.check(at_s) for at_s in (300.0, 350.0)]

    assert seen == [None, None, None, None]
    assert checked == [(), ()]
    assert gaps.counts(GROUP, NODE) == MessageGapCounts(4, 0, False)
    assert gaps.limit_s == 100.0


def test_a_check_finds_a_silence_longer_than_the_limit_once():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(10.0, msg())

    # A silence of exactly the limit is not longer than it.
    assert gaps.check(110.0) == ()
    (alarm,) = gaps.check(130.0)
    assert gaps.check(500.0) == ()

    assert alarm == MessageGapAlarm(
        at_s=130.0,
        group_id=GROUP,
        edge_node_id=NODE,
        last_heard_s=10.0,
        silent_s=120.0,
        limit_s=100.0,
    )
    # The alarm rests on the silence, from the last message heard.
    assert alarm.since_s == 10.0
    assert gaps.counts(GROUP, NODE) == MessageGapCounts(1, 1, True)


def test_the_arrival_that_ends_a_long_silence_raises_its_alarm_when_no_check_did():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())

    alarm = gaps.observe(250.0, msg(MessageType.NBIRTH))

    assert alarm == MessageGapAlarm(250.0, GROUP, NODE, 0.0, 250.0, 100.0)
    # The node has been heard, so it is in no silence now.
    assert gaps.counts(GROUP, NODE) == MessageGapCounts(2, 1, False)


def test_the_arrival_that_ends_a_silence_a_check_found_raises_nothing_more():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())
    assert len(gaps.check(200.0)) == 1

    assert gaps.observe(250.0, msg()) is None

    assert gaps.counts(GROUP, NODE) == MessageGapCounts(2, 1, False)


def test_each_silence_raises_its_own_alarm():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())
    first = gaps.check(200.0)
    gaps.observe(250.0, msg())

    second = gaps.check(400.0)

    assert [alarm.last_heard_s for alarm in (*first, *second)] == [0.0, 250.0]
    assert gaps.counts(GROUP, NODE) == MessageGapCounts(2, 2, True)


@pytest.mark.parametrize(
    "kind", [MessageType.NBIRTH, MessageType.DBIRTH, MessageType.NDATA, MessageType.DDEATH]
)
def test_every_message_an_edge_node_publishes_ends_a_silence(kind):
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())

    gaps.observe(90.0, msg(kind))

    assert gaps.check(180.0) == ()
    assert gaps.counts(GROUP, NODE).arrivals == 2


def test_a_node_death_does_not_end_a_silence_and_raises_no_alarm():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())

    # A server publishes the death from the will: the node said nothing.
    assert gaps.observe(150.0, msg(MessageType.NDEATH)) is None
    (alarm,) = gaps.check(160.0)

    assert (alarm.last_heard_s, alarm.silent_s) == (0.0, 160.0)
    assert gaps.counts(GROUP, NODE).arrivals == 1


def test_a_state_message_and_a_command_are_not_from_an_edge_node():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg())

    for at_s, other in (
        (50.0, STATE),
        (60.0, msg(MessageType.NCMD)),
        (70.0, msg(MessageType.DCMD)),
    ):
        assert gaps.observe(at_s, other) is None

    assert len(gaps.check(150.0)) == 1
    assert gaps.counts(GROUP, NODE).arrivals == 1


def test_a_node_the_monitor_has_never_heard_is_not_watched():
    gaps = MessageGapMonitor(limit_s=100.0)

    assert gaps.check(10_000.0) == ()
    gaps.observe(10_000.0, msg(MessageType.NDEATH))

    assert gaps.check(20_000.0) == ()
    assert gaps.counts(GROUP, NODE) == MessageGapCounts(0, 0, False)


def test_each_edge_node_has_its_own_silence_and_a_check_names_them_in_order():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(0.0, msg(node="line-02"))
    gaps.observe(5.0, msg(node="line-01"))
    gaps.observe(90.0, msg(node="line-03"))

    alarms = gaps.check(150.0)

    assert [alarm.edge_node_id for alarm in alarms] == ["line-01", "line-02"]
    assert [alarm.silent_s for alarm in alarms] == [145.0, 150.0]
    assert gaps.counts(GROUP, "line-03") == MessageGapCounts(1, 0, False)


@pytest.mark.parametrize("limit_s", [0.0, -1.0, True, "60", float("inf"), float("nan")])
def test_a_gap_limit_is_a_finite_number_of_seconds_above_zero(limit_s):
    with pytest.raises(ConnectionFaultError, match="limit"):
        MessageGapMonitor(limit_s=cast(Any, limit_s))


def test_a_gap_monitor_takes_its_arrivals_and_its_checks_in_time_order():
    gaps = MessageGapMonitor(limit_s=100.0)
    gaps.observe(10.0, msg())
    gaps.check(50.0)

    with pytest.raises(ConnectionFaultError, match="time order"):
        gaps.observe(40.0, msg())
    with pytest.raises(ConnectionFaultError, match="time order"):
        gaps.check(49.0)
    with pytest.raises(ConnectionFaultError, match="finite"):
        gaps.check(float("nan"))
    with pytest.raises(ConnectionFaultError, match="not the topic"):
        gaps.observe(60.0, SHORT)

    assert gaps.counts(GROUP, NODE).arrivals == 1


# The births chart.


def births_at(chart: BirthRateMonitor, instants: list[float]) -> list[BirthObservation]:
    seen = [chart.observe(at_s, msg(MessageType.NBIRTH)) for at_s in instants]
    assert all(one is not None for one in seen)
    return [one for one in seen if one is not None]


def test_the_chart_counts_the_births_of_the_last_window():
    chart = BirthRateMonitor(limit=10, window_s=100.0)

    seen = births_at(chart, [0.0, 40.0, 80.0, 120.0, 300.0])

    # The birth at 0 s has left the window by 120 s, and all have by 300 s.
    assert [one.births for one in seen] == [1, 2, 3, 3, 1]
    assert (seen[0].at_s, seen[0].group_id, seen[0].edge_node_id) == (0.0, GROUP, NODE)
    assert chart.counts(GROUP, NODE) == BirthRateCounts(5, 0, False)


def test_a_birth_a_whole_window_old_is_out_of_the_count():
    chart = BirthRateMonitor(limit=10, window_s=100.0)

    seen = births_at(chart, [0.0, 100.0])

    assert [one.births for one in seen] == [1, 1]


def test_an_alarm_is_raised_when_the_count_goes_over_the_limit():
    chart = BirthRateMonitor(limit=2, window_s=100.0)

    seen = births_at(chart, [0.0, 10.0, 20.0])

    assert [one.alarm for one in seen[:2]] == [None, None]
    # The alarm rests on the births of the window, from the oldest of them.
    assert seen[2].alarm == BirthRateAlarm(
        at_s=20.0,
        group_id=GROUP,
        edge_node_id=NODE,
        births=3,
        window_s=100.0,
        limit=2,
        since_s=0.0,
    )
    assert chart.counts(GROUP, NODE) == BirthRateCounts(3, 1, True)
    assert (chart.limit, chart.window_s) == (2, 100.0)


def test_one_alarm_is_raised_until_a_birth_finds_the_count_back_at_the_limit():
    chart = BirthRateMonitor(limit=2, window_s=100.0)

    seen = births_at(chart, [0.0, 10.0, 20.0, 30.0, 40.0, 200.0, 210.0, 220.0])

    raised = [index for index, one in enumerate(seen) if one.alarm is not None]
    # Over the limit from the third birth, and held over through the fifth.
    # The sixth is alone in its window, and the eighth is the third of its.
    assert raised == [2, 7]
    assert [one.births for one in seen] == [1, 2, 3, 4, 5, 1, 2, 3]
    assert chart.counts(GROUP, NODE) == BirthRateCounts(8, 2, True)


@pytest.mark.parametrize(
    "kind",
    [
        MessageType.DBIRTH,
        MessageType.NDATA,
        MessageType.DDATA,
        MessageType.DDEATH,
        MessageType.NDEATH,
        MessageType.NCMD,
    ],
)
def test_the_chart_reads_a_node_birth_and_nothing_else(kind):
    chart = BirthRateMonitor(limit=1)

    assert chart.observe(0.0, msg(kind)) is None
    assert chart.observe(1.0, STATE) is None
    assert chart.counts(GROUP, NODE) == BirthRateCounts(0, 0, False)


def test_each_edge_node_has_its_own_count():
    chart = BirthRateMonitor(limit=1, window_s=100.0)

    first = chart.observe(0.0, msg(MessageType.NBIRTH))
    other = chart.observe(1.0, msg(MessageType.NBIRTH, node="line-02"))
    again = chart.observe(2.0, msg(MessageType.NBIRTH))

    assert first is not None and other is not None and again is not None
    assert (first.births, other.births, again.births) == (1, 1, 2)
    assert (first.alarm, other.alarm) == (None, None)
    assert again.alarm is not None
    assert chart.counts(GROUP, "line-02") == BirthRateCounts(1, 0, False)


@pytest.mark.parametrize("limit", [0, -2, 1.5, True, "2"])
def test_a_births_limit_is_a_whole_number_of_one_or_more(limit):
    with pytest.raises(ConnectionFaultError, match="limit"):
        BirthRateMonitor(limit=cast(Any, limit))


@pytest.mark.parametrize("window_s", [0.0, -60.0, True, "3600", float("inf"), float("nan")])
def test_a_births_window_is_a_finite_number_of_seconds_above_zero(window_s):
    with pytest.raises(ConnectionFaultError, match="window"):
        BirthRateMonitor(limit=2, window_s=cast(Any, window_s))


def test_a_births_chart_takes_its_arrivals_in_time_order():
    chart = BirthRateMonitor(limit=2)
    chart.observe(10.0, msg(MessageType.NBIRTH))

    with pytest.raises(ConnectionFaultError, match="time order"):
        chart.observe(9.0, msg(MessageType.NBIRTH))
    with pytest.raises(ConnectionFaultError, match="finite"):
        chart.observe(float("inf"), msg(MessageType.NBIRTH))
    with pytest.raises(ConnectionFaultError, match="not the topic"):
        chart.observe(11.0, Message("spBv1.0/NBIRTH", MessageType.NBIRTH, Payload(0, ()), 0, False))

    assert chart.counts(GROUP, NODE).births == 1
