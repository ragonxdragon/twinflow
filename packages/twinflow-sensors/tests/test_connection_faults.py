"""An edge node that loses its connection, and one that reboots in a loop.

docs/design/variability-and-faults.md C.4 gives fault class F-DEV-DROP a
two-state Markov onset and the signature of a sample gap, an NDEATH from the
will, and no NBIRTH until the node returns. It gives F-DEV-CRASHLOOP a
cyclic onset and the signature of repeated NBIRTH with a `bdSeq` that goes
up on each CONNECT and wraps at 255.

The first half holds `down_windows` on draws written by hand. The second
half drives an edge node of catalog devices through the windows and holds
what a host application hears. One test holds, on the session model, the
behavior row VG-VAR-10 of the validation table of that document names. The
row stays pending: no broker runs here, and the test delivers the will.

The last part holds `panic_loop` and `heap_leak`, the two crash loop modes
whose boots report a heap low-water mark, to docs/design/iot-fleet.md 5.9
and 5.12.
"""

from __future__ import annotations

import statistics
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    BDSEQ_METRIC,
    CRASHLOOP_FAULT_ID,
    DROP_FAULT_ID,
    HEAP_LEAK_MODE_ID,
    LINK_FLAP_MODE_ID,
    PANIC_LOOP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
    BootLog,
    BootRecord,
    CatalogDevice,
    CatalogEdgeNode,
    ConnectionChange,
    ConnectionFaultError,
    Disposition,
    DownWindow,
    DroppingEdgeNode,
    FaultInstance,
    HostAppSession,
    Message,
    MessageType,
    ResetReason,
    SampleContext,
    SparkplugIds,
    down_windows,
    label_leaks,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
IOT_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
HOUR = 3600.0
QUARTER = 900.0
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
FLAP = "F-DEV-DROP.0001"
CRASH = "F-DEV-CRASHLOOP.0001"


