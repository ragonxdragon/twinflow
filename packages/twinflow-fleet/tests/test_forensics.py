"""Two signals the fleet derives from boot events.

docs/design/iot-fleet.md 5.9 gives the rule of a crash loop and 6.4 its
defaults. This file holds `CrashLoopDetector` to both and to boot events
written by hand. `tests/test_crash_loop_forensics.py`, at the root of the
repository, runs it on the boots of an edge node in a crash loop.

5.9 gives the rule of a duplicate client id too. This file holds
`DuplicateClientDetector` to that row and to boots and births written by
hand, and `tests/test_duplicate_client_forensics.py` runs it on the
sessions of edge nodes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from twinflow.fleet import (
    CRASH_LOOP_MODE_ID,
    CRASH_LOOP_SEVERITY_FLOOR,
    CrashLoopConfig,
    CrashLoopDetector,
    CrashLoopSignal,
    DeviceBooted,
    DuplicateClientDetector,
    DuplicateClientSignal,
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
    detector = DuplicateClientDetector()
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
    detector = DuplicateClientDetector()
    detector.observe_boot(boot(0.0, 1, "poweron"))

    raised = [detector.observe_birth(100.0 * index + 1.0, DEVICE, index) for index in range(5)]

    assert [one is not None for one in raised] == [False, True, False, False, False]
    assert detector.counts(DEVICE) == SessionCounts(
        births=5, boots=1, bdseq_without_boot=4, raised=True
    )


def test_the_threshold_is_the_caller_s_to_give():
    detector = DuplicateClientDetector(threshold=3)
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


def test_boots_answer_for_one_birth_however_many_came_before_it():
    detector = DuplicateClientDetector()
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
    detector = DuplicateClientDetector()
    detector.observe_boot(boot(0.0, 1, "poweron"))
    detector.observe_birth(1.0, DEVICE, 0)

    detector.observe_boot(boot(0.0, 1, "poweron"))
    raised = detector.observe_birth(300.0, DEVICE, 1)

    assert raised is not None
    assert detector.counts(DEVICE).boots == 1


def test_each_edge_node_has_its_own_boots_and_births():
    detector = DuplicateClientDetector()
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
