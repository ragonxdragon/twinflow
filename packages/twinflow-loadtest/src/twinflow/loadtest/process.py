"""The processor time and the memory of the broker process, read from Linux `/proc`.

`ProcessProbe` reads one process, and `UsageWatch` holds the readings of one
load window. The driver in `twinflow.loadtest.broker` takes a reading when the
window opens, about once a second inside it, and when it closes.

A figure that cannot be read is None and never zero. That is the answer on a
system with no `/proc`, for a process that is not there, for one with another
name, and for one that restarted inside the window.

A broker in a container is a process of the host too. On a Linux host running
Docker directly, `docker inspect --format '{{.State.Pid}}' NAME` prints its
host process id. Where Docker runs in a virtual machine, as it does on a
desktop, that id belongs to the virtual machine. The process name is compared
for that reason: the same id on the host is another program.

ASSUMPTIONS of this module: 100 percent is one processor kept busy, as `top`
prints it, so a process with threads can pass 100. A megabyte is 10**6 bytes.
The memory is the largest resident set of the readings, so a peak between two
of them is missed.

Not here: child processes, which Mosquitto does not start, and the cgroup files
of a container, which hold the same process under a path that differs between
hosts.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from twinflow.loadtest.report import LoadTestError

#: The kernel keeps this much of a process name.
_NAME_LENGTH = 15

#: Where proc(5) puts utime, stime, and starttime, counted from the state field,
#: which is the first one after the name.
_UTIME, _STIME, _STARTTIME = 11, 12, 19

_RSS = re.compile(r"^VmRSS:\s+(\d+) kB$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class ProcessReading:
    """One look at a process: when it started, the time it has used, and its memory."""

    start_ticks: int
    cpu_ticks: int
    rss_bytes: int


def reading_from(stat: str, status: str, *, name: str) -> ProcessReading | None:
    """The reading in the text of `/proc/<pid>/stat` and `/proc/<pid>/status`.

    None when the process has another name, or when either text lacks a figure,
    as the status of a process that has ended does.
    """
    # The name is in parentheses and can hold spaces and parentheses itself.
    head, _, tail = stat.rpartition(")")
    fields = tail.split()
    memory = _RSS.search(status)
    if head.partition("(")[2] != name[:_NAME_LENGTH] or memory is None:
        return None
    if len(fields) <= _STARTTIME:
        return None
    used, system, started = fields[_UTIME], fields[_STIME], fields[_STARTTIME]
    if not (used.isdecimal() and system.isdecimal() and started.isdecimal()):
        return None
    return ProcessReading(
        start_ticks=int(started),
        cpu_ticks=int(used) + int(system),
        rss_bytes=int(memory[1]) * 1024,
    )


def read_proc(path: str) -> str | None:
    """The text of a file under `/proc`, or None when this system does not give it."""
    try:
        return Path("/proc", path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def clock_ticks_per_s() -> int | None:
    """The unit of the processor time in `/proc`, or None on a system that has none."""
    if os.name != "posix":
        return None
    return os.sysconf("SC_CLK_TCK")


@dataclass(frozen=True, slots=True)
class ProcessProbe:
    """Reads the process `pid`, when it is there and is called `name`.

    `read` gives the text of a path under `/proc`, or None.
    """

    pid: int
    name: str
    read: Callable[[str], str | None] = read_proc
    ticks_per_s: int | None = field(default_factory=clock_ticks_per_s)

    def __post_init__(self) -> None:
        if self.pid < 1:
            raise LoadTestError(f"{self.pid} is not a process id")
        if not self.name:
            raise LoadTestError("the name of the process is empty")

    def __call__(self) -> ProcessReading | None:
        """One reading, or None when there is none to be had."""
        stat, status = self.read(f"{self.pid}/stat"), self.read(f"{self.pid}/status")
        if stat is None or status is None:
            return None
        return reading_from(stat, status, name=self.name)


@dataclass(slots=True)
class UsageWatch:
    """The readings of one window, each with the time it was taken."""

    probe: ProcessProbe
    readings: list[tuple[int, ProcessReading | None]] = field(default_factory=list)

    def look(self, now_ns: int) -> None:
        """Take a reading."""
        self.readings.append((now_ns, self.probe()))

    def usage(self) -> tuple[float | None, float | None]:
        """The percent of one processor and the megabytes, or None for both.

        One missing reading leaves both out: the process was not there for the
        whole window.
        """
        seen = [reading for _, reading in self.readings if reading is not None]
        ticks_per_s = self.probe.ticks_per_s
        if len(seen) < 2 or len(seen) < len(self.readings) or not ticks_per_s:
            return None, None
        elapsed_s = (self.readings[-1][0] - self.readings[0][0]) / 1e9
        if elapsed_s <= 0 or len({reading.start_ticks for reading in seen}) > 1:
            return None, None
        busy_s = (seen[-1].cpu_ticks - seen[0].cpu_ticks) / ticks_per_s
        return 100.0 * busy_s / elapsed_s, max(reading.rss_bytes for reading in seen) / 1e6


__all__ = [
    "ProcessProbe",
    "ProcessReading",
    "UsageWatch",
    "clock_ticks_per_s",
    "read_proc",
    "reading_from",
]
