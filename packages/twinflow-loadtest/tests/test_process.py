"""The broker process, read from the text of `/proc/<pid>/stat` and `/proc/<pid>/status`."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

import pytest

from twinflow.loadtest import LoadTestError, ProcessProbe, ProcessReading
from twinflow.loadtest.process import UsageWatch, clock_ticks_per_s, read_proc, reading_from

SECOND = 10**9


def stat(utime: int = 300, stime: int = 200, started: int = 5000, name: str = "mosquitto") -> str:
    """The fields of proc(5): utime is the 14th, stime the 15th, and starttime the 22nd."""
    return (
        f"4242 ({name}) S 4200 4242 4242 0 -1 4194560 900 0 0 0 {utime} {stime} 0 0 20 0 1 0 "
        f"{started} 12345678 1600 18446744073709551615 1 1 0 0 0 0 0 4096 81923 0 0 0 17 2 0 0\n"
    )


def status(rss_kb: int = 6400) -> str:
    return f"Name:\tmosquitto\nState:\tS (sleeping)\nVmHWM:\t    9000 kB\nVmRSS:\t    {rss_kb} kB\n"


def test_a_reading_is_the_time_in_both_modes_and_the_resident_set() -> None:
    assert reading_from(stat(), status(), name="mosquitto") == ProcessReading(
        start_ticks=5000, cpu_ticks=500, rss_bytes=6400 * 1024
    )


@pytest.mark.parametrize("name", ["a b", "odd) S 1 (name", "sixteen-letters-"])
def test_a_name_with_spaces_or_parentheses_moves_no_field(name: str) -> None:
    found = reading_from(stat(name=name[:15]), status(), name=name)
    assert found is not None and (found.start_ticks, found.cpu_ticks) == (5000, 500)


@pytest.mark.parametrize(
    ("stat_text", "status_text"),
    [
        (stat(name="systemd"), status()),
        (stat(), "Name:\tmosquitto\nState:\tZ (zombie)\n"),
        ("4242 (mosquitto) S 1 2", status()),
        (stat().replace(" 300 ", " x "), status()),
        ("", ""),
    ],
)
def test_text_that_lacks_a_figure_gives_no_reading(stat_text: str, status_text: str) -> None:
    assert reading_from(stat_text, status_text, name="mosquitto") is None


def probe(files: Mapping[str, str], ticks_per_s: int | None = 100) -> ProcessProbe:
    return ProcessProbe(4242, "mosquitto", read=files.get, ticks_per_s=ticks_per_s)


def watched(
    *looks: tuple[int, str | None, str], ticks_per_s: int | None = 100
) -> tuple[float | None, float | None]:
    """The usage over looks at a time in seconds, each with the two texts it finds."""
    files: dict[str, str] = {}
    watch = UsageWatch(probe(files, ticks_per_s))
    for at, stat_text, status_text in looks:
        files.clear()
        if stat_text is not None:
            files.update({"4242/stat": stat_text, "4242/status": status_text})
        watch.look(at * SECOND)
    return watch.usage()


def test_the_usage_is_the_time_used_over_the_window_and_the_largest_memory() -> None:
    """500 ticks at 100 a second are 5 s of work, in a window of 20 s."""
    cpu, rss = watched(
        (10, stat(300, 200), status(6000)),
        (20, stat(400, 300), status(8000)),
        (30, stat(700, 300), status(7000)),
    )
    assert cpu == pytest.approx(25.0)
    assert rss == pytest.approx(8.192)


def test_an_idle_broker_is_zero_and_an_unread_one_is_none() -> None:
    assert watched((0, stat(), status()), (20, stat(), status()))[0] == 0.0
    whole = (0, stat(), status())
    for looks in (
        (),
        (whole,),
        (whole, (10, None, ""), (20, stat(), status())),
        (whole, (20, stat(started=9000), status())),
        (whole, whole),
    ):
        assert watched(*looks) == (None, None), looks
    assert watched(whole, (20, stat(), status()), ticks_per_s=None) == (None, None)


def test_a_probe_that_can_name_no_process_is_refused() -> None:
    for pid, name in ((0, "mosquitto"), (-1, "mosquitto"), (1, "")):
        with pytest.raises(LoadTestError):
            ProcessProbe(pid, name)


def test_a_file_this_system_does_not_have_is_none() -> None:
    assert read_proc("no-such-process/stat") is None


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux has these files")
def test_this_process_reads_itself_on_linux() -> None:
    name = read_proc("self/comm")
    assert name is not None and clock_ticks_per_s()
    found = ProcessProbe(os.getpid(), name.rstrip("\n"))()
    assert found is not None and found.rss_bytes > 0
