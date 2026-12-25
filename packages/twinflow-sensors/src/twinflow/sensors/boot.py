"""The boot record of a device: why it reset, and how often it has.

WP-P3-04 and docs/design/iot-fleet.md 5.9 and 4.3. 5.9 has every boot
publish `iot.device.boot.v1` before anything else, and 4.3 lists its key
fields. The record is what a device knows about itself: the reason of the
reset, how long it had been up, and three counts it keeps across boots. It
is not an answer key. A device that reboots says so, and the fleet reads
it.

`ResetReason` has the sixteen members 5.9 lists, which that section takes
from the ESP-IDF enumeration `esp_reset_reason_t`: each name lowercased
with the `esp_rst_` prefix removed. The list here is the list of 5.9. The
ESP-IDF page was not read for this module, and VG-IOT-13, which holds the
member set to that page, is not run here.

A `BootLog` is the three counts of one device. `boot` takes the instant
of a boot and the reason of the reset before it, and returns the
`BootRecord` of that boot:

- `boot_count` is the number of boots, from 1.
- `brownout_count` is the number of them whose reason is `brownout`.
- `crash_loop_count` is the number of crash loops the device has entered.
  5.9 gives the rule of a crash loop: `boot_count` rises by at least
  `crash_loop_threshold` within `crash_loop_window_s` with a reset reason
  in the fault set. The defaults are those of the `crash_loop` block of
  section 6.4: 5 boots, 600 s, and six reasons.

Three things here are an ASSUMPTION of this module. 4.3 names
`crash_loop_count` and no rule for it: it rises by one at the boot that
makes the rule of 5.9 true, when the boot before it did not, so one loop
counts once however long it runs. A boot whose reason is not in the fault
set does not count toward the rule and does not end a loop: the loop ends
when fewer than the threshold of fault boots are left in the window. And
`uptime_before_reset_s` is the time from the boot before to the reset,
which the caller gives, and is null on the first boot of a log.

Not here: `free_heap_min_bytes`, the firmware version and hash, and the
OTA slot, which a simulated node of this package does not have. The record
carries the last three when the caller gives them and null when not, and
the heap figure is always null. The event envelope of the subject. The
brownout model of 5.9, so nothing here produces a `brownout` reset.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "CRASH_LOOP_THRESHOLD",
    "CRASH_LOOP_WINDOW_S",
    "FAULT_RESET_REASONS",
    "BootError",
    "BootLog",
    "BootRecord",
    "ResetReason",
]


class ResetReason(StrEnum):
    """Why a device reset, as docs/design/iot-fleet.md 5.9 lists the reasons."""

    UNKNOWN = "unknown"
    POWERON = "poweron"
    EXT = "ext"
    SW = "sw"
    PANIC = "panic"
    INT_WDT = "int_wdt"
    TASK_WDT = "task_wdt"
    WDT = "wdt"
    DEEPSLEEP = "deepsleep"
    BROWNOUT = "brownout"
    SDIO = "sdio"
    USB = "usb"
    JTAG = "jtag"
    EFUSE = "efuse"
    PWR_GLITCH = "pwr_glitch"
    CPU_LOCKUP = "cpu_lockup"


#: The reset reasons that count toward a crash loop, the default
#: `fault_reset_reasons` of the configuration block of the design.
FAULT_RESET_REASONS: tuple[ResetReason, ...] = (
    ResetReason.PANIC,
    ResetReason.INT_WDT,
    ResetReason.TASK_WDT,
    ResetReason.WDT,
    ResetReason.BROWNOUT,
    ResetReason.CPU_LOCKUP,
)
#: The default `crash_loop_threshold` of the same block, in boots.
CRASH_LOOP_THRESHOLD = 5
#: The default `crash_loop_window_s` of the same block.
CRASH_LOOP_WINDOW_S = 600.0


class BootError(ValueError):
    """A boot log, or a boot, that this module refuses."""


@dataclass(frozen=True, slots=True)
class BootRecord:
    """One boot of a device, as the device reports it."""

    device_id: str
    #: Sim time of the boot, seconds.
    at_s: float
    #: Why the device reset before this boot.
    reset_reason: ResetReason
    #: How long the device had been up when it reset. None on the first
    #: boot of a log, which has no boot before it.
    uptime_before_reset_s: float | None
    #: Boots of the device so far, this one among them.
    boot_count: int
    #: Crash loops the device has entered so far.
    crash_loop_count: int
    #: Boots so far whose reset reason is `brownout`.
    brownout_count: int
    firmware_version: str | None = None
    firmware_hash: str | None = None
    ota_slot: str | None = None

    def record(self) -> dict[str, Any]:
        """The key fields docs/design/iot-fleet.md 4.3 lists for `iot.device.boot.v1`."""
        return {
            "device_id": self.device_id,
            "reset_reason": str(self.reset_reason),
            "uptime_before_reset_s": self.uptime_before_reset_s,
            "boot_count": self.boot_count,
            "crash_loop_count": self.crash_loop_count,
            "brownout_count": self.brownout_count,
            "free_heap_min_bytes": None,
            "firmware_version": self.firmware_version,
            "firmware_hash": self.firmware_hash,
            "ota_slot": self.ota_slot,
            "ota_pending_verify": None,
        }


class BootLog:
    """The counts one device keeps across its boots.

    `crash_loop_threshold`, `crash_loop_window_s`, and
    `fault_reset_reasons` are the three keys of the `crash_loop` block of
    the design's configuration. `firmware_version`, `firmware_hash`, and
    `ota_slot` go on every record as given.
    """

    def __init__(
        self,
        device_id: str,
        *,
        crash_loop_threshold: int = CRASH_LOOP_THRESHOLD,
        crash_loop_window_s: float = CRASH_LOOP_WINDOW_S,
        fault_reset_reasons: Sequence[ResetReason | str] = FAULT_RESET_REASONS,
        firmware_version: str | None = None,
        firmware_hash: str | None = None,
        ota_slot: str | None = None,
    ) -> None:
        if not isinstance(device_id, str) or not device_id:
            raise BootError(f"a boot log is of a device with an id, and got {device_id!r}")
        if (
            isinstance(crash_loop_threshold, bool)
            or not isinstance(crash_loop_threshold, int)
            or crash_loop_threshold < 1
        ):
            raise BootError(
                f"a crash loop is a whole number of boots of 1 or more, "
                f"and got {crash_loop_threshold!r}"
            )
        if (
            isinstance(crash_loop_window_s, bool)
            or not isinstance(crash_loop_window_s, int | float)
            or not math.isfinite(crash_loop_window_s)
            or crash_loop_window_s <= 0.0
        ):
            raise BootError(
                f"a crash loop has a finite window above 0 seconds, and got {crash_loop_window_s!r}"
            )
        self._device_id = device_id
        self._threshold = crash_loop_threshold
        self._window_s = float(crash_loop_window_s)
        self._fault_reasons = frozenset(_reason(one) for one in fault_reset_reasons)
        self._firmware = (firmware_version, firmware_hash, ota_slot)
        self._records: list[BootRecord] = []
        self._faults: deque[float] = deque()
        self._in_loop = False
        self._brownouts = 0
        self._crash_loops = 0

    @property
    def device_id(self) -> str:
        return self._device_id

    @property
    def records(self) -> tuple[BootRecord, ...]:
        """Every boot so far, in order."""
        return tuple(self._records)

    @property
    def in_crash_loop(self) -> bool:
        """Whether the last boot found the device in a crash loop."""
        return self._in_loop

    def boot(
        self, at_s: float, reset_reason: ResetReason | str, *, reset_at_s: float | None = None
    ) -> BootRecord:
        """Record one boot, and return what the device reports of it.

        `reset_at_s` is the instant the device reset, which gives how long
        it had been up. It is given for every boot but the first of the
        log, and lies between the boot before and this one.
        """
        reason = _reason(reset_reason)
        if isinstance(at_s, bool) or not isinstance(at_s, int | float) or not math.isfinite(at_s):
            raise BootError(f"a boot is at a finite instant, and got {at_s!r}")
        uptime_s: float | None = None
        if not self._records:
            if reset_at_s is not None:
                raise BootError(
                    f"the first boot of {self._device_id!r} has no boot before it, so no "
                    "uptime before its reset"
                )
        else:
            before_s = self._records[-1].at_s
            if reset_at_s is None:
                raise BootError(
                    f"boot {len(self._records) + 1} of {self._device_id!r} follows a reset; "
                    "give the instant of the reset"
                )
            if not before_s <= reset_at_s <= at_s:
                raise BootError(
                    f"{self._device_id!r} booted at {before_s:g} s and boots again at {at_s:g} s; "
                    f"a reset at {reset_at_s:g} s is not between them"
                )
            uptime_s = reset_at_s - before_s
        if reason is ResetReason.BROWNOUT:
            self._brownouts += 1
        if reason in self._fault_reasons:
            self._faults.append(float(at_s))
        while self._faults and self._faults[0] <= at_s - self._window_s:
            self._faults.popleft()
        in_loop = len(self._faults) >= self._threshold
        if in_loop and not self._in_loop:
            self._crash_loops += 1
        self._in_loop = in_loop
        record = BootRecord(
            self._device_id,
            float(at_s),
            reason,
            uptime_s,
            len(self._records) + 1,
            self._crash_loops,
            self._brownouts,
            *self._firmware,
        )
        self._records.append(record)
        return record


def _reason(value: ResetReason | str) -> ResetReason:
    try:
        return ResetReason(value)
    except ValueError:
        raise BootError(
            f"{value!r} is not a reset reason; one is among "
            f"{', '.join(reason.value for reason in ResetReason)}"
        ) from None
