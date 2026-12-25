"""No fault changes the draws a stream takes, unless the stream is the fault's own.

docs/design/variability-and-faults.md C.1 states rule R6: a fault transforms
a sample, replaces a value, or gates a publish, and never consumes the draws
of a subsystem. Any randomness a fault needs comes from a stream named
`fault.<fault_id>.<instance_id>.<quantity>`. The design names the check
`draw_counts_invariant_under_faults`: the draw count of every stream is the
same with and without every fault, one at a time and together.

This file counts the draws of a day of a fleet built by `scheduled_fleet`,
with each fault of a schedule alone and with all of them, and holds the
count of every stream that is not a fault's own to the count of a clean day.
Two things follow from the counts and are held too: a sensor reads on a
faulted day what it reads on the clean day, and a message no fault acted on
arrives when it does there.

The check can fail. One test carries a will on the stream of the path, as a
path with no rule would, and the count of that stream moves.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CarriedMessage,
    DevicePlacement,
    Disposition,
    LatencyPath,
    SampleContext,
    ScheduledFault,
    ScheduledNodeFault,
    SensorCatalog,
    SensorFaultSchedule,
    load_fault_schedule,
    load_sensor_catalog,
    scheduled_fleet,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02")
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Three vibration sensors and one temperature probe below each node.
PLACEMENTS = (
    *(
        DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 3])
        for motor in range(1, 7)
    ),
    DevicePlacement("m01-temp", "rtd_pt100", "line-01"),
    DevicePlacement("m04-temp", "rtd_pt100", "line-02"),
)

SCHEDULE = """\
format: 1
faults:
  - instance_id: F-DEV-DRIFT.0001
    device_id: m01-temp
    type_id: rtd_pt100
    mode_id: excess_drift
    onset_s: 7200
    params: { drift_rate_per_day: 0.5 }
  - instance_id: F-DEV-CALIB.0001
    device_id: m01-temp
    type_id: rtd_pt100
    mode_id: calibration_loss
    onset_s: 14400
    clear_s: 28800
    params: { gain_error: 0.02 }
  - instance_id: F-DEV-STUCK.0001
    device_id: m04-temp
    type_id: rtd_pt100
    mode_id: held_at_rail
    onset_s: 21600
    clear_s: 32400
    params: { stuck_value: 850.0 }
