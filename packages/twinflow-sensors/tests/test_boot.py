"""The boot record of a device, and the counts it keeps across boots.

docs/design/iot-fleet.md 5.9 has every boot publish `iot.device.boot.v1`,
4.3 lists its key fields, and 6.4 gives the `crash_loop` block its
defaults. This file holds `ResetReason`, `BootRecord`, and `BootLog` to
those three places and to boots written by hand.
`packages/twinflow-sensors/tests/test_connection_faults.py` holds the boots
of an edge node in a crash loop.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.sensors import (
    CRASH_LOOP_THRESHOLD,
    CRASH_LOOP_WINDOW_S,
    FAULT_RESET_REASONS,
    BootError,
    BootLog,
    BootRecord,
    ResetReason,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DESIGN = (REPO_ROOT / "docs" / "design" / "iot-fleet.md").read_text(encoding="utf-8")
NODE = "line-01"


def _crashes(log: BootLog, period_s: float, count: int, start_s: float = 0.0) -> list[BootRecord]:
    """A power-on at `start_s`, then `count` watchdog boots a period apart."""
    records = [log.boot(start_s, ResetReason.POWERON)]
    for index in range(1, count + 1):
        at_s = start_s + index * period_s
        records.append(log.boot(at_s, ResetReason.TASK_WDT, reset_at_s=at_s - 20.0))
    return records


# What the design gives.


def test_the_reset_reasons_are_the_sixteen_the_design_lists():
    section = DESIGN[DESIGN.index("### 5.9 Reboot forensics") : DESIGN.index("Four derived fleet")]
    listed = [
        name.removeprefix("ESP_RST_").lower() for name in re.findall(r"ESP_RST_[A-Z_]+", section)
    ]

    assert "has sixteen members" in section
    assert [reason.value for reason in ResetReason] == listed
    assert len(listed) == 16


def test_the_crash_loop_defaults_are_those_of_the_configuration_block():
    block = DESIGN[DESIGN.index("    crash_loop:\n") :]

    assert f"crash_loop_threshold: {CRASH_LOOP_THRESHOLD} " in block
    assert f"crash_loop_window_s: {CRASH_LOOP_WINDOW_S:g} " in block
    (reasons,) = re.findall(r"fault_reset_reasons: \[([a-z_, ]+)\]", block)
    assert [reason.value for reason in FAULT_RESET_REASONS] == reasons.split(", ")


def test_a_record_has_the_key_fields_the_design_lists_for_the_event():
    (row,) = [line for line in DESIGN.splitlines() if line.startswith("| `iot.device.boot.v1` ")]
    fields = [name.strip("` ") for name in row.strip().strip("|").split("|")[1].split(", ")]

    record = BootLog(NODE).boot(0.0, ResetReason.POWERON).record()

    assert list(record) == fields
    assert json.loads(json.dumps(record)) == record


# One boot, and the next.


def test_the_first_boot_of_a_log_has_no_uptime_before_it():
    log = BootLog(NODE)

    first = log.boot(0.0, ResetReason.POWERON)

    assert first == BootRecord(NODE, 0.0, ResetReason.POWERON, None, 1, 0, 0)
    assert first.record() == {
        "device_id": NODE,
        "reset_reason": "poweron",
        "uptime_before_reset_s": None,
        "boot_count": 1,
        "crash_loop_count": 0,
        "brownout_count": 0,
        "free_heap_min_bytes": None,
        "firmware_version": None,
        "firmware_hash": None,
        "ota_slot": None,
        "ota_pending_verify": None,
    }
    assert (log.device_id, log.records, log.in_crash_loop) == (NODE, (first,), False)


def test_a_boot_after_a_reset_reports_how_long_the_device_had_been_up():
    log = BootLog(NODE)
    log.boot(100.0, ResetReason.POWERON)

    again = log.boot(745.0, "task_wdt", reset_at_s=700.0)

    assert again == BootRecord(NODE, 745.0, ResetReason.TASK_WDT, 600.0, 2, 0, 0)
    assert again.record()["reset_reason"] == "task_wdt"


def test_a_brownout_is_counted_apart():
    log = BootLog(NODE)
    log.boot(0.0, ResetReason.POWERON)

    browned = [
        log.boot(at_s, reason, reset_at_s=at_s - 1.0)
        for at_s, reason in ((10.0, "brownout"), (20.0, "panic"), (30.0, "brownout"))
    ]

    assert [(one.boot_count, one.brownout_count) for one in browned] == [(2, 1), (3, 1), (4, 2)]


def test_the_firmware_a_log_is_given_goes_on_every_record():
    log = BootLog(NODE, firmware_version="1.4.0", firmware_hash="f0" * 32, ota_slot="a")

    record = log.boot(0.0, ResetReason.POWERON).record()

    assert (record["firmware_version"], record["firmware_hash"], record["ota_slot"]) == (
        "1.4.0",
        "f0" * 32,
        "a",
    )
    assert (record["free_heap_min_bytes"], record["ota_pending_verify"]) == (None, None)


# The crash loop count.


def test_the_fifth_fault_boot_inside_the_window_enters_a_crash_loop():
    log = BootLog(NODE)

    records = _crashes(log, 100.0, 8)

    # The power-on is not a fault boot. The fifth watchdog boot is the
    # sixth boot of the log, 400 s after the first watchdog boot.
    assert [one.crash_loop_count for one in records] == [0, 0, 0, 0, 0, 1, 1, 1, 1]
    assert [one.boot_count for one in records] == list(range(1, 10))
    assert records[5].at_s == 500.0
    assert log.in_crash_loop


def test_boots_a_window_apart_never_make_a_crash_loop():
    log = BootLog(NODE)

    records = _crashes(log, 600.0, 40)

    assert {one.crash_loop_count for one in records} == {0}
    assert not log.in_crash_loop


def test_a_boot_a_whole_window_old_is_out_of_the_count():
    # Five fault boots 150 s apart span 600 s, so the first is a whole
    # window before the fifth and four are left.
    spread = _crashes(BootLog(NODE), 150.0, 6)
    # 149 s apart they span 596 s, and the fifth finds five.
    tight = _crashes(BootLog(NODE), 149.0, 6)

    assert {one.crash_loop_count for one in spread} == {0}
    assert [one.crash_loop_count for one in tight] == [0, 0, 0, 0, 0, 1, 1]


def test_one_loop_counts_once_and_a_second_loop_counts_again():
    log = BootLog(NODE)
    first = _crashes(log, 100.0, 10)

    quiet = log.boot(5_000.0, ResetReason.TASK_WDT, reset_at_s=4_980.0)
    second = [
        log.boot(5_000.0 + index * 100.0, ResetReason.PANIC, reset_at_s=4_990.0 + index * 100.0)
        for index in range(1, 6)
    ]

    assert first[-1].crash_loop_count == 1
    # One fault boot after a long stretch finds the window empty but for itself.
    assert (quiet.crash_loop_count, log.records[11].boot_count) == (1, 12)
    assert [one.crash_loop_count for one in second] == [1, 1, 1, 2, 2]


def test_a_boot_whose_reason_is_not_a_fault_does_not_count_toward_a_loop():
    log = BootLog(NODE)
    log.boot(0.0, ResetReason.POWERON)

    records = [
        log.boot(at_s, reason, reset_at_s=at_s - 1.0)
        for at_s, reason in (
            (100.0, "task_wdt"),
            (200.0, "sw"),
            (300.0, "task_wdt"),
            (400.0, "ext"),
            (500.0, "task_wdt"),
            (550.0, "task_wdt"),
            (560.0, "deepsleep"),
            (570.0, "task_wdt"),
        )
    ]

    # Eight boots in 470 s, and five of them with a fault reason: the loop
    # is entered at the fifth of those.
    assert [one.crash_loop_count for one in records] == [0, 0, 0, 0, 0, 0, 0, 1]


def test_the_threshold_the_window_and_the_fault_set_are_the_caller_s_to_give():
    log = BootLog(
        NODE, crash_loop_threshold=2, crash_loop_window_s=50.0, fault_reset_reasons=["sw"]
    )
    log.boot(0.0, ResetReason.POWERON)

    records = [
        log.boot(at_s, reason, reset_at_s=at_s - 1.0)
        for at_s, reason in ((10.0, "task_wdt"), (20.0, "sw"), (40.0, "sw"), (200.0, "sw"))
    ]

    assert [one.crash_loop_count for one in records] == [0, 0, 1, 1]
    assert not log.in_crash_loop


# What a log refuses.


def test_a_reset_is_between_the_boot_before_it_and_the_boot_after_it():
    log = BootLog(NODE)
    with pytest.raises(BootError, match="the first boot of 'line-01' has no boot before it"):
        log.boot(0.0, ResetReason.POWERON, reset_at_s=0.0)
    log.boot(100.0, ResetReason.POWERON)

    with pytest.raises(BootError, match="boot 2 of 'line-01' follows a reset"):
        log.boot(200.0, ResetReason.TASK_WDT)
    for reset_at_s in (99.0, 201.0):
        with pytest.raises(BootError, match="is not between them"):
            log.boot(200.0, ResetReason.TASK_WDT, reset_at_s=reset_at_s)
    # A refused boot is not counted.
    assert log.boot(200.0, ResetReason.TASK_WDT, reset_at_s=100.0).boot_count == 2


def test_a_boot_has_a_reset_reason_of_the_list_and_a_finite_instant():
    log = BootLog(NODE)

    with pytest.raises(BootError, match="'watchdog' is not a reset reason; one is among unknown"):
        log.boot(0.0, "watchdog")
    for at_s in (float("nan"), float("inf"), True, "0"):
        with pytest.raises(BootError, match="a boot is at a finite instant"):
            log.boot(cast(Any, at_s), ResetReason.POWERON)
    assert log.records == ()


def test_a_log_that_is_not_one_is_refused():
    with pytest.raises(BootError, match="a device with an id"):
        BootLog("")
    for threshold in (0, 2.5, True):
        with pytest.raises(BootError, match="a whole number of boots of 1 or more"):
            BootLog(NODE, crash_loop_threshold=cast(Any, threshold))
    for window_s in (0.0, float("inf"), True):
        with pytest.raises(BootError, match="a finite window above 0 seconds"):
            BootLog(NODE, crash_loop_window_s=cast(Any, window_s))
    with pytest.raises(BootError, match="'reboot' is not a reset reason"):
        BootLog(NODE, fault_reset_reasons=["reboot"])
