"""The machine a curve was recorded on, read from the machine.

A hosted runner is not one machine: two runs of one job can land on different
processors. The profile id carries the processor, so a curve meets only a
baseline that was recorded on the same one.
"""

from __future__ import annotations

import os
import platform
import re
from collections.abc import Mapping
from pathlib import Path

from twinflow.loadtest.report import HardwareProfile, LoadTestError

_CPUINFO = Path("/proc/cpuinfo")
_MEMINFO = Path("/proc/meminfo")


def _processors(cpuinfo: str) -> list[dict[str, str]]:
    blocks = [block for block in cpuinfo.split("\n\n") if block.strip()]
    return [
        {
            key.strip(): value.strip()
            for key, _, value in (line.partition(":") for line in block.splitlines())
        }
        for block in blocks
    ]


def hardware_from(
    cpuinfo: str, meminfo: str, release: Mapping[str, str], kernel: str, *, prefix: str
) -> HardwareProfile:
    """The profile in the text of `/proc/cpuinfo`, `/proc/meminfo`, and the OS release file."""
    processors = [each for each in _processors(cpuinfo) if "processor" in each]
    model = processors[0].get("model name", "") if processors else ""
    memory = re.search(r"^MemTotal:\s+(\d+) kB$", meminfo, re.MULTILINE)
    if not model or memory is None:
        raise LoadTestError("the processor model or the memory size is not in /proc")
    cores = {(each.get("physical id"), each.get("core id")) for each in processors}
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
    return HardwareProfile(
        id=f"{prefix}-{slug}-{len(processors)}",
        cpu_class=model,
        physical_cores=len(cores),
        logical_cores=len(processors),
        ram_gb=max(1, round(int(memory[1]) / 2**20)),
        storage_class="unused: the historian holds a run in memory",
        os=release.get("PRETTY_NAME", "unknown"),
        kernel=kernel,
    )


def this_machine(prefix: str) -> HardwareProfile:
    """The profile of this machine. It reads `/proc`, so it runs on Linux."""
    if not (_CPUINFO.exists() and _MEMINFO.exists() and os.name == "posix"):
        raise LoadTestError("the hardware profile is read from /proc, which this system lacks")
    return hardware_from(
        _CPUINFO.read_text(encoding="utf-8"),
        _MEMINFO.read_text(encoding="utf-8"),
        platform.freedesktop_os_release(),
        platform.release(),
        prefix=prefix,
    )


__all__ = ["hardware_from", "this_machine"]