node_faults:
  - instance_id: F-NET-REORDER.0001
    edge_node_id: line-01
    mode_id: out_of_order_delivery
    onset_s: 7200
    clear_s: 14400
    params: { reorder_p: 0.4, max_displacement: 2 }
  - instance_id: F-NET-LATENCY.0001
    edge_node_id: line-01
    mode_id: uplink_latency_inflation
    onset_s: 21600
    clear_s: 28800
    params: { median_multiplier: 4.0, sigma_log_delta: 0.3, duty_cycle: 0.5 }
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-01
    mode_id: watchdog_reset
    onset_s: 36000
    clear_s: 43200
    params: { crash_period_s: 1200, boot_time_s: 45, jitter_s: 10 }
  - instance_id: F-DEV-CLOCKDRIFT.0001
    edge_node_id: line-01
    mode_id: clock_drift_ppm
    onset_s: 50400
    clear_s: 57600
    params: { skew_ppm: 400 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 36000
    clear_s: 43200
    params: { mean_up_s: 1800, mean_down_s: 600 }
"""


class _Counting:
    """A generator that counts each draw taken through it."""

    def __init__(self, generator: Any, counts: dict[str, int], stream: str) -> None:
        self._generator = generator
        self._counts = counts
        self._stream = stream

    def __getattr__(self, name: str) -> Any:
        member = getattr(self._generator, name)
        if not callable(member):
            return member

        def draw(*args: Any, **kwargs: Any) -> Any:
            self._counts[self._stream] = self._counts.get(self._stream, 0) + 1
            return member(*args, **kwargs)

        return draw


@dataclass(frozen=True)
class Day:
    """What a day of the fleet drew, what its sensors read, and what a listener has."""

    #: The draws of each stream that took one, by stream name.
    draws: dict[str, int]
    #: `(clean value, reported value)` of every sample, by device and instant.
    readings: dict[tuple[str, float], tuple[float, float | None]]
    #: The disposition of every sample, by device and instant.
    dispositions: dict[tuple[str, float], Disposition]
    heard: tuple[CarriedMessage, ...]

    def own(self) -> dict[str, int]:
        """The draws of the streams that belong to a fault."""
        return {
            stream: count for stream, count in self.draws.items() if stream.startswith("fault.")
        }

    def others(self) -> dict[str, int]:
        """The draws of every stream that is not a fault's own, in order of name."""
        return dict(
            sorted(
                (stream, count)
                for stream, count in self.draws.items()
                if not stream.startswith("fault.")
            )
        )


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "every_fault.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, edge_nodes=NODES)


def _day(catalog: SensorCatalog, schedule: SensorFaultSchedule, *, ruled: bool = True) -> Day:
    """A day of the fleet, a sample each quarter hour, with every draw counted.

    `ruled` false carries the messages of each node on its latency path by
    hand, with no rule: a will and a rebirth draw from the stream of the
    path, and a message the node did not send takes no draw.
    """
    draws: dict[str, int] = {}

    def streams(stream: str) -> Any:
        return _Counting(generator_for(stream, base_seed=SEED), draws, stream)

    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        streams,
        clock=run,
        schedule=schedule,
        until_s=DAY,
        resync_interval_s=HOUR,
        epoch_ms=EPOCH_MS,
    )
    heard = list(fleet.start())
    readings: dict[tuple[str, float], tuple[float, float | None]] = {}
    dispositions: dict[tuple[str, float], Disposition] = {}
    for step in range(1, 97):
        at_s = step * QUARTER
        ctx = SampleContext(at_s=at_s, state="running", environment=18.0)
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            run.advance_to(SimInstant(int(change_s * 1_000)))
            if ruled:
                heard.extend(fleet.change())
                continue
            node = min(
                (node for node in fleet.nodes if node.next_change_s == change_s),
                key=lambda node: node.edge_node_id,
            )
            for message in node.driver.change().messages:
                node.latency.send(change_s, message)
        run.advance_to(SimInstant(int(at_s * 1_000)))
        if not ruled:
            for node in fleet.nodes:
                for message in node.driver.sample(ctx).messages:
                    node.latency.send(at_s, message)
            continue
        for taken in fleet.sample(ctx):
            heard.extend(taken.carried)
            for device_id, outcome in taken.outcomes:
                sample = outcome.observed
                readings[(device_id, at_s)] = (sample.clean_value, sample.observed_value)
                dispositions[(device_id, at_s)] = outcome.disposition
        heard.extend(fleet.flush())
    return Day(draws, readings, dispositions, tuple(heard))


@pytest.fixture(scope="module")
def clean(catalog) -> Day:
    return _day(catalog, SensorFaultSchedule())


@pytest.fixture(scope="module")
def together(catalog, schedule) -> Day:
    return _day(catalog, schedule)


def _alone(schedule: SensorFaultSchedule, instance_id: str) -> SensorFaultSchedule:
    """The schedule with one of its faults and no other."""
    return SensorFaultSchedule(
        faults=tuple(fault for fault in schedule.faults if fault.instance_id == instance_id),
        node_faults=tuple(
            fault for fault in schedule.node_faults if fault.instance_id == instance_id
        ),
    )


def _named(schedule: SensorFaultSchedule) -> list[ScheduledFault | ScheduledNodeFault]:
    return [*schedule.faults, *schedule.node_faults]


INSTANCES = (
    "F-DEV-DRIFT.0001",
    "F-DEV-CALIB.0001",
    "F-DEV-STUCK.0001",
    "F-NET-REORDER.0001",
    "F-NET-LATENCY.0001",
    "F-DEV-CRASHLOOP.0001",
    "F-DEV-CLOCKDRIFT.0001",
    "F-DEV-DROP.0001",
)


def test_the_schedule_lists_the_eight_faults_the_check_runs(schedule):
    assert sorted(fault.instance_id for fault in _named(schedule)) == sorted(INSTANCES)


