"""Reboot forensics: three signals the fleet derives from boot events.

docs/design/iot-fleet.md 5.9 lists four fleet signals derived from
`iot.device.boot.v1`, each with the detector that raises it. This module
holds three of them:

    Crash loop   `boot_count` rises by at least `crash_loop_threshold`
                 (default 5) within `crash_loop_window_s` (default 600)
                 with `reset_reason` in the fault set.
                 Raised mode `crash_loop`, severity floor 8.

    Heap         `free_heap_min_bytes` trends down across boots with
    exhaustion   `reset_reason = panic`.
                 Raised mode `heap_leak`.

    Duplicate    `bdSeq` increments faster than `iot.device.boot.v1`
    client id    events arrive for the same `edge_node_id`.
                 Raised mode `duplicate_client_id`.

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

A `DuplicateClientDetector` takes the boot events and the NBIRTH messages
of a fleet in order. 5.9 has every boot publish its event before anything
else, so a birth with a boot before it is the session of that boot. A
birth with no boot since the birth before it is a session the node opened
without a reboot, which 5.9 has the fleet record as `bdseq_without_boot`.

Four more things are an ASSUMPTION of this module. A `bdSeq` increment is
counted as an NBIRTH of the edge node, and the rule does not compare the
value: two clients on one id each keep a `bdSeq` of their own, so the
values a listener hears from the pair do not rise together. 5.9 gives no
number for "faster", and the signal is raised at the first birth with no
boot unless the caller gives another threshold. One signal is raised for
an edge node. And a boot event whose `boot_count` is not above the last
one taken from the node is a repeat, as it is for the crash loop.

The rule reads no reason for a session. An edge node whose link drops and
comes back opens a session with no reboot as two clients on one id do, and
the rule as 5.9 words it raises both. `tests/test_duplicate_client_forensics.py`, at the
root of the repository, measures that.

The detector keeps one more count, and by default waits for it to reach 1.
One client takes the next `bdSeq` at each CONNECT, from 0 to 255 and then 0
again, so each of its births carries the `bdSeq` of the birth before plus
one. A birth that does not is `bdseq_out_of_step`. The count is on the
signal and in the counts of a node. The detector raises its signal only for
a node with `out_of_step` such births among the ones no boot came before,
which leaves a link that flaps alone. That wait, and its default of 1, are
an ASSUMPTION of this module too. An `out_of_step` of 0 reads no `bdSeq`.
A listener that missed a birth would see a
step that is not one, and two clients are in step at the births where one
takes the `bdSeq` the other would have taken.

A `HeapExhaustionDetector` takes the boot events of a fleet in order and
reads the ones whose reason is `panic`. 5.9 says the low-water mark
"trends down" and gives no test. Five things here are an ASSUMPTION of
this module: the trend is the Mann-Kendall test of `twinflow.fleet.pdm`,
at a level of 0.05 unless the caller gives another; it is taken over the
last ten panic boots of the device unless the caller gives another
window, and over no fewer than three; one signal is raised when the test
first says the series falls, and no other until a boot finds it does not;
a caller that gives a `confirm` above 1 has the signal wait until the
test has said so at that many panic boots in a row, and a boot at which
it does not starts the wait again; and a boot that reports no
`free_heap_min_bytes` is not read. With no tie among the values, the
two-sided test at 0.05 can not say a series falls on fewer than five
boots.

The test is run again at every panic boot, so a flat low-water mark with
some scatter is given many chances to look like a fall.
`tests/test_heap_exhaustion_forensics.py`, at the root of the repository,
measures how often that happens, and how much of it a `confirm` and a
longer window take away.

Each signal has a `detected_record`, the seven key fields 4.6 lists for
`fleet.fault.detected.v1` and the payload
`schemas/fleet/fault_detected/v1.json` publishes. The design names no
detector, so the three ids here are an ASSUMPTION of this module. The
window of a record runs from the oldest boot or birth the signal rests on
to the one that raised it, its channel is null, and its confidence is
null: a rule that came true gives none, and the p-value of the heap trend
is not one.

Not here: the brownout correlation, the last signal of 5.9. The health
score a signal feeds, so `severity_floor` is
carried and nothing applies it. The state change that quarantines a
device, which a caller builds from a `DuplicateClientSignal`, and the
broker ACL that refuses its publishes. The envelope of the event.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.fleet.pdm import MannKendall
from twinflow.fleet.registry import DUPLICATE_CLIENT_ID, DeviceBooted

__all__ = [
    "CRASH_LOOP_DETECTOR_ID",
    "CRASH_LOOP_MODE_ID",
    "CRASH_LOOP_SEVERITY_FLOOR",
    "CrashLoopConfig",
    "CrashLoopDetector",
    "CrashLoopSignal",
    "DUPLICATE_CLIENT_DETECTOR_ID",
    "DuplicateClientDetector",
    "DuplicateClientSignal",
    "HEAP_EXHAUSTION_DETECTOR_ID",
    "HEAP_EXHAUSTION_MODE_ID",
    "HeapExhaustionDetector",
    "HeapExhaustionSignal",
    "SessionCounts",
]

#: The reset reason 5.9 reads the heap low-water mark of.
_PANIC = "panic"

#: The id each rule gives itself in a detected-fault record.
CRASH_LOOP_DETECTOR_ID = "crash_loop_rule"
DUPLICATE_CLIENT_DETECTOR_ID = "duplicate_client_rule"
HEAP_EXHAUSTION_DETECTOR_ID = "heap_exhaustion_rule"


def _detected_record(
    detector_id: str, device_id: str, mode_id: str, since_sim_ts: float, detect_sim_ts: float
) -> dict[str, Any]:
    """The key fields docs/design/iot-fleet.md 4.6 lists for `fleet.fault.detected.v1`."""
    return {
        "detector_id": detector_id,
        "device_id": device_id,
        "channel_id": None,
        "mode_id_guess": mode_id,
        "evidence_window": {"start_sim_ts": since_sim_ts, "end_sim_ts": detect_sim_ts},
        "detect_sim_ts": detect_sim_ts,
        "confidence": None,
    }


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

    def detected_record(self) -> dict[str, Any]:
        """The signal as the payload of `fleet.fault.detected.v1`."""
        return _detected_record(
            CRASH_LOOP_DETECTOR_ID,
            self.device_id,
            self.mode_id,
            self.since_sim_ts,
            self.detect_sim_ts,
        )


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


class DuplicateClientSignal(BaseModel):
    """The sessions of an edge node outran its boots."""

    model_config = ConfigDict(frozen=True)

    device_id: str
    mode_id: Literal["duplicate_client_id"] = DUPLICATE_CLIENT_ID
    #: Sim time of the birth that made the rule true.
    detect_sim_ts: float
    #: Sim time of the first birth of the node that no boot came before.
    since_sim_ts: float
    #: Births of the node that no boot came before, this one among them.
    bdseq_without_boot: int
    #: Every birth and every boot taken from the node so far.
    births: int
    boots: int
    #: The `bdSeq` of the birth that made the rule true.
    bd_seq: int
    #: Births of the node so far whose `bdSeq` is not the one before plus
    #: one. A detector given an `out_of_step` of 0 does not read it.
    bdseq_out_of_step: int = 0

    def detected_record(self) -> dict[str, Any]:
        """The signal as the payload of `fleet.fault.detected.v1`."""
        return _detected_record(
            DUPLICATE_CLIENT_DETECTOR_ID,
            self.device_id,
            self.mode_id,
            self.since_sim_ts,
            self.detect_sim_ts,
        )


class SessionCounts(BaseModel):
    """What a duplicate client detector has counted for one edge node."""

    model_config = ConfigDict(frozen=True)

    births: int = 0
    boots: int = 0
    bdseq_without_boot: int = 0
    bdseq_out_of_step: int = 0
    raised: bool = False


#: A `bdSeq` is one byte: 255 is followed by 0.
_BDSEQ_MODULUS = 256


class _Sessions:
    __slots__ = (
        "bd_seq",
        "births",
        "boot_count",
        "boots",
        "out_of_step",
        "pending",
        "raised",
        "since",
        "stray",
        "without",
    )

    def __init__(self) -> None:
        self.births = 0
        self.boots = 0
        self.boot_count = -1
        #: Boots taken since the last birth.
        self.pending = 0
        self.without = 0
        self.since: float | None = None
        self.raised = False
        #: The `bdSeq` of the last birth. None before the first.
        self.bd_seq: int | None = None
        self.out_of_step = 0
        #: Births out of step that no boot came before.
        self.stray = 0


class DuplicateClientDetector:
    """The duplicate client id rule of 5.9, over the boots and the births of a fleet.

    `threshold` is how many births with no boot before them raise the
    signal. 5.9 gives no number, and the default is the first.
    `out_of_step` is how many of those births also have to carry a `bdSeq`
    that is not the one before plus one. The default is one such birth, and
    0 reads no `bdSeq`, which is the rule as 5.9 words it.
    A birth out of step that follows a boot is not counted: 5.4 keeps the
    `bdSeq` across a reboot, and has one that does not follow be a defect
    of that node which its boot record shows. The signal is raised at the
    first birth at which both counts are reached.
    """

    def __init__(self, *, threshold: int = 1, out_of_step: int = 1) -> None:
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
            raise ValueError(
                f"a duplicate client detector has a threshold of 1 birth or more, "
                f"and got {threshold!r}"
            )
        if isinstance(out_of_step, bool) or not isinstance(out_of_step, int) or out_of_step < 0:
            raise ValueError(
                f"a duplicate client detector waits for 0 births out of step or more, "
                f"and got {out_of_step!r}"
            )
        self.threshold = threshold
        self.out_of_step = out_of_step
        self._nodes: dict[str, _Sessions] = {}

    def observe_boot(self, event: DeviceBooted) -> None:
        """Take one boot event. A boot answers for the next birth of its node."""
        node = self._nodes.setdefault(event.device_id, _Sessions())
        if event.boot_count <= node.boot_count:
            return
        node.boot_count = event.boot_count
        node.boots += 1
        node.pending += 1

    def observe_birth(
        self, sim_ts: float, edge_node_id: str, bd_seq: int
    ) -> DuplicateClientSignal | None:
        """Take one NBIRTH of an edge node, and return the signal it raises or None.

        `bd_seq` is the `bdSeq` the birth carries. It goes on the signal,
        and a value that is not the one before plus one is counted as out
        of step. A detector given an `out_of_step` of 0 does not read
        that count.
        """
        if isinstance(bd_seq, bool) or not isinstance(bd_seq, int) or not 0 <= bd_seq < 256:
            raise ValueError(f"a bdSeq is a whole number from 0 to 255, and got {bd_seq!r}")
        node = self._nodes.setdefault(edge_node_id, _Sessions())
        node.births += 1
        stepped = node.bd_seq is None or bd_seq == (node.bd_seq + 1) % _BDSEQ_MODULUS
        if not stepped:
            node.out_of_step += 1
        node.bd_seq = bd_seq
        if node.pending:
            node.pending = 0
            return None
        node.without += 1
        if not stepped:
            node.stray += 1
        if node.since is None:
            node.since = sim_ts
        if node.raised or node.without < self.threshold:
            return None
        if node.stray < self.out_of_step:
            return None
        node.raised = True
        return DuplicateClientSignal(
            device_id=edge_node_id,
            detect_sim_ts=sim_ts,
            since_sim_ts=node.since,
            bdseq_without_boot=node.without,
            births=node.births,
            boots=node.boots,
            bd_seq=bd_seq,
            bdseq_out_of_step=node.out_of_step,
        )

    def counts(self, edge_node_id: str) -> SessionCounts:
        """What the detector has counted for one edge node. Zeros for one it has not seen."""
        node = self._nodes.get(edge_node_id)
        if node is None:
            return SessionCounts()
        return SessionCounts(
            births=node.births,
            boots=node.boots,
            bdseq_without_boot=node.without,
            bdseq_out_of_step=node.out_of_step,
            raised=node.raised,
        )


#: The mode 5.9 has the heap exhaustion detector raise.
HEAP_EXHAUSTION_MODE_ID = "heap_leak"


class HeapExhaustionSignal(BaseModel):
    """The heap low-water mark of a device falls across its panic boots."""

    model_config = ConfigDict(frozen=True)

    device_id: str
    mode_id: Literal["heap_leak"] = HEAP_EXHAUSTION_MODE_ID
    #: Sim time of the boot that made the trend.
    detect_sim_ts: float
    #: Sim time of the oldest boot the trend rests on.
    since_sim_ts: float
    #: Boots the trend rests on, the newest among them.
    boots: int
    #: `free_heap_min_bytes` of the oldest and of the newest of them.
    first_bytes: int
    last_bytes: int
    #: Two-sided p-value of the Mann-Kendall test over them.
    p_value: float

    def detected_record(self) -> dict[str, Any]:
        """The signal as the payload of `fleet.fault.detected.v1`."""
        return _detected_record(
            HEAP_EXHAUSTION_DETECTOR_ID,
            self.device_id,
            self.mode_id,
            self.since_sim_ts,
            self.detect_sim_ts,
        )


class _Heap:
    __slots__ = ("boot_count", "falling", "marks", "streak")

    def __init__(self, window: int) -> None:
        self.boot_count = -1
        #: The instant and the low-water mark of each boot in the window.
        self.marks: deque[tuple[float, int]] = deque(maxlen=window)
        #: Boots in a row, the newest among them, at which the test found a fall.
        self.streak = 0
        self.falling = False


class HeapExhaustionDetector:
    """The heap exhaustion rule of 5.9, over the boot events of a fleet.

    `window` is how many boots the trend is taken over, the newest among
    them, and `alpha` is the level of the Mann-Kendall test. `confirm` is
    how many boots in a row the test has to find the fall at before the
    signal is raised: 1 raises it at the first. 5.9 gives none of the
    three, and each is the caller's to change.
    """

    def __init__(self, *, window: int = 10, alpha: float = 0.05, confirm: int = 1) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 3:
            raise ValueError(
                f"a heap trend is taken over 3 boots or more, and got a window of {window!r}"
            )
        if isinstance(confirm, bool) or not isinstance(confirm, int) or confirm < 1:
            raise ValueError(
                f"a heap trend is confirmed at 1 boot or more in a row, and got {confirm!r}"
            )
        self.window = window
        self.confirm = confirm
        self._test = MannKendall(alpha=alpha)
        self._devices: dict[str, _Heap] = {}

    @property
    def alpha(self) -> float:
        return self._test.alpha

    def observe(self, event: DeviceBooted) -> HeapExhaustionSignal | None:
        """Take one boot event, and return the signal it raises or None.

        A boot whose reason is not `panic`, or that reports no
        `free_heap_min_bytes`, is not read.
        """
        device = self._devices.setdefault(event.device_id, _Heap(self.window))
        if event.boot_count <= device.boot_count:
            return None
        device.boot_count = event.boot_count
        if event.reset_reason != _PANIC or event.free_heap_min_bytes is None:
            return None
        device.marks.append((event.sim_ts, event.free_heap_min_bytes))
        if len(device.marks) < 3:
            return None
        result = self._test.test([mark for _, mark in device.marks])
        device.streak = device.streak + 1 if result.trend == "decreasing" else 0
        falling = device.streak >= self.confirm
        entered = falling and not device.falling
        device.falling = falling
        if not entered:
            return None
        return HeapExhaustionSignal(
            device_id=event.device_id,
            detect_sim_ts=event.sim_ts,
            since_sim_ts=device.marks[0][0],
            boots=len(device.marks),
            first_bytes=device.marks[0][1],
            last_bytes=device.marks[-1][1],
            p_value=result.p_value,
        )

    def falling(self, device_id: str) -> bool:
        """Whether the fall of the heap of the device stands confirmed at its last panic boot."""
        device = self._devices.get(device_id)
        return device is not None and device.falling
