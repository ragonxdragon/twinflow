"""Reboot forensics: the crash loop signal the fleet derives from boot events.

docs/design/iot-fleet.md 5.9 lists four fleet signals derived from
`iot.device.boot.v1`, each with the detector that raises it. This module
holds the first:

    Crash loop   `boot_count` rises by at least `crash_loop_threshold`
                 (default 5) within `crash_loop_window_s` (default 600)
                 with `reset_reason` in the fault set.
                 Raised mode `crash_loop`, severity floor 8.

A `CrashLoopDetector` takes the boot events of a fleet in order and raises
one `CrashLoopSignal` when a device enters a crash loop. The defaults of a
`CrashLoopConfig` are those of the `crash_loop` block of 6.4.

Three things here are an ASSUMPTION of this module. The rule counts the
boots a device reports with a fault reason inside the window, the newest
among them, and a boot is in the window when it is less than
`crash_loop_window_s` before the newest. A boot event whose `boot_count`
is not above the last one taken from the device is a repeat of a boot
already counted and is left out, so a redelivered event does not make a
loop. And one loop raises one signal: no other is raised for the device
until fewer than the threshold of fault boots are left in the window.

Not here: the other three signals of 5.9, the brownout correlation, the
heap exhaustion, and the duplicate client id. The health score a signal
feeds, so `severity_floor` is carried and nothing applies it.
"""

from __future__ import annotations

from collections import deque
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.fleet.registry import DeviceBooted

__all__ = [
    "CRASH_LOOP_MODE_ID",
    "CRASH_LOOP_SEVERITY_FLOOR",
    "CrashLoopConfig",
    "CrashLoopDetector",
    "CrashLoopSignal",
]

#: The mode 5.9 has the crash loop detector raise.
CRASH_LOOP_MODE_ID = "crash_loop"
#: The severity floor 5.9 gives that mode.
CRASH_LOOP_SEVERITY_FLOOR = 8


class CrashLoopConfig(BaseModel):
    """The `crash_loop` block of docs/design/iot-fleet.md 6.4, with its defaults."""

    model_config = ConfigDict(frozen=True)

    crash_loop_threshold: int = Field(default=5, gt=0)
    crash_loop_window_s: float = Field(default=600.0, gt=0)
    fault_reset_reasons: tuple[str, ...] = (
        "panic",
        "int_wdt",
        "task_wdt",
        "wdt",
        "brownout",
        "cpu_lockup",
    )


class CrashLoopSignal(BaseModel):
    """A device entered a crash loop."""

    model_config = ConfigDict(frozen=True)

    device_id: str
    mode_id: Literal["crash_loop"] = CRASH_LOOP_MODE_ID
    severity_floor: int = CRASH_LOOP_SEVERITY_FLOOR
    #: Sim time of the boot that made the rule true.
    detect_sim_ts: float
    #: Sim time of the oldest fault boot of the window.
    since_sim_ts: float
    #: Fault boots in the window, the newest among them.
    boots: int
    #: The `boot_count` the device reported at the boot that made the rule true.
    boot_count: int


class _Device:
    __slots__ = ("boot_count", "faults", "in_loop")

    def __init__(self) -> None:
        self.boot_count = -1
        self.faults: deque[float] = deque()
        self.in_loop = False


class CrashLoopDetector:
    """The crash loop rule of 5.9, over the boot events of a fleet."""

    def __init__(self, config: CrashLoopConfig | None = None) -> None:
        self.config = config or CrashLoopConfig()
        self._faults = frozenset(self.config.fault_reset_reasons)
        self._devices: dict[str, _Device] = {}

    def observe(self, event: DeviceBooted) -> CrashLoopSignal | None:
        """Take one boot event, and return the signal it raises or None."""
        device = self._devices.setdefault(event.device_id, _Device())
        if event.boot_count <= device.boot_count:
            return None
        device.boot_count = event.boot_count
        if event.reset_reason in self._faults:
            device.faults.append(event.sim_ts)
        while device.faults and device.faults[0] <= event.sim_ts - self.config.crash_loop_window_s:
            device.faults.popleft()
        in_loop = len(device.faults) >= self.config.crash_loop_threshold
        entered = in_loop and not device.in_loop
        device.in_loop = in_loop
        if not entered:
            return None
        return CrashLoopSignal(
            device_id=event.device_id,
            detect_sim_ts=event.sim_ts,
            since_sim_ts=device.faults[0],
            boots=len(device.faults),
            boot_count=event.boot_count,
        )

    def in_crash_loop(self, device_id: str) -> bool:
        """Whether the last boot taken from the device found it in a crash loop."""
        device = self._devices.get(device_id)
        return device is not None and device.in_loop