def test_a_clean_day_draws_from_twenty_two_streams(clean):
    assert clean.own() == {}
    assert clean.others() == {
        # One draw at provisioning for the skew of each clock and the offset
        # of each unit.
        "provision.device.line-01.clock_skew_ppm": 1,
        "provision.device.line-02.clock_skew_ppm": 1,
        "provision.device.m01-temp.unit_offset": 1,
        "provision.device.m01-vib.unit_offset": 1,
        "provision.device.m02-vib.unit_offset": 1,
        "provision.device.m03-vib.unit_offset": 1,
        "provision.device.m04-temp.unit_offset": 1,
        "provision.device.m04-vib.unit_offset": 1,
        "provision.device.m05-vib.unit_offset": 1,
        "provision.device.m06-vib.unit_offset": 1,
        # A probe samples each hour and a vibration sensor each quarter hour.
        "sensor.temperature.m01-temp.drift": 24,
        "sensor.temperature.m01-temp.noise": 24,
        "sensor.temperature.m04-temp.drift": 24,
        "sensor.temperature.m04-temp.noise": 24,
        "sensor.vibration.m01-vib.noise": 96,
        "sensor.vibration.m02-vib.noise": 96,
        "sensor.vibration.m03-vib.noise": 96,
        "sensor.vibration.m04-vib.noise": 96,
        "sensor.vibration.m05-vib.noise": 96,
        "sensor.vibration.m06-vib.noise": 96,
        # One draw for each message of a node: five births and 312 DDATA.
        "telemetry.ingest.line-01.latency": 317,
        "telemetry.ingest.line-02.latency": 317,
    }
    assert len(clean.heard) == 2 * 317


@pytest.mark.parametrize(
    ("instance_id", "own"),
    [
        # A sensor fault of the shipped catalog takes no draw.
        ("F-DEV-DRIFT.0001", {}),
        ("F-DEV-CALIB.0001", {}),
        ("F-DEV-STUCK.0001", {}),
        ("F-NET-REORDER.0001", {"fault.F-NET-REORDER.0001.progression": 33}),
        ("F-NET-LATENCY.0001", {"fault.F-NET-LATENCY.0001.progression": 26}),
        # Six crashes: a jitter for each, and the latency of a will and
        # five births for each.
        (
            "F-DEV-CRASHLOOP.0001",
            {
                "fault.F-DEV-CRASHLOOP.0001.latency": 36,
                "fault.F-DEV-CRASHLOOP.0001.progression": 6,
            },
        ),
        ("F-DEV-CLOCKDRIFT.0001", {}),
        # One window: the time down and the time up, and the latency of a
        # will and five births.
        (
            "F-DEV-DROP.0001",
            {"fault.F-DEV-DROP.0001.latency": 6, "fault.F-DEV-DROP.0001.progression": 2},
        ),
    ],
)
def test_one_fault_changes_the_draws_of_no_stream_but_its_own(
    catalog, schedule, clean, instance_id, own
):
    day = _day(catalog, _alone(schedule, instance_id))

    assert day.others() == clean.others()
    assert day.own() == own
    class_id, serial = instance_id.split(".")
    assert all(stream.startswith(f"fault.{class_id}.{serial}.") for stream in day.own())


def test_the_faults_together_change_the_draws_of_no_stream_but_their_own(clean, together):
    assert together.others() == clean.others()
    assert together.own() == {
        "fault.F-DEV-CRASHLOOP.0001.latency": 36,
        "fault.F-DEV-CRASHLOOP.0001.progression": 6,
        "fault.F-DEV-DROP.0001.latency": 6,
        "fault.F-DEV-DROP.0001.progression": 2,
        "fault.F-NET-LATENCY.0001.progression": 26,
        "fault.F-NET-REORDER.0001.progression": 33,
    }


def test_a_sensor_reads_on_the_faulted_day_what_it_reads_on_the_clean_day(clean, together):
    assert list(together.readings) == list(clean.readings)
    assert len(clean.readings) == 6 * 96 + 2 * 24
    # What each sensor measured is the measurement of the clean day, on
    # every sample and under every fault.
    assert all(together.readings[key][0] == clean.readings[key][0] for key in clean.readings)
    # What it reported differs on the two probes a sensor fault acts on, in
    # the window of the fault, and nowhere else.
    moved = [key for key in clean.readings if together.readings[key][1] != clean.readings[key][1]]
    assert sorted({device_id for device_id, _ in moved}) == ["m01-temp", "m04-temp"]
    assert [at_s for device_id, at_s in moved if device_id == "m04-temp"] == [
        22500.0,
        26100.0,
        29700.0,
    ]
    assert min(at_s for device_id, at_s in moved if device_id == "m01-temp") == 8100.0


