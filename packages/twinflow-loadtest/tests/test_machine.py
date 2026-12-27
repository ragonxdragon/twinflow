"""The hardware profile, read from the text of `/proc`."""

from __future__ import annotations

import pytest

from twinflow.loadtest import LoadTestError, hardware_from


def cpuinfo(cores: int, threads: int, model: str = "Example CPU 9000 @ 2.50GHz") -> str:
    """The file for one socket: a block per logical processor, siblings sharing a core id."""
    return "\n\n".join(
        f"processor\t: {n}\nmodel name\t: {model}\nphysical id\t: 0\n"
        f"core id\t\t: {n % cores}\nflags\t:"
        for n in range(cores * threads)
    )


def test_the_id_names_the_processor_and_counts_its_threads():
    found = hardware_from(
        cpuinfo(cores=2, threads=2),
        "MemTotal:       16373188 kB\nMemFree:  1 kB\n",
        {"PRETTY_NAME": "Example Linux 24.04"},
        "6.17.0",
        prefix="ref-gh",
    )

    assert found.id == "ref-gh-example-cpu-9000-2-50ghz-4"
    assert (found.physical_cores, found.logical_cores, found.ram_gb) == (2, 4, 16)
    assert (found.cpu_class, found.os) == ("Example CPU 9000 @ 2.50GHz", "Example Linux 24.04")


@pytest.mark.parametrize(
    ("processors", "memory"), [("", "MemTotal: 1024 kB\n"), (cpuinfo(1, 1), "MemFree: 1 kB\n")]
)
def test_a_machine_that_does_not_say_what_it_is_is_refused(processors: str, memory: str):
    with pytest.raises(LoadTestError, match="is not in /proc"):
        hardware_from(processors, memory, {}, "6.17.0", prefix="ref")
