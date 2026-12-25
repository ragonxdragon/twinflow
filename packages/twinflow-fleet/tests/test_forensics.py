"""Three signals the fleet derives from boot events.

docs/design/iot-fleet.md 5.9 gives the rule of a crash loop and 6.4 its
defaults. This file holds `CrashLoopDetector` to both and to boot events
written by hand. `tests/test_crash_loop_forensics.py`, at the root of the
repository, runs it on the boots of an edge node in a crash loop.

5.9 gives the rule of a duplicate client id too. This file holds
`DuplicateClientDetector` to that row and to boots and births written by
hand, and `tests/test_duplicate_client_forensics.py` runs it on the
sessions of edge nodes.

5.9 gives the rule of heap exhaustion as a mark that "trends down" and
names no test. This file holds `HeapExhaustionDetector` to that row and to
panic boots written by hand, and `tests/test_heap_exhaustion_forensics.py`
runs it on the boots of edge nodes in a panic loop.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.fleet import (
    CRASH_LOOP_DETECTOR_ID,
    CRASH_LOOP_MODE_ID,
    CRASH_LOOP_SEVERITY_FLOOR,
    DUPLICATE_CLIENT_DETECTOR_ID,
    HEAP_EXHAUSTION_DETECTOR_ID,
    HEAP_EXHAUSTION_MODE_ID,
    CrashLoopConfig,
    CrashLoopDetector,
    CrashLoopSignal,
    DeviceBooted,
    DuplicateClientDetector,
    DuplicateClientSignal,
    HeapExhaustionDetector,
    HeapExhaustionSignal,
    SessionCounts,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DESIGN = (REPO_ROOT / "docs" / "design" / "iot-fleet.md").read_text(encoding="utf-8")
DEVICE = "line-01"


def boot(
    at_s: float, boot_count: int, reason: str = "task_wdt", device: str = DEVICE
) -> DeviceBooted:
    return DeviceBooted(
        sim_ts=at_s,
        producer_id=device,
        seq=boot_count,
        device_id=device,
        reset_reason=reason,
        boot_count=boot_count,
        crash_loop_count=0,
        brownout_count=0,
        firmware_version="1.4.0",
        firmware_hash="f0" * 32,
        ota_slot="a",
    )


def loop(detector: CrashLoopDetector, period_s: float, count: int, start_s: float = 0.0):
    """What a detector makes of `count` watchdog boots a period apart."""
    return [detector.observe(boot(start_s + index * period_s, index + 1)) for index in range(count)]


def test_the_rule_and_its_defaults_are_those_of_the_design():
    (row,) = [line for line in DESIGN.splitlines() if line.startswith("| Crash loop ")]
    block = DESIGN[DESIGN.index("    crash_loop:\n") :]
    config = CrashLoopConfig()

    assert "`crash_loop_threshold` (default 5)" in row
    assert "`crash_loop_window_s` (default 600)" in row
    assert f"`{CRASH_LOOP_MODE_ID}`, severity floor {CRASH_LOOP_SEVERITY_FLOOR}" in row
    assert f"crash_loop_threshold: {config.crash_loop_threshold} " in block
    assert f"crash_loop_window_s: {config.crash_loop_window_s:g} " in block
    (reasons,) = re.findall(r"fault_reset_reasons: \[([a-z_, ]+)\]", block)
    assert list(config.fault_reset_reasons) == reasons.split(", ")


def test_the_fifth_fault_boot_inside_the_window_raises_the_signal():
    detector = CrashLoopDetector()

    seen = loop(detector, 100.0, 8)

    assert [one is not None for one in seen] == [False] * 4 + [True] + [False] * 3
    assert seen[4] == CrashLoopSignal(
        device_id=DEVICE,
        mode_id="crash_loop",
        severity_floor=8,
        detect_sim_ts=400.0,
        since_sim_ts=0.0,
        boots=5,
        boot_count=5,
    )
    assert detector.in_crash_loop(DEVICE)
    assert not detector.in_crash_loop("line-02")


def test_boots_a_window_apart_raise_nothing():
    detector = CrashLoopDetector()

    assert loop(detector, 600.0, 40) == [None] * 40
    assert not detector.in_crash_loop(DEVICE)


def test_a_boot_a_whole_window_old_is_out_of_the_count():
    assert loop(CrashLoopDetector(), 150.0, 6) == [None] * 6
    assert [one is not None for one in loop(CrashLoopDetector(), 149.0, 6)] == [
        False,
        False,
        False,
        False,
        True,
        False,
    ]


def test_one_loop_raises_one_signal_and_the_next_loop_raises_another():
    detector = CrashLoopDetector()
    first = loop(detector, 100.0, 10)

    quiet = detector.observe(boot(5_000.0, 11))
    out_of_the_loop = not detector.in_crash_loop(DEVICE)
    second = [detector.observe(boot(5_000.0 + index * 100.0, 11 + index)) for index in range(1, 6)]

    assert sum(one is not None for one in first) == 1
    # One fault boot after a long stretch finds the window empty but for itself.
    assert (quiet, out_of_the_loop) == (None, True)
    assert [one is not None for one in second] == [False, False, False, True, False]
    signal = second[3]
    assert signal is not None
    assert (signal.since_sim_ts, signal.detect_sim_ts, signal.boot_count) == (5_000.0, 5_400.0, 15)


def test_a_boot_whose_reason_is_not_a_fault_does_not_count():
    detector = CrashLoopDetector()
    reasons = ["poweron", "task_wdt", "sw", "panic", "ext", "brownout", "int_wdt", "usb", "wdt"]

    seen = [
        detector.observe(boot(index * 50.0, index + 1, reason))
        for index, reason in enumerate(reasons)
    ]

    # Nine boots in 400 s, five of them with a fault reason: the signal is
    # raised at the fifth of those, the ninth boot.
    assert [one is not None for one in seen] == [False] * 8 + [True]
    signal = seen[8]
    assert signal is not None
    assert (signal.boots, signal.boot_count, signal.since_sim_ts) == (5, 9, 50.0)


def test_a_boot_event_delivered_twice_is_counted_once():
    detector = CrashLoopDetector()
    seen = []
    for index in range(4):
        event = boot(index * 100.0, index + 1)
        seen.append(detector.observe(event))
        seen.append(detector.observe(event.model_copy(update={"sim_ts": event.sim_ts + 1.0})))

    # Eight events of four boots. A count that took each event would be
    # past the threshold of five.
    assert seen == [None] * 8
    assert detector.observe(boot(400.0, 5)) is not None


def test_each_device_has_its_own_window():
    detector = CrashLoopDetector()

    seen = [
        detector.observe(
            boot(index * 50.0, index // 2 + 1, device=("line-01", "line-02")[index % 2])
        )
        for index in range(8)
    ]

    # Eight fault boots in 350 s, four from each device.
    assert seen == [None] * 8
    raised = detector.observe(boot(400.0, 5, device="line-02"))
    assert raised is not None and raised.device_id == "line-02"
    assert (detector.in_crash_loop("line-01"), detector.in_crash_loop("line-02")) == (False, True)


def test_the_threshold_the_window_and_the_fault_set_are_the_caller_s_to_give():
    detector = CrashLoopDetector(
        CrashLoopConfig(
            crash_loop_threshold=2, crash_loop_window_s=50.0, fault_reset_reasons=("sw",)
        )
    )

    seen = [
        detector.observe(boot(at_s, count, reason))
        for count, (at_s, reason) in enumerate(
            [(10.0, "task_wdt"), (20.0, "sw"), (40.0, "sw"), (200.0, "sw")], start=1
        )
    ]

    assert [one is not None for one in seen] == [False, False, True, False]
    for bad in ({"crash_loop_threshold": 0}, {"crash_loop_window_s": 0.0}):
        with pytest.raises(ValidationError):
            CrashLoopConfig(**cast(Any, bad))


# The duplicate client id signal.


def test_the_duplicate_client_rule_is_the_row_of_the_design():
    (row,) = [line for line in DESIGN.splitlines() if line.startswith("| Duplicate client id ")]
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
    signal = DuplicateClientSignal(
        device_id=DEVICE,
        detect_sim_ts=0.0,
        since_sim_ts=0.0,
        bdseq_without_boot=1,
        births=1,
        boots=0,
        bd_seq=0,
    )

    assert cells[1] == (
        "`bdSeq` increments faster than `iot.device.boot.v1` events arrive for the same "
        "`edge_node_id`"
    )
    assert cells[2] == f"`{signal.mode_id}`"
    assert "`bdseq_without_boot`" in DESIGN[DESIGN.index("Duplicate client id is the") :]


def test_a_birth_that_follows_a_boot_is_the_session_of_that_boot():
    detector = DuplicateClientDetector()

    raised = []
    for count in range(1, 6):
        detector.observe_boot(boot(100.0 * count, count))
        raised.append(detector.observe_birth(100.0 * count + 1.0, DEVICE, count - 1))

    assert raised == [None] * 5
    assert detector.counts(DEVICE) == SessionCounts(births=5, boots=5)


def test_a_birth_with_no_boot_since_the_birth_before_raises_the_signal():
    detector = DuplicateClientDetector(out_of_step=0)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    first = detector.observe_birth(1.0, DEVICE, 0)
    second = detector.observe_birth(500.0, DEVICE, 1)

    assert first is None
    assert second == DuplicateClientSignal(
        device_id=DEVICE,
        mode_id="duplicate_client_id",
        detect_sim_ts=500.0,
        since_sim_ts=500.0,
        bdseq_without_boot=1,
        births=2,
        boots=1,
        bd_seq=1,
    )


def test_a_node_raises_one_signal_and_its_counts_go_on():
    detector = DuplicateClientDetector(out_of_step=0)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    raised = [detector.observe_birth(100.0 * index + 1.0, DEVICE, index) for index in range(5)]

    assert [one is not None for one in raised] == [False, True, False, False, False]
    assert detector.counts(DEVICE) == SessionCounts(
        births=5, boots=1, bdseq_without_boot=4, raised=True
    )


def test_the_threshold_is_the_caller_s_to_give():
    detector = DuplicateClientDetector(threshold=3, out_of_step=0)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    raised = [detector.observe_birth(100.0 * index + 1.0, DEVICE, index) for index in range(5)]

    (signal,) = [one for one in raised if one is not None]
    assert raised.index(signal) == 3
    # The first birth with no boot is where the count starts.
    assert (signal.since_sim_ts, signal.detect_sim_ts) == (101.0, 301.0)
    assert (signal.bdseq_without_boot, signal.births, signal.boots, signal.bd_seq) == (3, 4, 1, 3)
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="a threshold of 1 birth or more"):
            DuplicateClientDetector(threshold=cast(Any, bad))


def test_a_detector_that_waits_for_a_birth_out_of_step_leaves_one_client_alone():
    detector = DuplicateClientDetector()
    detector.observe_boot(boot(0.0, 1, "poweron"))

    # One client and no reboot: each session takes the next `bdSeq`.
    raised = [detector.observe_birth(100.0 * index + 1.0, DEVICE, index) for index in range(6)]

    assert raised == [None] * 6
    assert detector.counts(DEVICE) == SessionCounts(births=6, boots=1, bdseq_without_boot=5)
    assert (detector.threshold, detector.out_of_step) == (1, 1)


def test_the_signal_waits_for_the_birth_at_which_both_counts_are_reached():
    detector = DuplicateClientDetector(out_of_step=2)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    # The third and the fifth birth repeat the `bdSeq` before them.
    raised = [
        detector.observe_birth(100.0 * index + 1.0, DEVICE, bd_seq)
        for index, bd_seq in enumerate([0, 1, 1, 2, 2, 3])
    ]

    (signal,) = [one for one in raised if one is not None]
    assert raised.index(signal) == 4
    # The count of births with no boot starts where it does with no wait.
    assert (signal.since_sim_ts, signal.detect_sim_ts) == (101.0, 401.0)
    assert (signal.bdseq_without_boot, signal.bdseq_out_of_step, signal.bd_seq) == (4, 2, 2)


def test_a_birth_out_of_step_that_follows_a_boot_is_not_counted():
    detector = DuplicateClientDetector(out_of_step=1)
    detector.observe_boot(boot(0.0, 1, "poweron"))
    assert detector.observe_birth(1.0, DEVICE, 7) is None
    # A node that reboots and starts its `bdSeq` again is one client.
    detector.observe_boot(boot(100.0, 2))

    assert detector.observe_birth(101.0, DEVICE, 0) is None
    # Its next session has no boot before it and is in step.
    assert detector.observe_birth(201.0, DEVICE, 1) is None
    assert detector.counts(DEVICE) == SessionCounts(
        births=3, boots=2, bdseq_without_boot=1, bdseq_out_of_step=1
    )
    # One more session with no boot, out of step, is the first the rule counts.
    signal = detector.observe_birth(301.0, DEVICE, 1)
    assert signal is not None
    assert (signal.bdseq_without_boot, signal.bdseq_out_of_step) == (2, 2)


def test_a_birth_the_listener_missed_is_a_step_that_is_not_one():
    detector = DuplicateClientDetector(out_of_step=1)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    # One client whose third birth never reached the listener.
    raised = [
        detector.observe_birth(100.0 * index + 1.0, DEVICE, bd_seq)
        for index, bd_seq in enumerate([0, 1, 3])
    ]

    assert [one is not None for one in raised] == [False, False, True]


def test_a_second_client_that_joins_in_step_is_raised_at_the_next_takeover():
    # The first client opened with 0 and the second opens with 1, which is
    # the step one client would have taken. The first returns with its own 1.
    births = [0, 1, 1]
    raised = {}
    for out_of_step in (0, 1):
        detector = DuplicateClientDetector(out_of_step=out_of_step)
        detector.observe_boot(boot(0.0, 1, "poweron"))
        signals = [
            detector.observe_birth(30.0 * index + 1.0, DEVICE, bd_seq)
            for index, bd_seq in enumerate(births)
        ]
        raised[out_of_step] = [one is not None for one in signals].index(True)

    assert raised == {0: 1, 1: 2}


@given(first=st.integers(0, 255), second=st.integers(0, 255))
def test_two_clients_that_take_turns_are_raised_by_the_second_takeover(first, second):
    detector = DuplicateClientDetector()
    detector.observe_boot(boot(0.0, 1, "poweron"))

    # Each client keeps a `bdSeq` of its own and takes the next at each session.
    births = [first, second, (first + 1) % 256]
    raised = [
        detector.observe_birth(30.0 * index, DEVICE, bd_seq) for index, bd_seq in enumerate(births)
    ]

    assert [one is not None for one in raised].count(True) == 1


@given(events=st.lists(st.one_of(st.none(), st.integers(0, 255)), max_size=30))
def test_the_wait_raises_no_node_the_rule_as_worded_leaves_alone(events):
    def first_signal(out_of_step: int) -> float | None:
        detector = DuplicateClientDetector(out_of_step=out_of_step)
        for index, bd_seq in enumerate(events):
            if bd_seq is None:
                detector.observe_boot(boot(float(index), index + 1))
            elif detector.observe_birth(float(index), DEVICE, bd_seq) is not None:
                return float(index)
        return None

    worded, waits = first_signal(0), first_signal(1)

    assert waits is None or (worded is not None and worded <= waits)


def test_what_the_wait_for_births_out_of_step_refuses():
    for bad in (-1, True, 1.5):
        with pytest.raises(ValueError, match="waits for 0 births out of step or more"):
            DuplicateClientDetector(out_of_step=cast(Any, bad))


def test_boots_answer_for_one_birth_however_many_came_before_it():
    detector = DuplicateClientDetector(out_of_step=0)
    # Two boots and then one birth: a node that crashed again while it booted.
    detector.observe_boot(boot(0.0, 1, "poweron"))
    detector.observe_boot(boot(10.0, 2))

    paired = detector.observe_birth(11.0, DEVICE, 0)
    alone = detector.observe_birth(400.0, DEVICE, 1)

    assert paired is None
    assert alone is not None
    assert detector.counts(DEVICE) == SessionCounts(
        births=2, boots=2, bdseq_without_boot=1, raised=True
    )


def test_a_boot_event_delivered_twice_answers_for_one_birth():
    detector = DuplicateClientDetector(out_of_step=0)
    detector.observe_boot(boot(0.0, 1, "poweron"))
    detector.observe_birth(1.0, DEVICE, 0)

    detector.observe_boot(boot(0.0, 1, "poweron"))
    raised = detector.observe_birth(300.0, DEVICE, 1)

    assert raised is not None
    assert detector.counts(DEVICE).boots == 1


def test_each_edge_node_has_its_own_boots_and_births():
    detector = DuplicateClientDetector(out_of_step=0)
    detector.observe_boot(boot(0.0, 1, "poweron"))
    detector.observe_boot(boot(0.0, 1, "poweron", "line-02"))
    detector.observe_birth(1.0, DEVICE, 0)
    detector.observe_birth(1.0, "line-02", 0)
    detector.observe_boot(boot(200.0, 2))

    raised = [
        detector.observe_birth(201.0, DEVICE, 1),
        detector.observe_birth(201.0, "line-02", 1),
    ]

    assert [None if one is None else one.device_id for one in raised] == [None, "line-02"]
    assert detector.counts("line-03") == SessionCounts()


def test_a_birth_whose_bdseq_is_not_the_next_is_counted_as_out_of_step():
    detector = DuplicateClientDetector(threshold=99)
    detector.observe_boot(boot(0.0, 1, "poweron"))

    # One client: 254, 255, and then 0 again. Then a value heard twice, and
    # a value that goes back.
    for index, bd_seq in enumerate([254, 255, 0, 0, 1, 0]):
        detector.observe_birth(float(index), DEVICE, bd_seq)

    assert detector.counts(DEVICE) == SessionCounts(
        births=6, boots=1, bdseq_without_boot=5, bdseq_out_of_step=2
    )
    for bad in (-1, 256, True, 1.0):
        with pytest.raises(ValueError, match="a bdSeq is a whole number from 0 to 255"):
            detector.observe_birth(9.0, DEVICE, cast(Any, bad))


# The heap exhaustion signal.


def panic(
    at_s: float, boot_count: int, heap: int | None, device: str = DEVICE, reason: str = "panic"
) -> DeviceBooted:
    return boot(at_s, boot_count, reason, device).model_copy(update={"free_heap_min_bytes": heap})


def marks(detector: HeapExhaustionDetector, heaps: list[int | None], device: str = DEVICE):
    """What a detector makes of one panic boot a minute for each low-water mark."""
    return [
        detector.observe(panic(60.0 * index, index + 1, heap, device))
        for index, heap in enumerate(heaps)
    ]


def test_the_heap_exhaustion_rule_is_the_row_of_the_design():
    (row,) = [line for line in DESIGN.splitlines() if line.startswith("| Heap exhaustion ")]
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]

    assert cells[1] == "`free_heap_min_bytes` trends down across boots with `reset_reason = panic`"
    assert cells[2] == f"`{HEAP_EXHAUSTION_MODE_ID}`"
    assert "A panic with a falling trend\nacross boots is a leak" in DESIGN
    detector = HeapExhaustionDetector()
    assert (detector.window, detector.alpha) == (10, 0.05)


def test_a_boot_event_carries_the_uptime_and_the_heap_figure_when_it_is_given_them():
    plain = boot(0.0, 1)
    full = DeviceBooted(
        **cast(Any, {**plain.model_dump(), "uptime_before_reset_s": 555.0}),
    ).model_copy(update={"free_heap_min_bytes": 38_000})

    assert (plain.uptime_before_reset_s, plain.free_heap_min_bytes) == (None, None)
    assert (full.uptime_before_reset_s, full.free_heap_min_bytes) == (555.0, 38_000)
    for field, value in (("uptime_before_reset_s", -1.0), ("free_heap_min_bytes", -1)):
        with pytest.raises(ValidationError, match=field):
            DeviceBooted(**cast(Any, {**plain.model_dump(), field: value}))


def test_a_mark_that_falls_at_every_boot_raises_the_signal_at_the_fifth():
    detector = HeapExhaustionDetector()

    seen = marks(detector, [40_000, 38_000, 36_000, 34_000, 32_000, 30_000, 28_000])

    assert [one is not None for one in seen] == [False] * 4 + [True] + [False] * 2
    signal = cast(HeapExhaustionSignal, seen[4])
    assert signal == HeapExhaustionSignal(
        device_id=DEVICE,
        mode_id="heap_leak",
        detect_sim_ts=240.0,
        since_sim_ts=0.0,
        boots=5,
        first_bytes=40_000,
        last_bytes=32_000,
        p_value=signal.p_value,
    )
    # Five values with no tie have 120 orders, and one of them falls at
    # every step: the two-sided p-value is 2 in 120.
    assert signal.p_value == pytest.approx(2 / 120)
    assert detector.falling(DEVICE)
    assert not detector.falling("line-02")


def test_four_falling_marks_are_too_few_for_the_test_at_its_default_level():
    detector = HeapExhaustionDetector()

    seen = marks(detector, [40_000, 30_000, 20_000, 10_000])

    # Four values have 24 orders: 2 in 24 is above 0.05.
    assert seen == [None] * 4
    assert not detector.falling(DEVICE)


def test_a_mark_that_stays_where_it_was_raises_nothing():
    detector = HeapExhaustionDetector()

    seen = marks(detector, [40_000] * 30)

    assert seen == [None] * 30
    assert not detector.falling(DEVICE)


def test_a_mark_that_rises_raises_nothing():
    seen = marks(HeapExhaustionDetector(), [10_000 + 1_000 * index for index in range(12)])

    assert seen == [None] * 12


def test_a_boot_that_is_no_panic_or_reports_no_heap_is_not_read():
    detector = HeapExhaustionDetector()
    heaps = [40_000, 38_000, 36_000, 34_000]

    seen = marks(detector, cast(list[int | None], heaps))
    # A watchdog boot with a lower mark, and a panic with none.
    seen.append(detector.observe(panic(300.0, 5, 32_000, reason="task_wdt")))
    seen.append(detector.observe(panic(360.0, 6, None)))
    assert seen == [None] * 6

    signal = detector.observe(panic(420.0, 7, 32_000))

    assert signal is not None
    assert (signal.boots, signal.since_sim_ts, signal.detect_sim_ts) == (5, 0.0, 420.0)


def test_one_fall_raises_one_signal_and_the_next_fall_raises_another():
    detector = HeapExhaustionDetector(window=5)

    seen = marks(detector, [50, 40, 30, 20, 10, 15, 5, 4, 3, 2])

    # The sixth mark is above the fifth, and the last five boots hold one
    # step up until the tenth.
    assert [one is not None for one in seen] == [False] * 4 + [True] + [False] * 4 + [True]
    again = cast(HeapExhaustionSignal, seen[9])
    assert (again.since_sim_ts, again.first_bytes, again.last_bytes) == (300.0, 15, 2)
    assert again.boots == 5


def test_the_trend_is_taken_over_the_last_boots_of_the_window():
    wide = HeapExhaustionDetector(window=12)
    narrow = HeapExhaustionDetector(window=5)
    heaps = cast(list[int | None], [10, 20, 30, 40, 50, 60, 70, 60, 50, 40, 30, 20])

    # The last five marks first fall at every step at the eleventh boot.
    assert [one is not None for one in marks(narrow, heaps)] == [False] * 10 + [True, False]
    # Seven marks that rise and five that fall are no fall over all twelve.
    assert marks(wide, heaps) == [None] * 12


def test_a_boot_event_delivered_twice_is_one_mark():
    detector = HeapExhaustionDetector()
    heaps = [40_000, 38_000, 36_000, 34_000]
    marks(detector, cast(list[int | None], heaps))

    assert detector.observe(panic(180.0, 4, 34_000)) is None
    assert detector.observe(panic(180.0, 3, 20_000)) is None
    signal = detector.observe(panic(240.0, 5, 32_000))

    assert signal is not None
    assert signal.boots == 5


def test_each_device_has_its_own_marks():
    detector = HeapExhaustionDetector()
    falling = [40_000, 38_000, 36_000, 34_000, 32_000]
    seen = []
    for index, heap in enumerate(falling):
        seen.append(detector.observe(panic(60.0 * index, index + 1, heap, "line-01")))
        seen.append(detector.observe(panic(60.0 * index + 1.0, index + 1, 40_000, "line-02")))

    raised = [one for one in seen if one is not None]
    assert [one.device_id for one in raised] == ["line-01"]
    assert (detector.falling("line-01"), detector.falling("line-02")) == (True, False)


def test_the_level_of_the_test_is_the_caller_s_to_give():
    strict = HeapExhaustionDetector(alpha=0.01)
    loose = HeapExhaustionDetector(alpha=0.1)
    heaps = cast(list[int | None], [70, 60, 50, 40, 30, 20, 10])

    # 2 in 24 at the fourth boot is under 0.1, and 2 in 720 at the sixth is
    # the first under 0.01.
    assert [one is not None for one in marks(loose, heaps)].index(True) == 3
    assert [one is not None for one in marks(strict, heaps)].index(True) == 5
    assert (strict.alpha, loose.alpha) == (0.01, 0.1)


def test_a_fall_is_raised_at_the_boot_that_confirms_it():
    plain = HeapExhaustionDetector()
    waits = HeapExhaustionDetector(confirm=3)
    heaps = cast(list[int | None], [40_000 - 2_000 * index for index in range(8)])

    assert (plain.confirm, waits.confirm) == (1, 3)
    assert [one is not None for one in marks(plain, heaps)].index(True) == 4
    seen = []
    confirmed = []
    for index, heap in enumerate(heaps):
        seen.append(waits.observe(panic(60.0 * index, index + 1, heap)))
        confirmed.append(waits.falling(DEVICE))

    # The test finds the fall at the fifth boot, and the seventh is the
    # third in a row at which it does.
    assert [one is not None for one in seen] == [False] * 6 + [True, False]
    assert confirmed == [False] * 6 + [True, True]
    signal = cast(HeapExhaustionSignal, seen[6])
    assert (signal.boots, signal.since_sim_ts, signal.detect_sim_ts) == (7, 0.0, 360.0)
    assert (signal.first_bytes, signal.last_bytes) == (40_000, 28_000)


def test_a_fall_found_at_one_boot_and_not_the_next_is_not_raised():
    plain = HeapExhaustionDetector(window=5)
    waits = HeapExhaustionDetector(window=5, confirm=2)
    heaps = cast(list[int | None], [50, 40, 30, 20, 10, 15, 5, 4, 3, 2, 1])

    # Five marks fall at every step at the fifth boot, and next at the
    # tenth: the sixth mark is above the fifth.
    assert [index for index, one in enumerate(marks(plain, heaps)) if one] == [4, 9]
    # The first fall is found at one boot alone, and the second at two.
    assert [index for index, one in enumerate(marks(waits, heaps)) if one] == [10]


def test_a_boot_that_finds_no_fall_starts_the_wait_again():
    detector = HeapExhaustionDetector(window=5, confirm=2)
    heaps = cast(list[int | None], [60, 50, 40, 30, 20, 10, 15, 5, 4, 3, 2, 1])
    seen = []
    confirmed = []
    for index, heap in enumerate(heaps):
        seen.append(detector.observe(panic(60.0 * index, index + 1, heap)))
        confirmed.append(detector.falling(DEVICE))

    assert [index for index, one in enumerate(seen) if one] == [5, 11]
    # The seventh mark is a step up, and the fall stands again at the
    # second boot in a row that holds none.
    assert confirmed == [False] * 5 + [True] + [False] * 5 + [True]


def test_what_a_heap_exhaustion_detector_refuses():
    for window in (2, 0, 2.5, True):
        with pytest.raises(ValueError, match="taken over 3 boots or more"):
            HeapExhaustionDetector(window=cast(Any, window))
    for confirm in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="confirmed at 1 boot or more"):
            HeapExhaustionDetector(confirm=cast(Any, confirm))
    with pytest.raises(ValueError):
        HeapExhaustionDetector(alpha=1.5)


# The record of a signal.


def test_each_signal_gives_the_seven_key_fields_of_the_detected_fault_event():
    (row,) = [
        line for line in DESIGN.splitlines() if line.startswith("| `fleet.fault.detected.v1`")
    ]
    key_fields = [part.split("`")[1] for part in row.split("|")[2].split(", ")]
    crash = cast(CrashLoopSignal, loop(CrashLoopDetector(), 100.0, 5)[4])
    sessions = DuplicateClientDetector(out_of_step=0)
    sessions.observe_boot(boot(0.0, 1, "poweron"))
    sessions.observe_birth(1.0, DEVICE, 0)
    twice = cast(DuplicateClientSignal, sessions.observe_birth(500.0, DEVICE, 1))
    heap = cast(
        HeapExhaustionSignal,
        marks(HeapExhaustionDetector(), [40_000, 38_000, 36_000, 34_000, 32_000])[4],
    )

    records = [crash.detected_record(), twice.detected_record(), heap.detected_record()]

    assert [list(record) for record in records] == [key_fields] * 3
    assert records == [
        {
            "detector_id": "crash_loop_rule",
            "device_id": DEVICE,
            "channel_id": None,
            "mode_id_guess": "crash_loop",
            "evidence_window": {"start_sim_ts": 0.0, "end_sim_ts": 400.0},
            "detect_sim_ts": 400.0,
            "confidence": None,
        },
        {
            "detector_id": "duplicate_client_rule",
            "device_id": DEVICE,
            "channel_id": None,
            "mode_id_guess": "duplicate_client_id",
            "evidence_window": {"start_sim_ts": 500.0, "end_sim_ts": 500.0},
            "detect_sim_ts": 500.0,
            "confidence": None,
        },
        {
            "detector_id": "heap_exhaustion_rule",
            "device_id": DEVICE,
            "channel_id": None,
            "mode_id_guess": "heap_leak",
            "evidence_window": {"start_sim_ts": 0.0, "end_sim_ts": 240.0},
            "detect_sim_ts": 240.0,
            "confidence": None,
        },
    ]
    assert [record["detector_id"] for record in records] == [
        CRASH_LOOP_DETECTOR_ID,
        DUPLICATE_CLIENT_DETECTOR_ID,
        HEAP_EXHAUSTION_DETECTOR_ID,
    ]


def test_the_record_of_a_signal_holds_nothing_the_signal_alone_knows():
    heap = cast(
        HeapExhaustionSignal,
        marks(HeapExhaustionDetector(), [40_000, 38_000, 36_000, 34_000, 32_000])[4],
    )

    record = heap.detected_record()

    # The p-value of the trend is not a confidence, and the record has no
    # place for the heap figures.
    assert record["confidence"] is None
    assert not {"p_value", "first_bytes", "last_bytes", "boots"} & set(record)