def test_a_reading_a_node_did_not_send_is_taken_and_numbered(clean, together):
    unsent = [key for key, kind in together.dispositions.items() if kind is Disposition.UNSENT]

    # The link of the second node is down over one step, and its three
    # vibration sensors sample in it.
    assert unsent == [("m04-vib", 36000.0), ("m05-vib", 36000.0), ("m06-vib", 36000.0)]
    assert all(together.readings[key] == clean.readings[key] for key in unsent)
    assert set(clean.dispositions.values()) == {Disposition.PUBLISHED}
    data = [
        carried
        for carried in together.heard
        if carried.message.topic.endswith("/DDATA/line-02/m04-vib")
    ]
    assert len(data) == 95


def test_a_message_no_fault_acted_on_arrives_when_it_does_on_the_clean_day(
    catalog, schedule, clean
):
    lost = SensorFaultSchedule(
        node_faults=tuple(
            fault
            for fault in schedule.node_faults
            if fault.instance_id in ("F-DEV-CRASHLOOP.0001", "F-DEV-DROP.0001")
        )
    )
    day = _day(catalog, lost)

    def data(heard: tuple[CarriedMessage, ...]) -> dict[tuple[float, str], float]:
        return {
            (carried.sent_s, carried.message.topic): carried.arrived_s
            for carried in heard
            if carried.message.message_type.name == "DDATA"
        }

    faulted, usual = data(day.heard), data(clean.heard)
    # Six crashes and one lost link put 42 messages on the two paths that
    # the clean day does not have. Every reading both days sent arrives at
    # the same instant on both.
    assert len(day.heard) - len(clean.heard) == 36 + 6 - 3
    assert len(usual) - len(faulted) == 3
    assert all(usual[key] == arrived_s for key, arrived_s in faulted.items())


def test_the_check_fails_for_a_path_that_carries_a_will_on_its_own_stream(catalog, schedule, clean):
    lost = SensorFaultSchedule(
        node_faults=tuple(
            fault
            for fault in schedule.node_faults
            if fault.instance_id in ("F-DEV-CRASHLOOP.0001", "F-DEV-DROP.0001")
        )
    )

    day = _day(catalog, lost, ruled=False)

    # With no rule the 36 messages of the six crashes draw from the stream
    # of the first path, and on the second path six messages of the lost
    # link draw and three readings that were not sent do not.
    assert day.others() != clean.others()
    assert {
        stream: (clean.others()[stream], count)
        for stream, count in day.others().items()
        if clean.others()[stream] != count
    } == {
        "telemetry.ingest.line-01.latency": (317, 353),
        "telemetry.ingest.line-02.latency": (317, 320),
    }


def test_a_path_takes_the_draw_of_a_message_that_was_not_sent(catalog, clean):
    def streams(stream: str) -> Any:
        return generator_for(stream, base_seed=SEED)

    births = [carried.message for carried in clean.heard[:3]]
    all_sent = LatencyPath("line-01", streams)
    one_skipped = LatencyPath("line-01", streams)
    one_caused = LatencyPath("line-01", streams)

    # The messages are sent 100 s apart, so none waits behind another and
    # each arrival is the instant sent plus the latency of its own draw.
    usual = [
        all_sent.send(100.0 * index, message).arrived_s - 100.0 * index
        for index, message in enumerate(births)
    ]
    first = one_skipped.send(0.0, births[0]).arrived_s
    one_skipped.skip()
    third = one_skipped.send(200.0, births[2]).arrived_s - 200.0
    before = one_caused.send(0.0, births[0]).arrived_s
    caused = (
        one_caused.send(100.0, births[1], stream="fault.F-DEV-DROP.0001.latency").arrived_s - 100.0
    )
    after = one_caused.send(200.0, births[1]).arrived_s - 200.0

    assert len(set(usual)) == 3
    # The third message has the latency it has when the second is sent.
    assert (first, third) == (usual[0], pytest.approx(usual[2], abs=1e-9))
    assert (one_skipped.sent, one_skipped.skipped) == (2, 1)
    # A message on the stream of a fault leaves the stream of the path where
    # it was: the next message on the path has the latency the second had.
    assert before == usual[0]
    assert caused != pytest.approx(usual[1], abs=1e-9)
    assert after == pytest.approx(usual[1], abs=1e-9)
    assert one_caused.sent == 3
    for count in (-1, 1.5, True):
        with pytest.raises(ValueError, match="skips a whole number of messages of 0 or more"):
            one_skipped.skip(cast(Any, count))
    one_skipped.skip(0)
    assert one_skipped.skipped == 1
