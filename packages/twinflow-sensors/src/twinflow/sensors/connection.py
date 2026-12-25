"""An edge node that loses its connection, and one that reboots in a loop.

WP-P3-04, docs/design/iot-fleet.md 5.12 and docs/design/variability-and-faults.md
C.4. C.4 gives fault class F-DEV-DROP the parameters `mean_up_s` and
`mean_down_s` and a two-state Markov onset, and says of its signature that
there is a sample gap, the will publishes the NDEATH, and no NBIRTH follows
until the node returns. It gives F-DEV-CRASHLOOP the parameters
`crash_period_s`, `boot_time_s`, and `jitter_s`, a cyclic onset, and a
signature of repeated NBIRTH with a `bdSeq` that goes up on each CONNECT and
wraps at 255.

`down_windows` turns one instance into the stretches its edge node has no
connection, before the run starts. 5.12 has the injector read a schedule
that is fixed up front and take no fault arrival inside the run loop, and
this is that step for a connection fault: every draw an instance takes is
taken here, from the stream `fault_stream` names for it (R6).

A `link_flap` instance is F-DEV-DROP. The node loses its connection at the
onset, stays down for an exponential time with the mean `mean_down_s`, stays
up for one with the mean `mean_up_s`, and so on until the instance clears.
A `watchdog_reset` instance is F-DEV-CRASHLOOP. Crash `k` falls at the onset
plus `k` periods plus a jitter, and the node is back `boot_time_s` later.
`panic_loop` and `heap_leak` are two more modes of the crash loops row of
5.12, with the same crashes. Their boots report the reason `panic` and a
`free_heap_min_bytes`, the low-water mark of the heap before the reset. 5.9
tells the two apart by that figure: flat across the boots of a code
defect, and falling across the boots of a leak.

A `DroppingEdgeNode` drives one `CatalogEdgeNode` through such windows. When
the connection is lost the session closes with nothing published, and the
driver hands back the will the session registered at its last CONNECT, which
is the NDEATH a server publishes on the node's behalf. While the node is
down its devices take their samples and their draws as on any other
instant, and nothing is sent: rule R6 of C.1 has a fault gate a publish and
never change the draws a stream takes. When the node returns it connects
again, which takes the next `bdSeq`, and publishes its birth certificates.

The driver keeps the boot record of its node, which docs/design/iot-fleet.md
5.9 has a device report at every boot. The start of the node is a boot with
the reason `poweron`. The return from a window of `watchdog_reset` is a boot
with the reason `task_wdt`, and `change` hands its `BootRecord` back. The
return of a link that flapped is no boot: the node kept running.

Ten things here are an ASSUMPTION of this module. The design names
`panic_loop` and `heap_leak` and gives neither a parameter past those of
the class. Here each takes `free_heap_min_bytes`, the figure its first
crash reports, and `heap_jitter_bytes`, the half width of a uniform draw
each crash adds, and `heap_leak` takes `heap_drop_bytes`, the fall from
one crash to the next. That states the signature of 5.9 as parameters and
models no allocator. The figure does not fall under zero. A sample that falls while
the node is down is taken and not sent in a crash loop as with a lost link,
though a node that is booting samples nothing: the draws of a sensor are
then the draws of the clean run. The mapping table of
5.12 lists five modes and three classes in its dropped connections row and
does not pair them, and `link_flap` is taken as a mode of F-DEV-DROP. A
link that flaps is down from the onset of its instance. The jitter of a
crash is uniform from zero to `jitter_s`. The will is published at the
instant the connection is lost, with no wait for a server to notice. A
window still open when its instance clears ends at the clear. A crash of
`watchdog_reset` reports the reason `task_wdt`, one of the three watchdog
reasons 5.9 lists. And the reset of a crash is the start of its window and
its boot is the end, so the uptime a boot reports runs from the boot before
it to the start of the window.

Not here: `n_devices` and `correlated`, the two parameters that spread one
F-DEV-DROP instance over a fleet, so an instance is addressed to one edge
node. The step onset of F-DEV-DROP. The configuration a reboot resets,
since a node has none. A message that carries the boot record: the driver
keeps it and publishes nothing of it. The deadband memory of a device,
which a reboot would lose and this module keeps. A node with a primary host
application.

Two monitors are the other side. C.4 names a fleet-health heartbeat timeout
and a message-gap monitor for F-DEV-DROP, and a births-per-hour chart, an
uptime monitor, and a configuration compliance audit for F-DEV-CRASHLOOP.
`MessageGapMonitor` and `BirthRateMonitor` are the second and the third of
those five. Each reads the arrivals a listener has and no answer key. The
heartbeat timeout is a part of fleet health and is not built. The uptime
monitor is `UptimeMonitor` of the `boot` module, which reads the boot
records the driver keeps. The audit is not built: a node has no
configuration.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.boot import BootLog, BootRecord, ResetReason
from twinflow.sensors.edge_node import CatalogEdgeNode, NodeStep
from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.signal_models import SampleContext
from twinflow.sensors.sparkplug import Message, MessageType

__all__ = [
    "BirthObservation",
    "BirthRateAlarm",
    "BirthRateCounts",
    "BirthRateMonitor",
    "CRASHLOOP_FAULT_ID",
    "ConnectionChange",
    "ConnectionFaultError",
    "DROP_FAULT_ID",
    "DownWindow",
    "DroppingEdgeNode",
    "HEAP_LEAK_MODE_ID",
    "LINK_FLAP_MODE_ID",
    "MessageGapAlarm",
    "MessageGapCounts",
    "MessageGapMonitor",
    "PANIC_LOOP_MODE_ID",
    "WATCHDOG_RESET_MODE_ID",
    "down_windows",
]

#: The two fault classes of variability-and-faults.md C.4.
DROP_FAULT_ID = "F-DEV-DROP"
CRASHLOOP_FAULT_ID = "F-DEV-CRASHLOOP"
#: A mode of the dropped connections row of iot-fleet.md 5.12.
LINK_FLAP_MODE_ID = "link_flap"
#: Three modes of the crash loops row of the same table.
WATCHDOG_RESET_MODE_ID = "watchdog_reset"
PANIC_LOOP_MODE_ID = "panic_loop"
HEAP_LEAK_MODE_ID = "heap_leak"

_FAULT_OF_MODE = {
    LINK_FLAP_MODE_ID: DROP_FAULT_ID,
    WATCHDOG_RESET_MODE_ID: CRASHLOOP_FAULT_ID,
    PANIC_LOOP_MODE_ID: CRASHLOOP_FAULT_ID,
    HEAP_LEAK_MODE_ID: CRASHLOOP_FAULT_ID,
}
#: The reset reason a node reports at the boot that ends a window of the
#: mode. A mode that is not here does not reboot the node.
_RESET_OF_MODE = {
    WATCHDOG_RESET_MODE_ID: ResetReason.TASK_WDT,
    PANIC_LOOP_MODE_ID: ResetReason.PANIC,
    HEAP_LEAK_MODE_ID: ResetReason.PANIC,
}
_CRASH_PARAMS = ("crash_period_s", "boot_time_s", "jitter_s")
_PARAMS_OF_MODE = {
    LINK_FLAP_MODE_ID: ("mean_up_s", "mean_down_s"),
    WATCHDOG_RESET_MODE_ID: _CRASH_PARAMS,
    PANIC_LOOP_MODE_ID: (*_CRASH_PARAMS, "free_heap_min_bytes", "heap_jitter_bytes"),
    HEAP_LEAK_MODE_ID: (
        *_CRASH_PARAMS,
        "free_heap_min_bytes",
        "heap_drop_bytes",
        "heap_jitter_bytes",
    ),
}
#: The parameters that may be zero. Every other one is above it.
_MAY_BE_ZERO = frozenset({"jitter_s", "free_heap_min_bytes", "heap_jitter_bytes"})


class ConnectionFaultError(ValueError):
    """A connection fault instance, a window, or a step that is refused."""


@dataclass(frozen=True, slots=True)
class DownWindow:
    """One stretch an edge node has no connection."""

    #: The instance that took the connection away.
    instance_id: str
    mode_id: str
    #: Sim time the connection is lost, seconds.
    down_s: float
    #: Sim time the node connects again, seconds.
    up_s: float
    #: The low-water mark of the heap the node reports at the boot that ends
    #: the window, bytes. None for a mode that reports none.
    free_heap_min_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.mode_id not in _FAULT_OF_MODE:
            raise ConnectionFaultError(
                f"{self.instance_id} has the mode {self.mode_id!r}; a connection fault is "
                f"one of {', '.join(sorted(_FAULT_OF_MODE))}"
            )
        if not (math.isfinite(self.down_s) and math.isfinite(self.up_s)):
            raise ConnectionFaultError(
                f"{self.instance_id} has a window from {self.down_s} to {self.up_s}"
            )
        if not self.up_s > self.down_s:
            raise ConnectionFaultError(
                f"{self.instance_id} is down at {self.down_s:g} s and up at {self.up_s:g} s, "
                "which is not after it"
            )

    @property
    def fault_id(self) -> str:
        return _FAULT_OF_MODE[self.mode_id]


@dataclass(frozen=True, slots=True)
class ConnectionChange:
    """One instant the connection of an edge node changed, and what a listener hears of it."""

    at_s: float
    instance_id: str
    #: True when the node connected again, False when it lost its connection.
    up: bool
    #: On a loss, the NDEATH the server publishes from the will. On a return,
    #: the NBIRTH of the node and then the DBIRTH of each device.
    messages: tuple[Message, ...]
    #: The boot record of a return that is a boot. None on a loss, and on
    #: the return of a node that kept running while its link was down.
    boot: BootRecord | None = None


def _params(fault: FaultInstance) -> dict[str, float]:
    """Check the parameters of one instance and read them."""
    if fault.mode_id not in _PARAMS_OF_MODE:
        raise ConnectionFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a connection fault is one "
            f"of {', '.join(sorted(_PARAMS_OF_MODE))}"
        )
    names = _PARAMS_OF_MODE[fault.mode_id]
    given = dict(fault.params)
    unknown = sorted(set(given) - set(names))
    missing = sorted(set(names) - set(given))
    if unknown or missing:
        raise ConnectionFaultError(
            f"{fault.instance_id} takes the parameters {', '.join(names)}; "
            f"missing {missing}, not known {unknown}"
        )
    read: dict[str, float] = {}
    for name in names:
        value = given[name]
        unit = "bytes" if name.endswith("_bytes") else "seconds"
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ConnectionFaultError(
                f"{fault.instance_id} has a {name} of {value!r}; it is a finite number of {unit}"
            )
        floor_is_zero = name in _MAY_BE_ZERO
        if value < 0.0 or (value == 0.0 and not floor_is_zero):
            raise ConnectionFaultError(
                f"{fault.instance_id} has a {name} of {value:g}; it is "
                f"{'at least' if floor_is_zero else 'above'} 0 {unit}"
            )
        read[name] = float(value)
    if _FAULT_OF_MODE[fault.mode_id] == CRASHLOOP_FAULT_ID and not (
        read["boot_time_s"] + read["jitter_s"] < read["crash_period_s"]
    ):
        raise ConnectionFaultError(
            f"{fault.instance_id} boots in {read['boot_time_s']:g} s with a jitter of "
            f"{read['jitter_s']:g} s; the two together are less than its crash_period_s of "
            f"{read['crash_period_s']:g} s, so the node is back before it next crashes"
        )
    return read


def down_windows(
    fault: FaultInstance, streams: Callable[[str], Any], *, until_s: float
) -> tuple[DownWindow, ...]:
    """The stretches one instance leaves its edge node with no connection.

    `until_s` is the end of the run. No window starts at or after it, or at
    or after the instant the instance clears. A window may end past
    `until_s`, and never past the clear.

    `streams` maps a stream name to its generator. A `link_flap` instance
    takes two draws a window, the time down and then the time up. An
    instance of a crash loop mode takes one draw a crash, and none when its
    `jitter_s` is zero. A `panic_loop` or a `heap_leak` instance takes one
    more a crash from its `heap` stream, and none when its
    `heap_jitter_bytes` is zero.
    """
    params = _params(fault)
    if not math.isfinite(until_s):
        raise ConnectionFaultError(f"a run ends at a finite instant, and got {until_s}")
    end = until_s if fault.clear_s is None else min(until_s, fault.clear_s)

    def window(down_s: float, down_for: float, heap: int | None = None) -> DownWindow:
        up_s = down_s + down_for
        if fault.clear_s is not None:
            up_s = min(up_s, fault.clear_s)
        return DownWindow(fault.instance_id, fault.mode_id, down_s, up_s, heap)

    windows: list[DownWindow] = []
    if fault.mode_id == LINK_FLAP_MODE_ID:
        rng = streams(fault_stream(DROP_FAULT_ID, fault.instance_id))
        down_s = fault.onset_s
        while down_s < end:
            down_for = float(rng.exponential(params["mean_down_s"]))
            up_for = float(rng.exponential(params["mean_up_s"]))
            # A draw of exactly zero is a loss that never happened.
            if down_for > 0.0:
                windows.append(window(down_s, down_for))
            down_s = down_s + down_for + up_for
        return tuple(windows)

    jitter_s = params["jitter_s"]
    rng = streams(fault_stream(CRASHLOOP_FAULT_ID, fault.instance_id)) if jitter_s else None
    reports_heap = "free_heap_min_bytes" in params
    heap_jitter = params.get("heap_jitter_bytes", 0.0)
    heap_rng = (
        streams(fault_stream(CRASHLOOP_FAULT_ID, fault.instance_id, "heap"))
        if heap_jitter
        else None
    )
    crash = 0
    while True:
        nominal_s = fault.onset_s + crash * params["crash_period_s"]
        if nominal_s >= end:
            break
        down_s = nominal_s + (float(rng.random()) * jitter_s if rng is not None else 0.0)
        if down_s < end:
            heap: int | None = None
            if reports_heap:
                level = params["free_heap_min_bytes"] - crash * params.get("heap_drop_bytes", 0.0)
                if heap_rng is not None:
                    level += (2.0 * float(heap_rng.random()) - 1.0) * heap_jitter
                heap = max(0, round(level))
            windows.append(window(down_s, params["boot_time_s"], heap))
        crash += 1
    return tuple(windows)


class DroppingEdgeNode:
    """One edge node of catalog devices, and the stretches it has no connection.

    `windows` are the down windows of the node, from `down_windows` of each
    of its instances. They are taken in time order, and two that overlap
    are refused. A node with a primary host application is refused: its
    births wait for a STATE message, which this driver does not carry.

    The caller owns the clock. `next_change_s` is the next instant the
    connection changes. The caller sets the clock of the node to it and
    calls `change`, which loses the connection or opens it again and returns
    what a listener hears. `sample` is `CatalogEdgeNode.sample`. While the
    node is down its step holds the outcomes of the samples, each one the
    deadband passed `unsent`, no message, and the count of the DDATA that
    were not sent.
    """

    def __init__(
        self,
        node: CatalogEdgeNode,
        windows: Sequence[DownWindow],
        *,
        boot_log: BootLog | None = None,
    ) -> None:
        if node.session.primary_host_id is not None:
            raise ConnectionFaultError(
                f"edge node {node.ids.edge_node_id!r} waits for the primary host "
                f"{node.session.primary_host_id!r} before it births, and this driver carries "
                "no STATE message"
            )
        ordered = sorted(windows, key=lambda one: (one.down_s, one.up_s, one.instance_id))
        for earlier, later in zip(ordered, ordered[1:], strict=False):
            if later.down_s < earlier.up_s:
                raise ConnectionFaultError(
                    f"{later.instance_id} takes the connection at {later.down_s:g} s, while "
                    f"{earlier.instance_id} has it down until {earlier.up_s:g} s"
                )
        self._node = node
        self._windows = tuple(ordered)
        self._boots = boot_log if boot_log is not None else BootLog(node.ids.edge_node_id)
        self._next = 0
        self._up = False
        self._started = False
        self._will: Message | None = None
        #: How many times the node has opened a session.
        self.connects = 0
        #: How many times the node has lost its connection.
        self.losses = 0

    @property
    def node(self) -> CatalogEdgeNode:
        return self._node

    @property
    def windows(self) -> tuple[DownWindow, ...]:
        """The down windows of the node, in time order."""
        return self._windows

    @property
    def is_up(self) -> bool:
        return self._up

    @property
    def boots(self) -> tuple[BootRecord, ...]:
        """The boot record of each boot of the node so far, in order."""
        return self._boots.records

    @property
    def next_change_s(self) -> float | None:
        """The next instant the connection changes. None when it does not change again."""
        if not self._up and self._started:
            return self._windows[self._next].up_s
        if self._next < len(self._windows):
            return self._windows[self._next].down_s
        return None

    def start(self, at_s: float = 0.0) -> tuple[Message, ...]:
        """Open the first session of the node, and return its birth certificates.

        `at_s` is the instant of the start, which is the first boot of the
        node: a power-on.
        """
        if self._started:
            raise ConnectionFaultError(
                f"edge node {self._node.ids.edge_node_id!r} has started already"
            )
        self._boots.boot(at_s, ResetReason.POWERON)
        self._started = True
        return self._open()

    def change(self) -> ConnectionChange:
        """Lose the connection or open it again, whichever comes next.

        The caller has set the clock of the node to `next_change_s`. A loss
        returns the will the session registered at its last CONNECT. A
        return opens a session, which takes the next `bdSeq`, and returns
        the birth certificates.
        """
        if not self._started:
            raise ConnectionFaultError(
                f"edge node {self._node.ids.edge_node_id!r} has not started; call start() first"
            )
        if self._next >= len(self._windows):
            raise ConnectionFaultError(
                f"the connection of edge node {self._node.ids.edge_node_id!r} does not change again"
            )
        window = self._windows[self._next]
        if self._up:
            self._node.session.connection_lost()
            self._up = False
            self.losses += 1
            will = self._will
            assert will is not None
            return ConnectionChange(window.down_s, window.instance_id, False, (will,))
        self._next += 1
        reason = _RESET_OF_MODE.get(window.mode_id)
        boot = (
            None
            if reason is None
            else self._boots.boot(
                window.up_s,
                reason,
                reset_at_s=window.down_s,
                free_heap_min_bytes=window.free_heap_min_bytes,
            )
        )
        return ConnectionChange(window.up_s, window.instance_id, True, self._open(), boot)

    def sample(self, contexts: SampleContext | Mapping[str, SampleContext]) -> NodeStep:
        """Sample the devices of the node, and publish while it is up.

        A sample at or after `next_change_s` is refused: the caller performs
        the change first, so that no sample goes out on a session that was
        lost, and none is skipped on one that had come back.
        """
        if not self._started:
            raise ConnectionFaultError(
                f"edge node {self._node.ids.edge_node_id!r} has not started; call start() first"
            )
        given = [contexts] if isinstance(contexts, SampleContext) else list(contexts.values())
        latest_s = max((ctx.at_s for ctx in given), default=None)
        change_s = self.next_change_s
        if latest_s is not None and change_s is not None and latest_s >= change_s:
            raise ConnectionFaultError(
                f"the connection of edge node {self._node.ids.edge_node_id!r} changes at "
                f"{change_s:g} s; perform the change before a sample at {latest_s:g} s"
            )
        return self._node.sample(contexts, connected=self._up)

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """One record an instance: its class, its mode, and its windows in time order.

        `windows` holds the instant each loss fell and the instant the node
        was back, which for a crash loop is each boot. The record is the
        answer key and is kept apart from the messages.
        """
        by_instance: dict[str, list[DownWindow]] = {}
        for window in self._windows:
            by_instance.setdefault(window.instance_id, []).append(window)
        return tuple(
            {
                "fault_id": held[0].fault_id,
                "mode_id": held[0].mode_id,
                "instance_id": instance_id,
                "edge_node_id": self._node.ids.edge_node_id,
                "windows": tuple((window.down_s, window.up_s) for window in held),
            }
            for instance_id, held in sorted(by_instance.items())
        )

    def _open(self) -> tuple[Message, ...]:
        self._will = self._node.session.connect().message
        self._up = True
        self.connects += 1
        return self._node.births()


# The detectors of the two faults, on the arrivals of one listener.

_NOT_FROM_A_NODE = (MessageType.STATE, MessageType.NCMD, MessageType.DCMD)


def _node_of(message: Message) -> tuple[str, str]:
    """The group and the edge node a message is of, from its topic."""
    parts = message.topic.split("/")
    if len(parts) < 4:
        raise ConnectionFaultError(
            f"{message.topic!r} is not the topic of a {message.message_type}"
        )
    return parts[1], parts[3]


class _Arrivals:
    """The time order two monitors hold their arrivals to."""

    def __init__(self) -> None:
        self._last_s: float | None = None

    def take(self, at_s: float) -> None:
        if not math.isfinite(at_s):
            raise ConnectionFaultError(f"an arrival is at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise ConnectionFaultError(
                f"an instant of {at_s:g} s follows one of {self._last_s:g} s; a monitor takes "
                "its arrivals and its checks in time order"
            )
        self._last_s = at_s


@dataclass(frozen=True, slots=True)
class MessageGapAlarm:
    """An edge node was silent for longer than the limit of its monitor."""

    #: Sim time the silence was found, seconds: the check that found it, or
    #: the arrival that ended it when no check came first.
    at_s: float
    group_id: str
    edge_node_id: str
    #: Sim time of the last message heard from the node before the silence.
    last_heard_s: float
    #: How long the node had been silent when the alarm was raised.
    silent_s: float
    limit_s: float

    @property
    def since_s(self) -> float:
        """Sim time the silence began, which is the last message heard."""
        return self.last_heard_s


@dataclass(frozen=True, slots=True)
class MessageGapCounts:
    """What a gap monitor has counted for one edge node."""

    #: Messages heard from the node.
    arrivals: int
    alarms: int
    #: Whether the silence the node is in now has raised its alarm.
    in_alarm: bool


class _Heard:
    __slots__ = ("alarms", "arrivals", "in_alarm", "last_s")

    def __init__(self, at_s: float) -> None:
        self.arrivals = 0
        self.alarms = 0
        self.in_alarm = False
        self.last_s = at_s


class MessageGapMonitor:
    """The message-gap monitor C.4 names for F-DEV-DROP, on the arrivals of one listener.

    The monitor reads the topic of each message and the instant it arrives,
    and no answer key. For each edge node it keeps the instant of the last
    message heard from the node. A silence longer than `limit_s` raises one
    alarm: at the first `check` that finds it, or at the arrival that ends
    it when no check came first. C.4 names the monitor and gives it no
    limit, so the caller gives one.

    A silence shows only as time passes, so the caller calls `check` on its
    own schedule, and an alarm is as late as that schedule makes it. A node
    the monitor has never heard is not watched.

    An NDEATH is not a message from the node: a server publishes it from
    the will. It does not end a silence, and it raises no alarm, since this
    monitor is the one that reads silence alone. STATE messages and
    commands are not from an edge node and are left out.
    """

    def __init__(self, *, limit_s: float) -> None:
        if (
            isinstance(limit_s, bool)
            or not isinstance(limit_s, int | float)
            or not math.isfinite(limit_s)
            or limit_s <= 0.0
        ):
            raise ConnectionFaultError(
                f"a gap monitor has a finite limit above 0 seconds, and got {limit_s!r}"
            )
        self._limit_s = float(limit_s)
        self._nodes: dict[tuple[str, str], _Heard] = {}
        self._order = _Arrivals()

    @property
    def limit_s(self) -> float:
        return self._limit_s

    def observe(self, at_s: float, message: Message) -> MessageGapAlarm | None:
        """Take one arrival. The alarm of the silence it ends, when no check raised it."""
        self._order.take(at_s)
        kind = message.message_type
        if kind in _NOT_FROM_A_NODE:
            return None
        key = _node_of(message)
        if kind is MessageType.NDEATH:
            return None
        node = self._nodes.get(key)
        if node is None:
            node = self._nodes[key] = _Heard(at_s)
            node.arrivals = 1
            return None
        alarm = self._alarm(node, key, at_s)
        node.arrivals += 1
        node.last_s = at_s
        node.in_alarm = False
        return alarm

    def check(self, at_s: float) -> tuple[MessageGapAlarm, ...]:
        """The alarms of the silences longer than the limit at `at_s`, in order of node."""
        self._order.take(at_s)
        alarms = [self._alarm(node, key, at_s) for key, node in sorted(self._nodes.items())]
        return tuple(alarm for alarm in alarms if alarm is not None)

    def counts(self, group_id: str, edge_node_id: str) -> MessageGapCounts:
        """What the monitor has counted for one edge node, all zero for one it has not heard."""
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            return MessageGapCounts(0, 0, False)
        return MessageGapCounts(node.arrivals, node.alarms, node.in_alarm)

    def _alarm(self, node: _Heard, key: tuple[str, str], at_s: float) -> MessageGapAlarm | None:
        silent_s = at_s - node.last_s
        if node.in_alarm or silent_s <= self._limit_s:
            return None
        node.in_alarm = True
        node.alarms += 1
        return MessageGapAlarm(at_s, key[0], key[1], node.last_s, silent_s, self._limit_s)


@dataclass(frozen=True, slots=True)
class BirthRateAlarm:
    """An edge node was born more often than the limit of its chart allows."""

    #: Sim time of the NBIRTH that took the count over the limit, seconds.
    at_s: float
    group_id: str
    edge_node_id: str
    #: NBIRTH messages of the node in the window, this one among them.
    births: int
    window_s: float
    limit: int
    #: Sim time of the oldest NBIRTH of the window, seconds.
    since_s: float


@dataclass(frozen=True, slots=True)
class BirthObservation:
    """What a births chart made of one NBIRTH."""

    at_s: float
    group_id: str
    edge_node_id: str
    #: NBIRTH messages of the node in the window, this one among them. The
    #: point the chart plots.
    births: int
    #: The alarm this NBIRTH raised. None for one that raised none.
    alarm: BirthRateAlarm | None


@dataclass(frozen=True, slots=True)
class BirthRateCounts:
    """What a births chart has counted for one edge node."""

    #: Every NBIRTH heard from the node.
    births: int
    alarms: int
    in_alarm: bool


class _Born:
    __slots__ = ("alarms", "births", "in_alarm", "window")

    def __init__(self) -> None:
        self.births = 0
        self.alarms = 0
        self.in_alarm = False
        self.window: deque[float] = deque()


class BirthRateMonitor:
    """The births-per-hour chart C.4 names for F-DEV-CRASHLOOP, on one listener's arrivals.

    The chart reads the topic of each NBIRTH and the instant it arrives,
    and no answer key. For each edge node it counts the NBIRTH messages
    that arrived in the last `window_s`, the newest among them. One alarm
    is raised when the count goes over `limit`, and no other until an
    NBIRTH finds the count back at or under it.

    `window_s` is an hour unless the caller gives another. C.4 names the
    chart and gives it no limit, so the caller gives one. The chart reads a
    birth only: a count that falls as time passes shows at the next NBIRTH
    and not before.
    """

    def __init__(self, *, limit: int, window_s: float = 3_600.0) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ConnectionFaultError(
                f"a births chart has a limit of 1 birth or more, and got {limit!r}"
            )
        if (
            isinstance(window_s, bool)
            or not isinstance(window_s, int | float)
            or not math.isfinite(window_s)
            or window_s <= 0.0
        ):
            raise ConnectionFaultError(
                f"a births chart has a finite window above 0 seconds, and got {window_s!r}"
            )
        self._limit = limit
        self._window_s = float(window_s)
        self._nodes: dict[tuple[str, str], _Born] = {}
        self._order = _Arrivals()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_s(self) -> float:
        return self._window_s

    def observe(self, at_s: float, message: Message) -> BirthObservation | None:
        """Take one arrival, and say what it shows. None for anything but an NBIRTH."""
        self._order.take(at_s)
        if message.message_type is not MessageType.NBIRTH:
            return None
        key = _node_of(message)
        node = self._nodes.setdefault(key, _Born())
        node.births += 1
        node.window.append(at_s)
        while node.window[0] <= at_s - self._window_s:
            node.window.popleft()
        births = len(node.window)
        alarm = None
        if births <= self._limit:
            node.in_alarm = False
        elif not node.in_alarm:
            node.in_alarm = True
            node.alarms += 1
            alarm = BirthRateAlarm(
                at_s, key[0], key[1], births, self._window_s, self._limit, node.window[0]
            )
        return BirthObservation(at_s, key[0], key[1], births, alarm)

    def counts(self, group_id: str, edge_node_id: str) -> BirthRateCounts:
        """What the chart has counted for one edge node, all zero for one it has not heard."""
        node = self._nodes.get((group_id, edge_node_id))
        if node is None:
            return BirthRateCounts(0, 0, False)
        return BirthRateCounts(node.births, node.alarms, node.in_alarm)
