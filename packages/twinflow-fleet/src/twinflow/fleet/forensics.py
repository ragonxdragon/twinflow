"""Reboot forensics: two signals the fleet derives from boot events.

docs/design/iot-fleet.md 5.9 lists four fleet signals derived from
`iot.device.boot.v1`, each with the detector that raises it. This module
holds the first and the last:

    Crash loop   `boot_count` rises by at least `crash_loop_threshold`
                 (default 5) within `crash_loop_window_s` (default 600)
                 with `reset_reason` in the fault set.
                 Raised mode `crash_loop`, severity floor 8.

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
the rule raises both. `tests/test_duplicate_client_forensics.py`, at the
root of the repository, measures that.

The detector keeps one count the rule does not read. One client takes the
next `bdSeq` at each CONNECT, from 0 to 255 and then 0 again, so each of
its births carries the `bdSeq` of the birth before plus one. A birth that
does not is `bdseq_out_of_step`. The count is on the signal and in the
counts of a node, for a caller that wants to tell the two cases apart, and
nothing here acts on it. A listener that missed a birth would see a step
that is not one too.

Not here: the other two signals of 5.9, the brownout correlation and the
heap exhaustion. The health score a signal feeds, so `severity_floor` is
carried and nothing applies it. The state change that quarantines a
device, which a caller builds from a `DuplicateClientSignal`, and the
broker ACL that refuses its publishes.
"""

from __future__ import annotations

from collections import deque
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.fleet.registry import DUPLICATE_CLIENT_ID, DeviceBooted

__all__ = [
    "CRASH_LOOP_MODE_ID",
    "CRASH_LOOP_SEVERITY_FLOOR",
    "CrashLoopConfig",
    "CrashLoopDetector",
    "CrashLoopSignal",
    "DuplicateClientDetector",
    "DuplicateClientSignal",
    "SessionCounts",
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
    #: one. The rule does not read it.
    bdseq_out_of_step: int = 0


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


class DuplicateClientDetector:
    """The duplicate client id rule of 5.9, over the boots and the births of a fleet.

    `threshold` is how many births with no boot before them raise the
    signal. 5.9 gives no number, and the default is the first.
    """

    def __init__(self, *, threshold: int = 1) -> None:
        if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
            raise ValueError(
                f"a duplicate client detector has a threshold of 1 birth or more, "
                f"and got {threshold!r}"
            )
        self.threshold = threshold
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

        `bd_seq` is the `bdSeq` the birth carries. The rule does not read
        it. It goes on the signal, and a value that is not the one before
        plus one is counted as out of step.
        """
        if isinstance(bd_seq, bool) or not isinstance(bd_seq, int) or not 0 <= bd_seq < 256:
            raise ValueError(f"a bdSeq is a whole number from 0 to 255, and got {bd_seq!r}")
        node = self._nodes.setdefault(edge_node_id, _Sessions())
        node.births += 1
        if node.bd_seq is not None and bd_seq != (node.bd_seq + 1) % _BDSEQ_MODULUS:
            node.out_of_step += 1
        node.bd_seq = bd_seq
        if node.pending:
            node.pending = 0
            return None
        node.without += 1
        if node.since is None:
            node.since = sim_ts
        if node.raised or node.without < self.threshold:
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
