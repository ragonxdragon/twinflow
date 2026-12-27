"""One listener runs the node monitors, and makes a detection of each alarm.

docs/design/variability-and-faults.md C.4 names the detectors of the fault
classes that act on an edge node, and docs/design/iot-fleet.md 4.6 lists
the key fields of `fleet.fault.detected.v1`. A `NodeListener` holds the six
detectors that read arrivals for each edge node it hears, and the uptime
monitor that reads boot records for a node whose limits give it one. A
`NodeDetection` is one alarm with those fields.

This file holds the listener on messages written by hand.
`tests/test_scheduled_fleet_scoring.py`, at the root of the repository,
runs it on a day of a fleet and scores the detections.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.sensors import (
    BIRTHS_DETECTOR,
    DETECTOR_MODE_GUESS,
    GAP_DETECTOR,
    LATENCY_DETECTOR,
    NODE_FAULT_MODES,
    ORDER_DETECTOR,
    REORDER_DETECTOR,
    TIMESTAMP_DELTA_DETECTOR,
    UPTIME_DETECTOR,
    BirthRateAlarm,
    BootRecord,
    LatencyAlarm,
    LatencyMonitor,
    ListenerError,
    ListenerLimits,
    Message,
    MessageGapAlarm,
    MessageType,
    NodeDetection,
    NodeListener,
    NodeMonitors,
    Payload,
    ReorderAlarm,
    ReorderBasis,
    ResetReason,
    TimestampDeltaAlarm,
    TimestampOrderAlarm,
    UptimeAlarm,
    label_leaks,
    node_fault_mode,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
FLEET_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
OTHER = "line-02"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
LIMITS = ListenerLimits(
    reorder_window=4,
    reorder_rate=0.5,
    latency_window=4,
    latency_quantile=0.5,
    latency_limit_s=0.1,
    delta_lower_s=-0.5,
    delta_upper_s=0.5,
    gap_limit_s=100.0,
    births_limit=2,
    births_window_s=100.0,
)
#: The same limits, with an uptime of a minute or more in control.
WITH_UPTIME = replace(LIMITS, uptime_limit_s=60.0)

STATE = Message("spBv1.0/STATE/scada-01", MessageType.STATE, Payload(0, ()), 1, True)
SHORT = Message("spBv1.0/DDATA", MessageType.DDATA, Payload(EPOCH_MS, ()), 0, False)


def msg(
    stamped_s: float,
    seq: int = 0,
    kind: MessageType = MessageType.DDATA,
    node: str = NODE,
) -> Message:
    """A message its edge node stamped `stamped_s` seconds after sim time zero."""
    of_device = kind in (MessageType.DBIRTH, MessageType.DDATA, MessageType.DDEATH)
    topic = f"spBv1.0/{GROUP}/{kind}/{node}" + ("/m01-vib" if of_device else "")
    return Message(topic, kind, Payload(EPOCH_MS + round(stamped_s * 1_000), (), seq), 0, False)


def listener(limits: ListenerLimits | dict[str, ListenerLimits] = LIMITS) -> NodeListener:
    return NodeListener(limits, epoch_ms=EPOCH_MS)


def _cells(path: Path, start: str) -> list[str]:
    (row,) = [
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


# What the listener is built from.


def test_each_detector_is_one_the_fault_table_names_for_the_class_of_its_guess():
    named = {
        REORDER_DETECTOR: "reorder rate monitor",
        LATENCY_DETECTOR: "percentile monitor",
        TIMESTAMP_DELTA_DETECTOR: "timestamp-delta control chart",
        ORDER_DETECTOR: "monotone-clock invariant on ingest order",
        GAP_DETECTOR: "message-gap monitor",
        BIRTHS_DETECTOR: "births-per-hour chart",
        UPTIME_DETECTOR: "uptime monitor",
    }

    assert list(DETECTOR_MODE_GUESS) == list(named)
    for detector, name in named.items():
        mode = node_fault_mode(DETECTOR_MODE_GUESS[detector])
        assert mode in NODE_FAULT_MODES
        assert name in _cells(FAULT_DESIGN, f"| {mode.fault_id} ")[6].split(", ")


def test_a_record_has_the_key_fields_the_design_lists_for_the_event():
    fields = _cells(FLEET_DESIGN, "| `fleet.fault.detected.v1` ")[1]
    heard = listener()
    heard.observe(10.0, msg(10.0))

    (found,) = heard.check(130.0)

    assert list(found.record()) == [name.strip("`") for name in fields.split(", ")]


def test_the_limits_of_a_listener_go_to_the_six_monitors_of_a_node():
    heard = listener()

    held = heard.monitors(NODE)

    assert isinstance(held, NodeMonitors)
    assert held.reorder.basis is ReorderBasis.SEQ
    assert (held.latency.window, held.latency.quantile, held.latency.limit_s) == (4, 0.5, 0.1)
    assert held.gap.limit_s == 100.0
    assert (held.births.limit, held.births.window_s) == (2, 100.0)
    assert heard.monitors(NODE) is held
    assert heard.limits(NODE) is LIMITS
    assert heard.epoch_ms == EPOCH_MS
    # The births chart counts over an hour unless the limits say otherwise.
    assert ListenerLimits(4, 0.5, 4, 0.5, 0.1, -0.5, 0.5, 100.0, 2).births_window_s == 3_600.0


# A detection for each of the six.


def test_a_window_out_of_order_is_a_detection_of_the_reorder_monitor():
    heard = listener()

    found = [
        heard.observe(float(at_s), msg(float(at_s), seq))
        for at_s, seq in enumerate((0, 2, 1, 4, 3))
    ]

    assert [len(one) for one in found] == [0, 0, 0, 0, 1]
    (detection,) = found[4]
    assert detection == NodeDetection(
        sequence=0,
        detector_id="reorder_rate_monitor.seq",
        group_id=GROUP,
        edge_node_id=NODE,
        mode_id_guess="out_of_order_delivery",
        # The window is the last four arrivals.
        since_s=1.0,
        at_s=4.0,
        alarm=ReorderAlarm(4.0, GROUP, NODE, 0.5, 4, ReorderBasis.SEQ, 1.0),
    )


def test_a_window_of_slow_arrivals_is_a_detection_of_the_latency_monitor():
    heard = listener()

    found = [
        heard.observe(10.0 * index + late_ms / 1_000, msg(10.0 * index, index))
        for index, late_ms in enumerate((20, 30, 150, 160, 170))
    ]

    assert [len(one) for one in found] == [0, 0, 0, 0, 1]
    (detection,) = found[4]
    assert isinstance(detection.alarm, LatencyAlarm)
    assert (detection.detector_id, detection.mode_id_guess) == (
        "latency_percentile_monitor.p50",
        "uplink_latency_inflation",
    )
    assert (detection.since_s, detection.at_s) == (10.03, 40.17)
    assert detection.alarm.percentile_s == pytest.approx(0.15)


@pytest.mark.parametrize(
    ("step_messages", "quantile", "delta_window", "latency_window"),
    [(6, 0.9, 7, 60), (1, 0.9, 2, 10), (12, 0.9, 13, 120), (6, 0.99, 7, 600), (6, 0.5, 7, 12)],
)
def test_the_windows_for_a_step_let_the_whole_step_be_late(
    step_messages, quantile, delta_window, latency_window
):
    given = replace(LIMITS, latency_quantile=quantile)

    sized = given.for_step(step_messages)

    assert (sized.delta_window, sized.latency_window) == (delta_window, latency_window)
    # Nothing else moves.
    assert (
        replace(sized, delta_window=given.delta_window, latency_window=given.latency_window)
        == given
    )
    # A full window with one late step raises nothing, and one more late message does.
    for late, raised in ((step_messages, False), (step_messages + 1, True)):
        monitor = LatencyMonitor(
            window=sized.latency_window, quantile=quantile, limit_s=0.1, epoch_ms=EPOCH_MS
        )
        delays = [0.0] * (latency_window - late) + [1.0] * late
        seen = [
            monitor.observe(10.0 * place + delay, msg(10.0 * place))
            for place, delay in enumerate(delays, start=1)
        ]
        assert any(one is not None and one.alarm is not None for one in seen) is raised


@pytest.mark.parametrize("step_messages", [0, -1, 2.0, True, "6"])
def test_a_step_that_is_not_a_count_of_messages_is_refused(step_messages):
    with pytest.raises(ListenerError, match="a step has 1 message or more"):
        LIMITS.for_step(cast(Any, step_messages))


def test_no_latency_window_lets_a_step_be_late_at_the_largest_of_a_window():
    with pytest.raises(ListenerError, match="above 0 and below 1"):
        replace(LIMITS, latency_quantile=1.0).for_step(6)


def test_the_window_of_the_delta_chart_is_a_limit_of_the_node():
    assert LIMITS.delta_window == 1
    heard = listener(replace(LIMITS, delta_window=2, latency_limit_s=100.0))

    assert heard.observe(10.0, msg(8.0)) == ()
    (detection,) = heard.observe(20.0, msg(18.0))

    assert heard.monitors(NODE).delta.window == 2
    assert detection.detector_id == "timestamp_delta_chart"
    assert (detection.since_s, detection.at_s) == (10.0, 20.0)


def test_a_stamp_far_from_the_arrival_is_a_detection_of_the_delta_chart():
    heard = listener()

    (detection,) = heard.observe(900.0, msg(902.0))

    assert detection.alarm == TimestampDeltaAlarm(900.0, GROUP, NODE, -2.0, -0.5, 0.5, 900.0)
    assert (detection.detector_id, detection.mode_id_guess) == (
        "timestamp_delta_chart",
        "clock_drift_ppm",
    )
    # The chart judges one point.
    assert (detection.since_s, detection.at_s) == (900.0, 900.0)


def test_one_arrival_raises_a_detection_of_each_monitor_it_trips_in_the_order_asked():
    heard = listener()
    assert heard.observe(900.0, msg(900.0, 0)) == ()

    # Stamped 600 s before the message ahead of it, 1,500 s before it
    # arrives, and 900 s after the node was last heard.
    found = heard.observe(1800.0, msg(300.0, 1))

    assert [one.detector_id for one in found] == [
        "timestamp_delta_chart",
        "timestamp_order_invariant",
        "message_gap_monitor",
    ]
    assert [one.sequence for one in found] == [0, 1, 2]
    assert [type(one.alarm) for one in found] == [
        TimestampDeltaAlarm,
        TimestampOrderAlarm,
        MessageGapAlarm,
    ]
    assert [one.mode_id_guess for one in found] == [
        "clock_drift_ppm",
        "clock_drift_ppm",
        "link_flap",
    ]
    # The chart rests on the one arrival, and the other two on the stretch
    # since the message before it.
    assert [(one.since_s, one.at_s) for one in found] == [
        (1800.0, 1800.0),
        (900.0, 1800.0),
        (900.0, 1800.0),
    ]
    assert heard.detections == found


def test_a_silence_a_check_finds_is_a_detection_of_the_gap_monitor():
    heard = listener()
    heard.observe(10.0, msg(10.0))

    assert heard.check(110.0) == ()
    (detection,) = heard.check(130.0)
    assert heard.check(500.0) == ()

    assert detection.alarm == MessageGapAlarm(130.0, GROUP, NODE, 10.0, 120.0, 100.0)
    assert (detection.detector_id, detection.mode_id_guess) == ("message_gap_monitor", "link_flap")
    assert (detection.since_s, detection.at_s) == (10.0, 130.0)


def test_a_third_birth_in_the_window_is_a_detection_of_the_births_chart():
    heard = listener()

    found = [heard.observe(at_s, msg(at_s, 0, MessageType.NBIRTH)) for at_s in (0.0, 10.0, 20.0)]

    assert [len(one) for one in found] == [0, 0, 1]
    (detection,) = found[2]
    assert detection.alarm == BirthRateAlarm(20.0, GROUP, NODE, 3, 100.0, 2, 0.0)
    assert (detection.detector_id, detection.mode_id_guess) == (
        "births_per_hour_chart",
        "watchdog_reset",
    )
    assert (detection.since_s, detection.at_s) == (0.0, 20.0)


def test_a_detector_id_carries_the_setting_that_tells_two_of_a_kind_apart():
    by_stamp = NodeListener(
        ListenerLimits(
            4, 0.5, 4, 0.999, 0.1, -5.0, 5.0, 100.0, 2, reorder_basis=ReorderBasis.SOURCE_TIMESTAMP
        ),
        epoch_ms=EPOCH_MS,
    )

    # Every arrival is 0.2 s late, and the second and the fourth are
    # stamped before the one ahead of each.
    found = [
        by_stamp.observe(at_s + 0.2, msg(stamped_s, index))
        for index, (at_s, stamped_s) in enumerate(
            [(0.0, 0.0), (1.0, 2.0), (2.0, 1.0), (3.0, 4.0), (4.0, 3.0)]
        )
    ]

    ids = [one.detector_id for step in found for one in step]
    assert "reorder_rate_monitor.source_timestamp" in ids
    assert "latency_percentile_monitor.p99.9" in ids
    assert (
        listener(ListenerLimits(4, 0.5, 4, 0.9, 0.1, -0.5, 0.5, 100.0, 2))
        .monitors(NODE)
        .latency.quantile
        == 0.9
    )


# The record of a detection.


def test_the_record_of_a_detection_is_the_edge_node_the_instants_and_no_answer_key():
    heard = listener()
    heard.observe(10.0, msg(10.0))
    (detection,) = heard.check(130.0)

    record = detection.record()

    assert record == {
        "detector_id": "message_gap_monitor",
        "device_id": NODE,
        "channel_id": None,
        "mode_id_guess": "link_flap",
        "evidence_window": {"start_sim_ts": 10.0, "end_sim_ts": 130.0},
        "detect_sim_ts": 130.0,
        "confidence": None,
    }
    assert json.loads(json.dumps(record)) == record
    assert label_leaks(record, labels=["F-DEV-DROP.0001", "F-DEV-DROP"]) == ()


def test_detections_are_numbered_in_the_order_raised_across_arrivals_and_checks():
    heard = listener()
    heard.observe(0.0, msg(0.0, 0, node=NODE))
    heard.observe(0.0, msg(0.0, 0, node=OTHER))

    silent = heard.check(150.0)
    late = heard.observe(900.0, msg(902.0, 1, node=OTHER))

    # A check asks the nodes in order of id. The second node was already in
    # its silence, so the arrival that ends it raises the chart alone.
    assert [(one.sequence, one.edge_node_id, one.detector_id) for one in (*silent, *late)] == [
        (0, NODE, "message_gap_monitor"),
        (1, OTHER, "message_gap_monitor"),
        (2, OTHER, "timestamp_delta_chart"),
    ]
    assert heard.detections == (*silent, *late)


# Limits for each node.


def test_each_edge_node_is_held_to_its_own_limits():
    wide = ListenerLimits(4, 0.5, 4, 0.5, 0.1, -5.0, 5.0, 100.0, 2)
    heard = listener({NODE: LIMITS, OTHER: wide})

    tight = heard.observe(900.0, msg(902.0, node=NODE))
    loose = heard.observe(900.0, msg(902.0, node=OTHER))

    assert [one.detector_id for one in tight] == ["timestamp_delta_chart"]
    assert loose == ()
    assert heard.edge_node_ids == (NODE, OTHER)
    assert (heard.limits(NODE), heard.limits(OTHER)) == (LIMITS, wide)
    assert heard.monitors(NODE).delta.counts(GROUP, NODE).alarms == 1
    assert heard.monitors(OTHER).delta.counts(GROUP, OTHER).alarms == 0
    # The monitors of one node never hear a message of another.
    assert heard.monitors(NODE).delta.counts(GROUP, OTHER).arrivals == 0


def test_a_message_of_an_edge_node_the_limits_do_not_name_is_refused():
    heard = listener({NODE: LIMITS})

    with pytest.raises(ListenerError, match=r"no limits for edge node 'line-02'.*\['line-01'\]"):
        heard.observe(0.0, msg(0.0, node=OTHER))
    with pytest.raises(ListenerError, match="no limits for edge node 'line-09'"):
        heard.limits("line-09")


def test_one_set_of_limits_holds_every_edge_node_as_it_is_first_heard():
    heard = listener()
    assert heard.edge_node_ids == ()

    heard.observe(0.0, msg(0.0, node=OTHER))
    heard.observe(1.0, msg(1.0, node=NODE))

    assert heard.edge_node_ids == (NODE, OTHER)
    assert heard.limits("line-09") is LIMITS


# What a listener refuses.


def test_a_state_message_raises_nothing_and_a_topic_with_no_edge_node_is_refused():
    heard = listener()

    assert heard.observe(0.0, STATE) == ()
    assert heard.edge_node_ids == ()
    with pytest.raises(ListenerError, match="is not the topic of a DDATA"):
        heard.observe(1.0, SHORT)


def test_a_listener_takes_its_arrivals_and_its_checks_in_time_order():
    heard = listener()
    heard.observe(10.0, msg(10.0))
    heard.check(20.0)

    with pytest.raises(ListenerError, match="a call at 15 s follows one at 20 s"):
        heard.observe(15.0, msg(15.0))
    with pytest.raises(ListenerError, match="a call at 19 s follows one at 20 s"):
        heard.check(19.0)
    for at_s in (float("nan"), float("inf"), True, "20"):
        with pytest.raises(ListenerError, match="called at a finite instant"):
            heard.check(cast(Any, at_s))
    # Two calls at one instant are in order.
    assert heard.check(20.0) == ()


def test_limits_a_monitor_refuses_are_refused_when_the_listener_is_built():
    no_window = ListenerLimits(0, 0.5, 4, 0.5, 0.1, -0.5, 0.5, 100.0, 2)
    no_gap = ListenerLimits(4, 0.5, 4, 0.5, 0.1, -0.5, 0.5, 0.0, 2)

    with pytest.raises(ValueError, match="a reorder monitor has a window of 1 arrival or more"):
        listener(no_window)
    with pytest.raises(ValueError, match="gap monitor"):
        listener({NODE: LIMITS, OTHER: no_gap})


def test_limits_that_are_not_limits_are_refused():
    with pytest.raises(ListenerError, match="the limits of one edge node or more"):
        listener({})
    with pytest.raises(ListenerError, match="limits are given for an edge node id"):
        listener(cast(Any, {"": LIMITS}))
    with pytest.raises(
        ListenerError, match="edge node 'line-01' are a ListenerLimits, and got dict"
    ):
        listener(cast(Any, {NODE: {}}))
    with pytest.raises(ListenerError, match="one ListenerLimits or a mapping"):
        listener(cast(Any, [LIMITS]))
    with pytest.raises(ListenerError, match="a whole epoch in milliseconds"):
        NodeListener(LIMITS, epoch_ms=cast(Any, 0.5))


# Boot records.


def _boot(at_s: float, count: int, uptime_s: float | None, node: str = NODE) -> BootRecord:
    reason = ResetReason.POWERON if uptime_s is None else ResetReason.TASK_WDT
    return BootRecord(node, at_s, reason, uptime_s, count, 0, 0)


def test_a_short_uptime_is_a_detection_of_the_uptime_monitor():
    heard = listener(WITH_UPTIME)

    quiet = heard.observe_boot(_boot(0.0, 1, None), group_id=GROUP)
    (found,) = heard.observe_boot(_boot(50.0, 2, 30.0), group_id=GROUP)

    assert quiet == ()
    assert found == NodeDetection(
        sequence=0,
        detector_id="uptime_monitor",
        group_id=GROUP,
        edge_node_id=NODE,
        mode_id_guess="watchdog_reset",
        since_s=50.0,
        at_s=50.0,
        alarm=UptimeAlarm(50.0, NODE, 30.0, 60.0, ResetReason.TASK_WDT, 2),
    )
    record = found.record()
    assert record == {
        "detector_id": "uptime_monitor",
        "device_id": NODE,
        "channel_id": None,
        "mode_id_guess": "watchdog_reset",
        "evidence_window": {"start_sim_ts": 50.0, "end_sim_ts": 50.0},
        "detect_sim_ts": 50.0,
        "confidence": None,
    }
    assert json.loads(json.dumps(record)) == record
    assert label_leaks(record, labels=["F-DEV-CRASHLOOP.0001", "F-DEV-CRASHLOOP"]) == ()


def test_boot_records_and_arrivals_share_one_order_and_one_numbering():
    heard = listener(WITH_UPTIME)
    heard.observe_boot(_boot(0.0, 1, None), group_id=GROUP)
    heard.observe(1.0, msg(1.0, 0, MessageType.NBIRTH))
    heard.observe_boot(_boot(20.0, 2, 10.0), group_id=GROUP)
    heard.observe(21.0, msg(21.0, 0, MessageType.NBIRTH))
    heard.observe_boot(_boot(40.0, 3, 10.0), group_id=GROUP)

    born = heard.observe(41.0, msg(41.0, 0, MessageType.NBIRTH))

    # The second boot is short, and the third birth is over the chart.
    assert [(one.sequence, one.detector_id, one.at_s) for one in heard.detections] == [
        (0, "uptime_monitor", 20.0),
        (1, "births_per_hour_chart", 41.0),
    ]
    assert born == heard.detections[1:]
    with pytest.raises(ListenerError, match="in time order"):
        heard.observe_boot(_boot(30.0, 4, 10.0), group_id=GROUP)


def test_a_node_has_an_uptime_monitor_when_its_limits_give_one():
    heard = listener({NODE: WITH_UPTIME, OTHER: LIMITS})

    held = heard.monitors(NODE).uptime

    assert held is not None
    assert held.limit_s == 60.0
    assert heard.monitors(OTHER).uptime is None
    with pytest.raises(ListenerError, match="edge node 'line-02' has no uptime monitor"):
        heard.observe_boot(_boot(0.0, 1, None, OTHER), group_id=GROUP)
    # A record that is refused moves no clock of the listener.
    heard.observe_boot(_boot(0.0, 1, None), group_id=GROUP)


def test_what_a_listener_refuses_of_a_boot_record():
    heard = listener(WITH_UPTIME)

    with pytest.raises(ListenerError, match="takes a BootRecord, and got dict"):
        heard.observe_boot(cast(Any, {}), group_id=GROUP)
    with pytest.raises(ListenerError, match="a node in a group"):
        heard.observe_boot(_boot(0.0, 1, None), group_id="")
    with pytest.raises(ValueError, match="a finite limit above 0 seconds"):
        listener(ListenerLimits(4, 0.5, 4, 0.5, 0.1, -0.5, 0.5, 100.0, 2, uptime_limit_s=0.0))