class Streams:
    """The generator of a named stream of one seed, with the names asked for."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed
        self.asked: list[str] = []

    def __call__(self, stream: str) -> Any:
        self.asked.append(stream)
        return generator_for(stream, base_seed=self._seed)


class Scripted:
    """A generator that returns the draws it is given, and says which it was asked for."""

    def __init__(self, draws: list[float]) -> None:
        self._draws = list(draws)
        self.taken: list[tuple[str, float | None]] = []

    def __call__(self, stream: str) -> Any:
        return self

    def exponential(self, mean: float) -> float:
        self.taken.append(("exponential", mean))
        return self._draws.pop(0)

    def random(self) -> float:
        self.taken.append(("random", None))
        return self._draws.pop(0)


def flap(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = FLAP,
    **params: Any,
) -> FaultInstance:
    given = {"mean_down_s": 300.0, "mean_up_s": 3_600.0, **params}
    return FaultInstance(
        instance_id, LINK_FLAP_MODE_ID, onset_s, clear_s, tuple(sorted(given.items()))
    )


def crash(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = CRASH,
    **params: Any,
) -> FaultInstance:
    given = {"boot_time_s": 45.0, "crash_period_s": 600.0, "jitter_s": 30.0, **params}
    return FaultInstance(
        instance_id, WATCHDOG_RESET_MODE_ID, onset_s, clear_s, tuple(sorted(given.items()))
    )


def spans(windows: tuple[DownWindow, ...]) -> list[tuple[float, float]]:
    return [(window.down_s, window.up_s) for window in windows]


def _row(path: Path, start: str) -> list[str]:
    (row,) = [
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


# The design rows.


def test_the_parameters_are_the_ones_the_fault_table_gives_the_two_classes():
    drop = _row(FAULT_DESIGN, "| F-DEV-DROP ")
    loop = _row(FAULT_DESIGN, "| F-DEV-CRASHLOOP ")

    assert drop[0] == DROP_FAULT_ID
    assert drop[4] == "`mean_up_s`, `mean_down_s`, `n_devices`, `correlated`"
    assert "two-state Markov" in drop[3]
    assert loop[0] == CRASHLOOP_FAULT_ID
    assert loop[4] == "`crash_period_s`, `boot_time_s`, `jitter_s`"
    assert loop[3] == "cyclic"
    # The two parameters that spread one instance over a fleet are not built.
    with pytest.raises(ConnectionFaultError, match="not known \\['n_devices'\\]"):
        down_windows(flap(n_devices=3), Streams(), until_s=HOUR)


def test_the_modes_are_in_the_rows_the_mapping_table_gives_them():
    dropped = _row(IOT_DESIGN, "| dropped connections ")
    loops = _row(IOT_DESIGN, "| crash loops ")

    assert f"`{LINK_FLAP_MODE_ID}`" in dropped[1]
    assert DROP_FAULT_ID in dropped[2]
    assert f"`{WATCHDOG_RESET_MODE_ID}`" in loops[1]
    assert loops[2] == CRASHLOOP_FAULT_ID
    assert DownWindow(FLAP, LINK_FLAP_MODE_ID, 0.0, 1.0).fault_id == DROP_FAULT_ID
    assert DownWindow(CRASH, WATCHDOG_RESET_MODE_ID, 0.0, 1.0).fault_id == CRASHLOOP_FAULT_ID


# The windows of a link that flaps.


def test_a_link_that_flaps_is_down_from_its_onset_and_then_up_and_down_in_turn():
    draws = Scripted([100.0, 1_000.0, 50.0, 2_000.0, 25.0, 9_000.0])

    windows = down_windows(flap(500.0), draws, until_s=5_000.0)

    assert spans(windows) == [(500.0, 600.0), (1_600.0, 1_650.0), (3_650.0, 3_675.0)]
    assert {window.instance_id for window in windows} == {FLAP}
    # Two draws a window: the time down by its mean, and then the time up.
    assert draws.taken == [("exponential", 300.0), ("exponential", 3_600.0)] * 3


def test_no_window_starts_at_the_end_of_the_run_or_after_it():
    draws = Scripted([100.0, 400.0, 50.0, 450.0, 25.0, 1.0])

    windows = down_windows(flap(), draws, until_s=1_000.0)

    # The third loss would fall at exactly 1,000 s.
    assert spans(windows) == [(0.0, 100.0), (500.0, 550.0)]
    assert len(draws.taken) == 4


def test_a_window_may_end_after_the_run_does():
    windows = down_windows(flap(), Scripted([5_000.0, 10.0]), until_s=1_000.0)

    assert spans(windows) == [(0.0, 5_000.0)]


def test_a_window_still_open_when_its_instance_clears_ends_at_the_clear():
    draws = Scripted([100.0, 400.0, 900.0, 10.0])

    windows = down_windows(flap(0.0, 800.0), draws, until_s=10_000.0)

    assert spans(windows) == [(0.0, 100.0), (500.0, 800.0)]


def test_no_window_starts_at_the_clear_of_its_instance():
    draws = Scripted([100.0, 700.0, 50.0, 1.0])

    windows = down_windows(flap(0.0, 800.0), draws, until_s=10_000.0)

    assert spans(windows) == [(0.0, 100.0)]
    assert len(draws.taken) == 2


def test_a_time_down_of_zero_is_no_window():
    draws = Scripted([0.0, 100.0, 40.0, 10_000.0])

    windows = down_windows(flap(), draws, until_s=1_000.0)

    assert spans(windows) == [(100.0, 140.0)]


def test_the_draws_of_a_link_come_from_the_stream_of_its_instance():
    streams = Streams()

    first = down_windows(flap(), streams, until_s=24 * HOUR)
    again = down_windows(flap(), Streams(), until_s=24 * HOUR)
    other = down_windows(flap(instance_id="F-DEV-DROP.0002"), Streams(), until_s=24 * HOUR)

    assert streams.asked == ["fault.F-DEV-DROP.0001.progression"]
    assert first == again
    assert spans(first) != spans(other)


def test_the_share_of_a_month_a_link_is_down_follows_its_two_means():
    month = 30 * 24 * HOUR

    windows = down_windows(flap(), Streams(), until_s=month)

    down_s = sum(min(window.up_s, month) - window.down_s for window in windows)
    # 300 s down for each 3,600 s up is 300 / 3,900 of the time, 0.0769.
    assert len(windows) == 691
    assert round(down_s / month, 4) == 0.0779
    assert round(statistics.fmean(w.up_s - w.down_s for w in windows), 1) == 292.2
    assert all(
        later.down_s > earlier.up_s for earlier, later in zip(windows, windows[1:], strict=False)
    )


# The windows of a crash loop.


def test_a_crash_loop_with_no_jitter_crashes_on_the_period_and_takes_no_draw():
    streams = Streams()

    windows = down_windows(crash(100.0, jitter_s=0.0), streams, until_s=2_000.0)

    assert spans(windows) == [
        (100.0, 145.0),
        (700.0, 745.0),
        (1_300.0, 1_345.0),
        (1_900.0, 1_945.0),
    ]
    assert streams.asked == []
    assert {window.mode_id for window in windows} == {WATCHDOG_RESET_MODE_ID}


def test_the_jitter_of_a_crash_is_a_share_of_jitter_s_added_to_its_instant():
    draws = Scripted([0.5, 0.0, 0.9])

    windows = down_windows(crash(), draws, until_s=1_800.0)

    assert spans(windows) == [(15.0, 60.0), (600.0, 645.0), (1_227.0, 1_272.0)]
    assert draws.taken == [("random", None)] * 3


def test_a_crash_jittered_past_the_end_of_the_run_is_no_window():
    draws = Scripted([0.0, 0.9])

    windows = down_windows(crash(), draws, until_s=620.0)

    # The second crash is due at 600 s and its jitter takes it to 627 s.
    assert spans(windows) == [(0.0, 45.0)]


def test_a_boot_still_under_way_when_the_instance_clears_ends_at_the_clear():
    windows = down_windows(crash(0.0, 620.0, jitter_s=0.0), Streams(), until_s=5_000.0)

    assert spans(windows) == [(0.0, 45.0), (600.0, 620.0)]


def test_the_draws_of_a_crash_loop_come_from_the_stream_of_its_instance():
    streams = Streams()

    windows = down_windows(crash(), streams, until_s=300 * 600.0)

    assert streams.asked == ["fault.F-DEV-CRASHLOOP.0001.progression"]
    assert len(windows) == 300
    assert [(round(window.down_s), round(window.up_s)) for window in windows[:3]] == [
        (16, 61),
        (622, 667),
        (1_202, 1_247),
    ]
    late = [window.down_s - index * 600.0 for index, window in enumerate(windows)]
    assert 0.0 <= min(late) < max(late) < 30.0
    assert all(window.up_s - window.down_s == pytest.approx(45.0) for window in windows)


# What is refused.


def test_a_mode_that_is_not_a_connection_fault_is_refused():
    other = FaultInstance(FLAP, "out_of_order_delivery", 0.0, None, ())

    with pytest.raises(
        ConnectionFaultError, match="heap_leak, link_flap, panic_loop, watchdog_reset"
    ):
        down_windows(other, Streams(), until_s=HOUR)
    with pytest.raises(
        ConnectionFaultError, match="heap_leak, link_flap, panic_loop, watchdog_reset"
    ):
        DownWindow(FLAP, "out_of_order_delivery", 0.0, 1.0)


def test_a_missing_parameter_is_refused_by_name():
    bare = FaultInstance(FLAP, LINK_FLAP_MODE_ID, 0.0, None, (("mean_up_s", 60.0),))

    with pytest.raises(ConnectionFaultError, match="missing \\['mean_down_s'\\]"):
        down_windows(bare, Streams(), until_s=HOUR)


@pytest.mark.parametrize("value", [0.0, -5.0, float("inf"), float("nan"), True, "300"])
def test_a_mean_is_a_finite_number_of_seconds_above_zero(value):
    with pytest.raises(ConnectionFaultError, match="mean_down_s"):
        down_windows(flap(mean_down_s=value), Streams(), until_s=HOUR)


@pytest.mark.parametrize("name", ["crash_period_s", "boot_time_s"])
def test_a_period_and_a_boot_time_are_above_zero(name):
    with pytest.raises(ConnectionFaultError, match=f"{name} of 0; it is above 0"):
        down_windows(crash(**cast(Any, {name: 0.0})), Streams(), until_s=HOUR)


def test_a_jitter_below_zero_is_refused():
    with pytest.raises(ConnectionFaultError, match="jitter_s of -1; it is at least 0"):
        down_windows(crash(jitter_s=-1.0), Streams(), until_s=HOUR)


@pytest.mark.parametrize(("boot_time_s", "jitter_s"), [(600.0, 0.0), (590.0, 10.0), (700.0, 0.0)])
def test_a_node_is_back_before_it_next_crashes(boot_time_s, jitter_s):
    with pytest.raises(ConnectionFaultError, match="back before it next crashes"):
        down_windows(crash(boot_time_s=boot_time_s, jitter_s=jitter_s), Streams(), until_s=HOUR)


def test_a_run_ends_at_a_finite_instant():
    with pytest.raises(ConnectionFaultError, match="finite"):
        down_windows(flap(), Streams(), until_s=float("inf"))


@pytest.mark.parametrize(("down_s", "up_s"), [(5.0, 5.0), (5.0, 4.0), (0.0, float("inf"))])
def test_a_window_ends_after_it_starts_at_a_finite_instant(down_s, up_s):
    with pytest.raises(ConnectionFaultError):
        DownWindow(FLAP, LINK_FLAP_MODE_ID, down_s, up_s)


# An edge node driven through the windows.


def bd_seq(message: Message) -> int:
    (value,) = [metric.value for metric in message.payload.metrics if metric.name == BDSEQ_METRIC]
    return cast(int, value)


class Rig:
    """Six vibration sensors below one node, a host application, and one clock."""

    def __init__(self, windows: tuple[DownWindow, ...] = (), **node_kwargs: Any) -> None:
        catalog = load_sensor_catalog(SHIPPED)
        self.clock = SimClock(tick_hz=1_000)
        streams = Streams()
        devices = [
            CatalogDevice(
                catalog.entry("vibration_velocity_iso"),
                SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
                streams,
            )
            for motor in range(1, 7)
        ]
        self.node = CatalogEdgeNode(
            GROUP, NODE, devices, clock=self.clock, epoch_ms=EPOCH_MS, **node_kwargs
        )
        self.host = HostAppSession(host_id="scada-01", clock=self.clock, epoch_ms=EPOCH_MS)
        self.host.connect()
        self.host.subscribe()
        self.host.birth()
        self.driver = DroppingEdgeNode(self.node, windows)
        self.heard: list[tuple[float, Message]] = []
        self.changes: list[ConnectionChange] = []
        #: The instants the node sampled with a connection to send on.
        self.sampled_at: list[float] = []
        #: How many DDATA the node did not send.
        self.unsent = 0

    def hear(self, messages: tuple[Message, ...]) -> None:
        for message in messages:
            assert self.host.receive(message) == ()
            self.heard.append((self.clock.now() / 1_000, message))

    def to(self, at_s: float) -> None:
        """Perform every change up to `at_s`, and leave the clock there."""
        while self.driver.next_change_s is not None and self.driver.next_change_s <= at_s:
            self.clock.advance_to(SimInstant(int(self.driver.next_change_s * 1_000)))
            change = self.driver.change()
            self.changes.append(change)
            self.hear(change.messages)
        self.clock.advance_to(SimInstant(int(at_s * 1_000)))

    def sample(self, at_s: float) -> bool:
        """Sample the node at `at_s`. Whether it had a connection to send on."""
        self.to(at_s)
        up = self.driver.is_up
        taken = self.driver.sample(SampleContext(at_s=at_s, state="running", environment=18.0))
        self.unsent += taken.unsent
        if not up:
            assert taken.messages == ()
            return False
        self.sampled_at.append(at_s)
        self.hear(taken.messages)
        return True

    def run(self, steps: int, step_s: float = QUARTER) -> Rig:
        self.hear(self.driver.start())
        for step in range(1, steps + 1):
            self.sample(step * step_s)
        return self

    def kinds(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for _, message in self.heard:
            counts[str(message.message_type)] = counts.get(str(message.message_type), 0) + 1
        return counts


def one(down_s: float, up_s: float, instance_id: str = FLAP) -> DownWindow:
    return DownWindow(instance_id, LINK_FLAP_MODE_ID, down_s, up_s)


# The session.


def test_a_session_whose_connection_is_lost_closes_and_publishes_nothing():
    rig = Rig()
    session = rig.node.session
    with pytest.raises(RuntimeError, match="has not been opened"):
        session.connection_lost()
    will = session.connect()
    rig.node.births()

    session.connection_lost()

    assert (session.is_connected, session.is_born) == (False, False)
    with pytest.raises(RuntimeError, match="has not been opened"):
        session.connection_lost()
    with pytest.raises(RuntimeError):
        rig.node.sample(SampleContext(at_s=900.0, state="running", environment=18.0))
    assert bd_seq(session.connect().message) == bd_seq(will.message) + 1


def test_a_node_starts_with_its_birth_certificates_and_is_up():
    rig = Rig((one(1_000.0, 2_000.0),))

    births = rig.driver.start()

    assert [message.message_type for message in births] == [MessageType.NBIRTH] + [
        MessageType.DBIRTH
    ] * 6
    assert bd_seq(births[0]) == 0
    assert (rig.driver.is_up, rig.driver.connects, rig.driver.losses) == (True, 1, 0)
    assert rig.driver.next_change_s == 1_000.0
    assert rig.driver.node is rig.node


def test_a_loss_publishes_nothing_from_the_node_and_hands_back_its_will():
    rig = Rig((one(1_000.0, 2_000.0),))
    rig.hear(rig.driver.start())
    rig.clock.advance_to(SimInstant(1_000_000))

    change = rig.driver.change()

    (will,) = change.messages
    assert (change.at_s, change.instance_id, change.up) == (1_000.0, FLAP, False)
    assert will.message_type is MessageType.NDEATH
    assert will.topic == f"spBv1.0/{GROUP}/NDEATH/{NODE}"
    assert bd_seq(will) == 0
    # The will was composed at the CONNECT, so it carries that instant.
    assert will.payload.timestamp == EPOCH_MS
    assert will.payload.seq is None
    assert not rig.node.session.is_connected
    assert (rig.driver.is_up, rig.driver.losses) == (False, 1)
    assert rig.driver.next_change_s == 2_000.0


def test_a_node_that_is_down_takes_its_samples_and_sends_none():
    rig = Rig((one(1_000.0, 2_000.0),))
    rig.hear(rig.driver.start())
    assert rig.sample(900.0)
    rig.to(1_800.0)

    step = rig.driver.sample(SampleContext(at_s=1_800.0, state="running", environment=18.0))

    # Rule R6: the fault gates the publish. Each device takes its sample and
    # its draw, numbers the reading, and the node sends nothing.
    assert (step.messages, step.unsent) == ((), 6)
    assert [(outcome.disposition, outcome.reading) for _, outcome in step.outcomes] == [
        (Disposition.UNSENT, None)
    ] * 6
    assert [outcome.ground_truth["seq"] for _, outcome in step.outcomes] == [1] * 6
    counters = rig.node.counters
    assert (counters.generated, counters.published, counters.dropped) == (12, 6, 6)
    assert counters.balanced
    assert [device.unsent for device in rig.node.devices] == [1] * 6
    assert rig.host.node(GROUP, NODE).online is False


def test_a_node_that_returns_connects_with_the_next_bdseq_and_births_again():
    rig = Rig((one(1_000.0, 2_000.0),))
    rig.hear(rig.driver.start())
    rig.to(1_500.0)

    rig.to(2_000.0)

    change = rig.changes[-1]
    assert (change.at_s, change.instance_id, change.up) == (2_000.0, FLAP, True)
    assert [message.message_type for message in change.messages] == [MessageType.NBIRTH] + [
        MessageType.DBIRTH
    ] * 6
    assert bd_seq(change.messages[0]) == 1
    assert change.messages[0].payload.timestamp == EPOCH_MS + 2_000_000
    assert change.messages[0].payload.seq == 0
    assert (rig.driver.is_up, rig.driver.connects, rig.driver.next_change_s) == (True, 2, None)
    state = rig.host.node(GROUP, NODE)
    assert (state.online, state.bd_seq) == (True, 1)
    assert rig.sample(2_700.0)


def test_a_sample_at_or_after_the_next_change_is_refused():
    rig = Rig((one(1_000.0, 2_000.0),))
    rig.hear(rig.driver.start())
    context = SampleContext(at_s=1_000.0, state="running", environment=18.0)

    with pytest.raises(ConnectionFaultError, match="changes at 1000 s; perform the change"):
        rig.driver.sample(context)
    with pytest.raises(ConnectionFaultError, match="perform the change"):
        rig.driver.sample({"m01-vib": context})

    assert rig.node.counters.generated == 0


def test_a_driver_is_started_once_and_before_anything_else():
    rig = Rig((one(1_000.0, 2_000.0),))
    context = SampleContext(at_s=10.0, state="running", environment=18.0)

    with pytest.raises(ConnectionFaultError, match="has not started"):
        rig.driver.change()
    with pytest.raises(ConnectionFaultError, match="has not started"):
        rig.driver.sample(context)
    assert rig.driver.next_change_s == 1_000.0
    rig.driver.start()
    with pytest.raises(ConnectionFaultError, match="started already"):
        rig.driver.start()


def test_a_change_past_the_last_window_is_refused():
    rig = Rig((one(1_000.0, 2_000.0),))
    rig.hear(rig.driver.start())
    rig.to(3_000.0)

    with pytest.raises(ConnectionFaultError, match="does not change again"):
        rig.driver.change()
    assert Rig().driver.next_change_s is None


def test_the_windows_of_a_node_are_taken_in_time_order_and_may_not_overlap():
    later, earlier = one(5_000.0, 6_000.0, "F-DEV-DROP.0002"), one(1_000.0, 2_000.0)

    assert Rig((later, earlier)).driver.windows == (earlier, later)
    assert Rig((one(2_000.0, 3_000.0, "F-DEV-DROP.0002"), earlier)).driver.windows[0] == earlier
    with pytest.raises(ConnectionFaultError, match="F-DEV-DROP.0002 takes the connection at 1500"):
        Rig((earlier, one(1_500.0, 1_800.0, "F-DEV-DROP.0002")))


def test_a_node_with_a_primary_host_is_refused():
    with pytest.raises(ConnectionFaultError, match="primary host 'scada-01'"):
        Rig((), primary_host_id="scada-01", servers=("broker-a",))


def test_the_answer_key_gives_each_instance_its_windows():
    windows = (
        one(1_000.0, 2_000.0),
        DownWindow(CRASH, WATCHDOG_RESET_MODE_ID, 3_000.0, 3_045.0),
        one(5_000.0, 5_500.0),
    )

    truth = Rig(windows).driver.ground_truth()

    assert truth == (
        {
            "fault_id": "F-DEV-CRASHLOOP",
            "mode_id": "watchdog_reset",
            "instance_id": CRASH,
            "edge_node_id": NODE,
            "windows": ((3_000.0, 3_045.0),),
        },
        {
            "fault_id": "F-DEV-DROP",
            "mode_id": "link_flap",
            "instance_id": FLAP,
            "edge_node_id": NODE,
            "windows": ((1_000.0, 2_000.0), (5_000.0, 5_500.0)),
        },
    )


# A day of a node whose link flaps.


def _flapping_day() -> tuple[Rig, tuple[DownWindow, ...]]:
    fault = flap(6 * HOUR, 18 * HOUR, mean_down_s=1_800.0, mean_up_s=3_600.0)
    windows = down_windows(fault, Streams(), until_s=24 * HOUR)
    return Rig(windows).run(96), windows


def test_a_day_of_a_flapping_link_has_a_gap_for_each_window_and_a_birth_after_it():
    rig, windows = _flapping_day()
    clean = Rig().run(96)

    assert [(round(window.down_s), round(window.up_s)) for window in windows] == [
        (21_600, 24_015),
        (38_179, 41_101),
        (45_158, 45_398),
        (51_612, 53_006),
        (55_565, 57_832),
        (58_077, 60_639),
    ]
    assert all(6 * HOUR <= window.down_s < window.up_s <= 18 * HOUR for window in windows)
    assert clean.kinds() == {"NBIRTH": 1, "DBIRTH": 6, "DDATA": 576}
    assert rig.kinds() == {"NBIRTH": 7, "DBIRTH": 42, "DDATA": 498, "NDEATH": 6}
    assert (rig.driver.connects, rig.driver.losses) == (7, 6)
    # Thirteen of the 96 steps fall inside a window. Each is sampled, and
    # none of its 78 readings is sent.
    assert len(rig.sampled_at) == 83
    assert not any(
        window.down_s <= at_s < window.up_s for at_s in rig.sampled_at for window in windows
    )
    assert rig.unsent == 13 * 6
    faulted, usual = rig.node.counters, clean.node.counters
    assert (faulted.generated, faulted.published, faulted.dropped) == (576, 498, 78)
    assert (usual.generated, usual.published, usual.dropped) == (576, 576, 0)
    assert faulted.balanced


def test_a_host_follows_the_node_offline_and_online_through_the_day():
    rig, windows = _flapping_day()

    assert (rig.host.ignored_deaths, rig.host.rebirth_requests) == (0, 0)
    assert [(change.at_s, change.up) for change in rig.changes] == [
        instant for window in windows for instant in ((window.down_s, False), (window.up_s, True))
    ]
    state = rig.host.node(GROUP, NODE)
    assert (state.online, state.bd_seq) == (True, 6)
    # What a listener hears in a window is the death that opens it. The
    # clock counts milliseconds, so each end of a window is taken to one.
    for window in windows:
        inside = [
            message.message_type
            for at_s, message in rig.heard
            if int(window.down_s * 1_000) / 1_000 <= at_s < int(window.up_s * 1_000) / 1_000
        ]
        assert inside == [MessageType.NDEATH]


def test_a_sample_not_sent_takes_its_draw_so_the_day_after_a_gap_is_the_clean_day():
    rig, windows = _flapping_day()
    clean = Rig().run(96)

    def data(of: Rig) -> dict[tuple[float, str], Message]:
        return {
            (at_s, message.topic): message
            for at_s, message in of.heard
            if message.message_type is MessageType.DDATA
        }

    faulted, usual = data(rig), data(clean)
    before = [key for key in faulted if key[0] < windows[0].down_s]
    after = [key for key in faulted if key[0] > windows[0].up_s]
    assert len(before) == 23 * 6
    assert all(faulted[key].payload.metrics == usual[key].payload.metrics for key in before)
    # Each sample takes the next draw of its stream, and the samples of a
    # window took theirs, so a sample after it reads what the clean day
    # reads at the same instant. The 78 the node did not send are the
    # readings the clean day has and this one does not.
    assert len(after) == 498 - 23 * 6
    assert all(faulted[key].payload.metrics == usual[key].payload.metrics for key in after)
    assert len(usual) - len(faulted) == 78


def test_no_message_of_the_day_carries_the_answer_key():
    rig, _ = _flapping_day()

    (record,) = rig.driver.ground_truth()
    assert record["instance_id"] == FLAP
    assert all(label_leaks(message) == () for _, message in rig.heard)


def test_the_same_seed_gives_the_same_day():
    first, _ = _flapping_day()
    again, _ = _flapping_day()

    assert first.heard == again.heard
    assert first.driver.ground_truth() == again.driver.ground_truth()


# The behavior VG-VAR-10 names: NDEATH and bdSeq under a crash loop.


def test_the_will_and_the_birth_of_each_session_carry_one_bdseq_through_its_wrap():
    row = _row(FAULT_DESIGN, "| VG-VAR-10 ")
    assert "wrapping to 0 after 255" in row[3]
    assert "NBIRTH carrying the matching bdSeq" in row[3]
    windows = down_windows(crash(), Streams(), until_s=300 * 600.0)
    rig = Rig(windows).run(600, step_s=300.0)

    births = [message for _, message in rig.heard if message.message_type is MessageType.NBIRTH]
    deaths = [message for _, message in rig.heard if message.message_type is MessageType.NDEATH]

    # A bdSeq for each CONNECT, counting from 0 and starting again after 255.
    assert (rig.driver.connects, rig.driver.losses) == (301, 300)
    assert [bd_seq(birth) for birth in births] == [index % 256 for index in range(301)]
    assert [bd_seq(birth) for birth in births[254:258]] == [254, 255, 0, 1]
    # The NDEATH of a session is on the NDEATH topic of the node, and is the
    # will registered at the CONNECT its NBIRTH followed: one bdSeq for both.
    assert {death.topic for death in deaths} == {f"spBv1.0/{GROUP}/NDEATH/{NODE}"}
    assert [bd_seq(death) for death in deaths] == [bd_seq(birth) for birth in births[:300]]
    assert all(
        death.payload.timestamp == birth.payload.timestamp
        for death, birth in zip(deaths, births, strict=False)
    )
    # A host that matches a death to a birth by that number ignores none.
    assert rig.host.ignored_deaths == 0
    state = rig.host.node(GROUP, NODE)
    assert (state.online, state.bd_seq) == (True, 300 % 256)
    assert len(rig.sampled_at) == 600


# The boot record of a node.


def _booted(windows: tuple[DownWindow, ...], until_s: float) -> Rig:
    rig = Rig(windows)
    rig.hear(rig.driver.start())
    rig.to(until_s)
    return rig


def _entered(boots: tuple[BootRecord, ...]) -> list[tuple[int, float]]:
    """The boot count and the instant of each boot that entered a crash loop."""
    return [
        (boot.boot_count, round(boot.at_s, 3))
        for before, boot in zip(boots, boots[1:], strict=False)
        if boot.crash_loop_count > before.crash_loop_count
    ]


def test_a_node_that_starts_reports_a_power_on_boot():
    rig = Rig()

    rig.hear(rig.driver.start(120.0))

    assert rig.driver.boots == (BootRecord(NODE, 120.0, ResetReason.POWERON, None, 1, 0, 0),)


def test_each_return_from_a_crash_is_a_boot_that_reports_the_uptime_before_it():
    windows = (
        DownWindow(CRASH, WATCHDOG_RESET_MODE_ID, 1_000.0, 1_045.0),
        DownWindow(CRASH, WATCHDOG_RESET_MODE_ID, 1_600.0, 1_645.0),
    )

    rig = _booted(windows, 2_000.0)

    # The node is up from its boot to its next crash: 1,000 s, and then
    # 555 s. The task watchdog is the reason of each reset.
    second = BootRecord(NODE, 1_045.0, ResetReason.TASK_WDT, 1_000.0, 2, 0, 0)
    third = BootRecord(NODE, 1_645.0, ResetReason.TASK_WDT, 555.0, 3, 0, 0)
    assert [change.boot for change in rig.changes] == [None, second, None, third]
    assert rig.driver.boots[1:] == (second, third)
    assert rig.driver.boots[0].reset_reason is ResetReason.POWERON


def test_a_node_whose_link_flaps_keeps_running_and_does_not_boot():
    rig = _booted((one(1_000.0, 2_000.0), one(3_000.0, 3_500.0)), 4_000.0)

    assert [change.up for change in rig.changes] == [False, True, False, True]
    assert [change.boot for change in rig.changes] == [None, None, None, None]
    assert len(rig.driver.boots) == 1
    assert rig.driver.connects == 3


def test_a_driver_counts_its_boots_in_the_log_it_is_given():
    log = BootLog(NODE, crash_loop_threshold=1, firmware_version="1.4.0")
    driver = DroppingEdgeNode(
        Rig().node, (DownWindow(CRASH, WATCHDOG_RESET_MODE_ID, 10.0, 20.0),), boot_log=log
    )
    driver.start()

    lost = driver.change()
    change = driver.change()

    assert (lost.up, lost.boot) == (False, None)
    assert change.boot is not None
    assert (change.boot.crash_loop_count, change.boot.firmware_version) == (1, "1.4.0")
    assert driver.boots == log.records


def test_a_crash_loop_with_a_period_of_ten_minutes_is_no_crash_loop_by_the_boot_rule():
    windows = down_windows(crash(), Streams(), until_s=300 * 600.0)

    boots = _booted(windows, 300 * 600.0).driver.boots

    # 300 crashes a period of 600 s apart. The rule of 5.9 asks for five
    # fault boots inside 600 s, and the window never holds more than two.
    assert len(boots) == 301
    assert {boot.reset_reason for boot in boots[1:]} == {ResetReason.TASK_WDT}
    assert boots[-1].crash_loop_count == 0
    uptimes = [cast(float, boot.uptime_before_reset_s) for boot in boots[1:]]
    assert (round(min(uptimes), 3), round(max(uptimes), 3)) == (15.963, 580.853)


def test_a_crash_loop_of_a_short_period_is_entered_at_its_fifth_crash():
    fault = crash(6 * HOUR, 7 * HOUR, crash_period_s=100.0, boot_time_s=20.0, jitter_s=10.0)
    windows = down_windows(fault, Streams(), until_s=24 * HOUR)

    boots = _booted(windows, 8 * HOUR).driver.boots

    assert (len(windows), len(boots)) == (36, 37)
    # The sixth boot of the node is its fifth after a crash, 423.947 s
    # after the onset of the fault.
    assert _entered(boots) == [(6, 22023.947)]
    assert boots[-1].crash_loop_count == 1
    assert round(cast(float, boots[1].uptime_before_reset_s), 3) == 21605.321


def test_a_period_at_the_edge_of_the_rule_enters_the_loop_four_times_in_one_fault():
    fault = crash(6 * HOUR, 7 * HOUR, crash_period_s=150.0)
    windows = down_windows(fault, Streams(), until_s=24 * HOUR)

    boots = _booted(windows, 8 * HOUR).driver.boots

    # Four periods of 150 s are the 600 s of the window, so the jitter of
    # each crash decides whether the window holds four fault boots or five.
    assert len(boots) == 25
    assert _entered(boots) == [(6, 22256.841), (9, 22707.814), (16, 23747.526), (18, 24052.92)]
    assert boots[-1].crash_loop_count == 4


# A panic loop and a heap leak.


def panic(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = CRASH,
    mode_id: str = PANIC_LOOP_MODE_ID,
    **params: Any,
) -> FaultInstance:
    given = {
        "boot_time_s": 45.0,
        "crash_period_s": 600.0,
        "free_heap_min_bytes": 40_000,
        "heap_jitter_bytes": 0,
        "jitter_s": 0.0,
        **params,
    }
    return FaultInstance(instance_id, mode_id, onset_s, clear_s, tuple(sorted(given.items())))


def leak(onset_s: float = 0.0, clear_s: float | None = None, **params: Any) -> FaultInstance:
    given = cast(Any, {"heap_drop_bytes": 2_000, **params})
    return panic(onset_s, clear_s, mode_id=HEAP_LEAK_MODE_ID, **given)


def heaps(windows: tuple[DownWindow, ...]) -> list[int | None]:
    return [window.free_heap_min_bytes for window in windows]


def test_the_design_names_the_two_modes_and_tells_them_apart_by_the_heap_figure():
    crash_loops = _row(IOT_DESIGN, "| crash loops ")
    rule = _row(IOT_DESIGN, "| Heap exhaustion ")

    assert f"`{PANIC_LOOP_MODE_ID}`" in crash_loops[1]
    assert f"`{HEAP_LEAK_MODE_ID}`" in crash_loops[1]
    assert crash_loops[2] == CRASHLOOP_FAULT_ID
    assert "`free_heap_min_bytes` trends down across boots" in rule[1]
    assert "`reset_reason = panic`" in rule[1]
    assert rule[2] == f"`{HEAP_LEAK_MODE_ID}`"


def test_a_panic_loop_crashes_on_the_period_and_reports_one_heap_figure():
    streams = Streams()

    windows = down_windows(panic(100.0), streams, until_s=2_000.0)

    assert spans(windows) == [
        (100.0, 145.0),
        (700.0, 745.0),
        (1_300.0, 1_345.0),
        (1_900.0, 1_945.0),
    ]
    assert heaps(windows) == [40_000] * 4
    assert streams.asked == []
    assert {window.mode_id for window in windows} == {PANIC_LOOP_MODE_ID}


def test_a_heap_leak_reports_a_figure_that_falls_by_heap_drop_bytes_a_crash():
    streams = Streams()

    windows = down_windows(leak(100.0), streams, until_s=2_000.0)

    assert heaps(windows) == [40_000, 38_000, 36_000, 34_000]
    assert streams.asked == []
    assert {window.mode_id for window in windows} == {HEAP_LEAK_MODE_ID}


def test_the_heap_figure_of_a_leak_does_not_fall_under_zero():
    windows = down_windows(leak(free_heap_min_bytes=3_000), Streams(), until_s=2_400.0)

    assert heaps(windows) == [3_000, 1_000, 0, 0]


def test_the_heap_jitter_is_a_draw_either_side_of_the_level_of_the_crash():
    draws = Scripted([0.5, 0.0, 0.75])

    windows = down_windows(leak(heap_jitter_bytes=1_000), draws, until_s=1_800.0)

    # A draw of 0.5 leaves the level, 0 takes the whole jitter off it, and
    # 0.75 adds half of it.
    assert heaps(windows) == [40_000, 37_000, 36_500]
    assert draws.taken == [("random", None)] * 3


def test_the_heap_draws_come_from_the_heap_stream_and_leave_the_crashes_where_they_were():
    streams = Streams()
    fault = panic(jitter_s=30.0, heap_jitter_bytes=500)

    windows = down_windows(fault, streams, until_s=10 * 600.0)

    assert streams.asked == [
        "fault.F-DEV-CRASHLOOP.0001.progression",
        "fault.F-DEV-CRASHLOOP.0001.heap",
    ]
    assert heaps(windows) == [
        39_946,
        40_221,
        39_568,
        40_187,
        40_408,
        39_768,
        39_739,
        40_384,
        40_066,
        40_420,
    ]
    # The crashes of a watchdog loop of the same instance fall at the same
    # instants: the heap draws are of a stream of their own.
    assert spans(windows) == spans(down_windows(crash(), Streams(), until_s=10 * 600.0))


def test_a_leak_and_a_panic_loop_of_one_instance_take_the_same_heap_draws():
    flat = down_windows(panic(heap_jitter_bytes=500), Streams(), until_s=10 * 600.0)
    falling = down_windows(leak(heap_jitter_bytes=500), Streams(), until_s=10 * 600.0)

    assert [
        cast(int, before) - cast(int, after)
        for before, after in zip(heaps(flat), heaps(falling), strict=True)
    ] == [2_000 * index for index in range(10)]


def test_a_window_of_a_watchdog_loop_or_a_flapping_link_carries_no_heap_figure():
    crashes = down_windows(crash(), Streams(), until_s=1_800.0)
    flaps = down_windows(flap(), Streams(), until_s=24 * HOUR)

    assert heaps(crashes) == [None] * 3
    assert flaps
    assert set(heaps(flaps)) == {None}


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (panic(heap_drop_bytes=2_000), r"not known \['heap_drop_bytes'\]"),
        (
            panic(mode_id=HEAP_LEAK_MODE_ID),
            r"missing \['heap_drop_bytes'\]",
        ),
        (leak(heap_drop_bytes=0), "heap_drop_bytes of 0; it is above 0 bytes"),
        (panic(free_heap_min_bytes=-1), "free_heap_min_bytes of -1; it is at least 0 bytes"),
        (panic(heap_jitter_bytes=-5), "heap_jitter_bytes of -5; it is at least 0 bytes"),
        (leak(heap_jitter_bytes="wide"), "heap_jitter_bytes of 'wide'; it is a finite number"),
        (leak(free_heap_min_bytes=True), "free_heap_min_bytes of True; it is a finite number"),
        (panic(boot_time_s=600.0), "the node is back before it next crashes"),
        (leak(jitter_s=-1.0), "jitter_s of -1; it is at least 0 seconds"),
    ],
)
def test_the_parameters_of_a_panic_loop_and_a_heap_leak_are_checked(fault, message):
    with pytest.raises(ConnectionFaultError, match=message):
        down_windows(fault, Streams(), until_s=HOUR)


def test_a_first_figure_of_zero_and_no_heap_jitter_are_taken():
    windows = down_windows(panic(free_heap_min_bytes=0), Streams(), until_s=1_200.0)

    assert heaps(windows) == [0, 0]


def test_each_return_from_a_panic_is_a_boot_that_reports_panic_and_the_heap_figure():
    windows = (
        DownWindow(CRASH, HEAP_LEAK_MODE_ID, 1_000.0, 1_045.0, 38_000),
        DownWindow(CRASH, PANIC_LOOP_MODE_ID, 1_600.0, 1_645.0, 36_000),
    )

    rig = _booted(windows, 2_000.0)

    second = BootRecord(
        NODE, 1_045.0, ResetReason.PANIC, 1_000.0, 2, 0, 0, free_heap_min_bytes=38_000
    )
    third = BootRecord(NODE, 1_645.0, ResetReason.PANIC, 555.0, 3, 0, 0, free_heap_min_bytes=36_000)
    assert [change.boot for change in rig.changes] == [None, second, None, third]
    assert rig.driver.boots[0].free_heap_min_bytes is None
    assert [boot.record()["free_heap_min_bytes"] for boot in rig.driver.boots] == [
        None,
        38_000,
        36_000,
    ]


def test_a_panic_counts_toward_a_crash_loop_as_a_watchdog_reset_does():
    fault = leak(
        6 * HOUR,
        7 * HOUR,
        crash_period_s=100.0,
        boot_time_s=20.0,
        jitter_s=10.0,
        heap_jitter_bytes=500,
    )
    windows = down_windows(fault, Streams(), until_s=24 * HOUR)

    boots = _booted(windows, 8 * HOUR).driver.boots

    # The crashes are those of the watchdog loop of the same instance, so
    # the loop is entered at the same boot and the same instant.
    assert (len(windows), len(boots)) == (36, 37)
    assert {boot.reset_reason for boot in boots[1:]} == {ResetReason.PANIC}
    assert _entered(boots) == [(6, 22023.947)]
    assert [boot.free_heap_min_bytes for boot in boots[1:]] == heaps(windows)
