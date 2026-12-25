"""An edge node of catalog devices, and a fleet of fifty devices built from the shipped catalog.

docs/design/iot-fleet.md 3.3 and 4.1. The first tests hold one node against
the rules of its session: what it is built from, the order of its births,
and what a step samples and publishes. The fleet tests place fifty devices
of two of the shipped types below five edge nodes, give two of them a fault
from a schedule, run a day, and deliver every message to a host application
session. The last test is `test_catalog_entry_needs_no_code` of 3.2: a type
written into a catalog at run time publishes on the UNS topic its entry
names, and no module is imported to make it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CatalogDevice,
    CatalogDeviceError,
    CatalogEdgeNode,
    DeadbandKind,
    DeadbandPolicy,
    DevicePlacement,
    Disposition,
    EdgeNodeSession,
    HostAppSession,
    Message,
    MessageType,
    NodeStep,
    SampleContext,
    SensorCatalog,
    SensorFaultSchedule,
    SparkplugIds,
    catalog_fleet,
    label_leaks,
    load_fault_schedule,
    load_sensor_catalog,
    schedule_labels,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0
SEED = 11

GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
RTD = "rtd_pt100"
VIBRATION = "vibration_velocity_iso"

SCHEDULE = """\
format: 1
faults:
  - instance_id: F-DEV-DRIFT.0001
    device_id: line-02-m03-temp
    type_id: rtd_pt100
    mode_id: excess_drift
    onset_s: 21600
    params: { drift_rate_per_day: 24.0 }
  - instance_id: F-DEV-STUCK.0001
    device_id: line-04-m01-temp
    type_id: rtd_pt100
    mode_id: held_at_rail
    onset_s: 43200
    clear_s: 64800
    params: { stuck_value: 850.0 }
"""

NEW_TYPE = """\
- type_id: flow_meter
  display_name: A type written at run time
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.pump"
  edge_tier_default: 0
  capability_unlocks:
    - anything
  channels:
    - channel_id: flow
      measurand: flow
      unit: "L/min"
      datatype: Double
      uns_parameter: flow_l_min
      publish_policy: { kind: periodic, interval_s: 60 }
      signal_model:
        kind: steady_state
        baseline: { kind: constant, value: 120.0 }
        noise: { kind: gaussian, sigma: 2.0 }
      drift: { kind: none, why: "the test declares none" }
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
    - mode_id: a_drift
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: flow
      params: { drift_rate_per_day: 0.5 }
      detection_signature: "the test declares none"
"""

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.CatalogDevice"
"""


class Streams:
    """The generator of a named stream of one seed."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed

    def __call__(self, stream: str) -> Any:
        return generator_for(stream, base_seed=self._seed)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(SHIPPED)


def ctx(at_s: float) -> SampleContext:
    """A running motor in still air at 18 C, which is all either shipped type reads."""
    return SampleContext(at_s=at_s, state="running", environment=18.0)


def absolute(value: float, heartbeat: float | None = None) -> DeadbandPolicy:
    return DeadbandPolicy(DeadbandKind.ABSOLUTE, value, heartbeat)


def _device(catalog: SensorCatalog, device_id: str, type_id: str = RTD, node: str = NODE):
    ids = SparkplugIds(group_id=GROUP, edge_node_id=node, device_id=device_id)
    return CatalogDevice(catalog.entry(type_id), ids, Streams())


def _node(catalog: SensorCatalog, clock: SimClock | None = None) -> CatalogEdgeNode:
    devices = [
        _device(catalog, "m02-vib", VIBRATION),
        _device(catalog, "m01-temp"),
        _device(catalog, "m01-vib", VIBRATION),
    ]
    return CatalogEdgeNode(
        GROUP, NODE, devices, clock=clock or SimClock(tick_hz=1_000), epoch_ms=EPOCH_MS
    )


def _born(catalog: SensorCatalog, clock: SimClock | None = None) -> CatalogEdgeNode:
    node = _node(catalog, clock)
    node.session.connect()
    node.births()
    return node


def _advance(clock: SimClock, at_s: float) -> None:
    clock.advance_to(SimInstant(int(at_s * 1_000)))


# What a node is built from.


def test_a_node_keeps_its_devices_in_order_of_device_id(catalog):
    node = _node(catalog)

    assert [device.device_id for device in node.devices] == ["m01-temp", "m01-vib", "m02-vib"]
    assert node.ids == SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id="")
    assert node.device("m01-vib").entry.type_id == VIBRATION
    assert isinstance(node.session, EdgeNodeSession)


def test_the_session_of_a_node_is_born_with_the_metrics_its_devices_declare(catalog):
    node = _node(catalog)

    aliases = node.session.alias_table()

    assert [key for key in aliases if key[0] is not None] == [
        ("m01-temp", "motor_temp_c"),
        ("m01-vib", "vibration_rms_mm_s"),
        ("m02-vib", "vibration_rms_mm_s"),
    ]
    assert len(set(aliases.values())) == len(aliases)


def test_a_node_hosts_at_least_one_device(catalog):
    with pytest.raises(CatalogDeviceError, match="was given no device"):
        CatalogEdgeNode(GROUP, NODE, [], clock=SimClock(tick_hz=1_000))


def test_a_node_refuses_a_device_addressed_below_another_node_or_group(catalog):
    clock = SimClock(tick_hz=1_000)
    elsewhere = _device(catalog, "m01-temp", node="line-02")
    other_group = CatalogDevice(
        catalog.entry(RTD),
        SparkplugIds(group_id="twinflow:dc-01:receiving", edge_node_id=NODE, device_id="m01-temp"),
        Streams(),
    )

    with pytest.raises(
        CatalogDeviceError, match="is addressed below twinflow:dc-01:conveyance/line-02"
    ):
        CatalogEdgeNode(GROUP, NODE, [elsewhere], clock=clock)
    with pytest.raises(CatalogDeviceError, match="is addressed below twinflow:dc-01:receiving"):
        CatalogEdgeNode(GROUP, NODE, [other_group], clock=clock)


def test_a_node_refuses_two_devices_of_one_id(catalog):
    twins = [_device(catalog, "m01-temp"), _device(catalog, "m01-temp")]

    with pytest.raises(CatalogDeviceError, match="two devices named 'm01-temp'"):
        CatalogEdgeNode(GROUP, NODE, twins, clock=SimClock(tick_hz=1_000))


def test_a_device_the_node_does_not_host_is_refused_with_the_ones_it_does(catalog):
    node = _node(catalog)

    with pytest.raises(CatalogDeviceError, match="hosts no device 'm09-temp'; it hosts m01-temp"):
        node.device("m09-temp")


# The births.


def test_the_births_are_the_nbirth_and_then_each_dbirth_in_order_of_device_id(catalog):
    node = _node(catalog)
    node.session.connect()

    births = node.births()

    assert [message.message_type for message in births] == [
        MessageType.NBIRTH,
        MessageType.DBIRTH,
        MessageType.DBIRTH,
        MessageType.DBIRTH,
    ]
    assert [message.topic.rsplit("/", 1)[-1] for message in births[1:]] == [
        "m01-temp",
        "m01-vib",
        "m02-vib",
    ]
    assert [message.payload.seq for message in births] == [0, 1, 2, 3]


def test_a_session_is_born_once_the_nbirth_and_every_dbirth_have_gone_out(catalog):
    node = _node(catalog)
    session = node.session
    assert not session.is_born

    session.connect()
    assert not session.is_born
    session.node_birth()
    session.device_birth("m01-temp")
    session.device_birth("m01-vib")
    assert not session.is_born
    session.device_birth("m02-vib")
    assert session.is_born

    session.device_death("m01-vib")
    assert not session.is_born
    session.device_birth("m01-vib")
    assert session.is_born
    session.disconnect()
    assert not session.is_born


# A step.


def test_a_node_that_is_not_born_takes_no_sample_and_no_draw(catalog):
    node, untouched = _node(catalog), _born(catalog)

    with pytest.raises(RuntimeError, match="has not published its birth certificates"):
        node.sample(ctx(0.0))
    node.session.connect()
    with pytest.raises(RuntimeError, match="has not published its birth certificates"):
        node.sample(ctx(0.0))
    node.births()

    assert node.sample(ctx(0.0)).outcomes == untouched.sample(ctx(0.0)).outcomes
    assert node.counters.generated == 3


def test_a_step_with_no_connection_takes_its_samples_and_builds_no_ddata(catalog):
    clock, usual_clock = SimClock(tick_hz=1_000), SimClock(tick_hz=1_000)
    node, usual = _born(catalog, clock), _born(catalog, usual_clock)
    steps, usual_steps = [], []
    for index, connected in enumerate((True, False, True)):
        at_s = index * QUARTER
        _advance(clock, at_s)
        _advance(usual_clock, at_s)
        steps.append(node.sample(ctx(at_s), connected=connected))
        usual_steps.append(usual.sample(ctx(at_s)))

    lost = steps[1]
    assert (lost.messages, lost.unsent) == ((), 2)
    assert [
        (device_id, outcome.disposition, outcome.reading) for device_id, outcome in lost.outcomes
    ] == [
        ("m01-vib", Disposition.UNSENT, None),
        ("m02-vib", Disposition.UNSENT, None),
    ]
    # The sample is the one a connected node takes, and so is every later one.
    for step, usual_step in zip(steps, usual_steps, strict=True):
        assert [outcome.observed for _, outcome in step.outcomes] == [
            outcome.observed for _, outcome in usual_step.outcomes
        ]
    # A reading keeps the number it has on the connected node, so the loss
    # shows as the number a listener never hears.
    assert [outcome.ground_truth["seq"] for _, outcome in lost.outcomes] == [1, 1]
    assert [outcome.ground_truth["seq"] for _, outcome in steps[2].outcomes] == [2, 2]
    # The session sent nothing, so its own sequence number does not move.
    assert [message.payload.seq for message in steps[2].messages] == [7, 8]
    assert [message.payload.seq for message in usual_steps[2].messages] == [9, 10]
    counters = node.counters
    assert (counters.generated, counters.published, counters.dropped) == (7, 5, 2)
    assert counters.balanced
    assert [device.unsent for device in node.devices] == [0, 1, 1]


def test_a_node_that_is_not_born_and_not_connected_takes_its_samples(catalog):
    node, usual = _node(catalog), _born(catalog)

    step = node.sample(ctx(0.0), connected=False)

    assert (step.messages, step.unsent) == ((), 3)
    assert [outcome.observed for _, outcome in step.outcomes] == [
        outcome.observed for _, outcome in usual.sample(ctx(0.0)).outcomes
    ]


def test_a_step_samples_the_channels_that_are_due_and_publishes_one_ddata_a_device(catalog):
    clock = SimClock(tick_hz=1_000)
    node = _born(catalog, clock)

    first = node.sample(ctx(0.0))
    _advance(clock, QUARTER)
    second = node.sample(ctx(QUARTER))

    assert isinstance(first, NodeStep)
    assert [device_id for device_id, _ in first.outcomes] == ["m01-temp", "m01-vib", "m02-vib"]
    assert [message.message_type for message in first.messages] == [MessageType.DDATA] * 3
    assert [message.topic.rsplit("/", 1)[-1] for message in first.messages] == [
        "m01-temp",
        "m01-vib",
        "m02-vib",
    ]
    # The probe is sampled hourly and the vibration channels every 900 s.
    assert [device_id for device_id, _ in second.outcomes] == ["m01-vib", "m02-vib"]
    assert len(second.messages) == 2
    assert [m.payload.seq for m in (*first.messages, *second.messages)] == [4, 5, 6, 7, 8]


def test_a_day_of_steps_samples_each_channel_at_its_own_interval(catalog):
    clock = SimClock(tick_hz=1_000)
    node = _born(catalog, clock)

    taken: dict[str, int] = {}
    for step in range(97):
        _advance(clock, step * QUARTER)
        for device_id, _ in node.sample(ctx(step * QUARTER)).outcomes:
            taken[device_id] = taken.get(device_id, 0) + 1

    assert taken == {"m01-temp": 25, "m01-vib": 97, "m02-vib": 97}
    assert node.counters.generated == 219
    assert node.counters.balanced


def test_a_step_with_a_context_for_some_devices_samples_only_those(catalog):
    node = _born(catalog)

    step = node.sample({"m02-vib": ctx(0.0)})

    assert [device_id for device_id, _ in step.outcomes] == ["m02-vib"]
    assert node.device("m01-vib").counters.generated == 0
    with pytest.raises(CatalogDeviceError, match="hosts no device 'm09-vib'"):
        node.sample({"m09-vib": ctx(QUARTER)})


def test_the_counters_of_a_node_are_the_sum_over_its_devices(catalog):
    devices = [
        _device(catalog, "m01-temp"),
        CatalogDevice(
            catalog.entry(RTD),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id="m02-temp"),
            Streams(),
            deadband=absolute(5.0),
        ),
    ]
    clock = SimClock(tick_hz=1_000)
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
    node.session.connect()
    node.births()

    for hour in range(10):
        _advance(clock, hour * HOUR)
        node.sample(ctx(hour * HOUR))

    total = node.counters
    assert (total.generated, total.published, total.deadbanded) == (20, 11, 9)
    assert total.balanced
    assert node.device("m02-temp").counters.published == 1


# A fleet of fifty devices.


def _placements() -> list[DevicePlacement]:
    """Five lines of five motors, each motor with a temperature probe and a vibration sensor."""
    placements = []
    for line in range(1, 6):
        for motor in range(1, 6):
            stem = f"line-{line:02d}-m{motor:02d}"
            placements.append(DevicePlacement(f"{stem}-temp", RTD, f"line-{line:02d}"))
            placements.append(DevicePlacement(f"{stem}-vib", VIBRATION, f"line-{line:02d}"))
    return placements


def _schedule(root: Path, catalog: SensorCatalog) -> SensorFaultSchedule:
    path = root / "schedule.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    fleet = {placement.device_id: placement.type_id for placement in _placements()}
    return load_fault_schedule(path, catalog, devices=fleet)


def _run_fleet(catalog: SensorCatalog, schedule: SensorFaultSchedule, seed: int = SEED):
    """One day of the fleet at steps of 900 s: its nodes, its messages, and its outcomes."""
    clock = SimClock(tick_hz=1_000)
    nodes = catalog_fleet(
        catalog,
        GROUP,
        _placements(),
        Streams(seed),
        clock=clock,
        epoch_ms=EPOCH_MS,
        schedule=schedule,
        deadband={RTD: absolute(0.35, heartbeat=6 * HOUR)},
    )
    messages: list[Message] = []
    outcomes = []
    for node in nodes:
        node.session.connect()
        messages.extend(node.births())
    for step in range(97):
        _advance(clock, step * QUARTER)
        for node in nodes:
            taken = node.sample(ctx(step * QUARTER))
            messages.extend(taken.messages)
            outcomes.extend(taken.outcomes)
    return clock, nodes, messages, outcomes


def test_fifty_devices_of_the_shipped_catalog_publish_a_day_to_a_host(catalog, tmp_path):
    schedule = _schedule(tmp_path, catalog)
    clock, nodes, messages, outcomes = _run_fleet(catalog, schedule)
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    host.birth()
    for message in messages:
        assert host.receive(message) == ()

    # Five nodes, fifty devices, and each channel sampled at its own interval.
    assert [node.ids.edge_node_id for node in nodes] == [f"line-{n:02d}" for n in range(1, 6)]
    assert sum(len(node.devices) for node in nodes) == 50
    taken: dict[str, int] = {}
    for device_id, _ in outcomes:
        taken[device_id] = taken.get(device_id, 0) + 1
    assert len(taken) == 50
    assert {count for device_id, count in taken.items() if device_id.endswith("-temp")} == {25}
    assert {count for device_id, count in taken.items() if device_id.endswith("-vib")} == {97}

    # Every sample is counted once, and the deadband holds back probe samples only.
    generated = sum(node.counters.generated for node in nodes)
    published = sum(node.counters.published for node in nodes)
    assert generated == len(outcomes) == 25 * 25 + 25 * 97
    assert all(node.counters.balanced for node in nodes)
    assert 25 * 97 < published < generated
    assert sum(m.message_type is MessageType.DDATA for m in messages) == published
    held = {device_id for device_id, o in outcomes if o.disposition is Disposition.DEADBANDED}
    assert held
    assert all(device_id.endswith("-temp") for device_id in held)

    # The host holds every node and every device, each with its last reading.
    states = host.nodes()
    assert [state.edge_node_id for state in states] == [f"line-{n:02d}" for n in range(1, 6)]
    assert all(state.online and len(state.devices) == 10 for state in states)
    last = {
        device_id: outcome.reading["observed_value"]
        for device_id, outcome in outcomes
        if outcome.reading is not None
    }
    seen = {
        device.device_id: device.metrics[0].value for state in states for device in state.devices
    }
    assert seen == last
    assert all(device.online for state in states for device in state.devices)

    # The two scheduled faults act on their devices and on no other.
    faulted = {
        device_id: set(outcome.observed.fault_tags)
        for device_id, outcome in outcomes
        if outcome.observed.fault_tags
    }
    assert faulted == {
        "line-02-m03-temp": {"drift:excess_drift"},
        "line-04-m01-temp": {"stuck_at:held_at_rail"},
    }
    assert seen["line-04-m01-temp"] != 850.0
    assert 850.0 in [
        outcome.reading["observed_value"]
        for device_id, outcome in outcomes
        if device_id == "line-04-m01-temp" and outcome.reading is not None
    ]

    # Nothing that left a device holds a fault label, and the answer key does.
    labels = schedule_labels(schedule)
    mirrors = [
        record
        for node in nodes
        for message in messages
        if message.topic.split("/")[3] == node.ids.edge_node_id
        for record in node.session.mirror_records(message)
    ]
    assert len(mirrors) == published + 50
    assert label_leaks(messages, labels=labels) == ()
    assert label_leaks(mirrors, labels=labels) == ()
    assert label_leaks(states, labels=labels) == ()
    assert label_leaks([outcome.ground_truth for _, outcome in outcomes], labels=labels)


def test_two_runs_of_one_seed_publish_the_same_messages_and_another_seed_does_not(
    catalog, tmp_path
):
    schedule = _schedule(tmp_path, catalog)

    _, _, first, _ = _run_fleet(catalog, schedule)
    _, _, second, _ = _run_fleet(catalog, schedule)
    _, _, other, _ = _run_fleet(catalog, schedule, seed=SEED + 1)

    assert first == second
    assert first != other
    assert [message.topic for message in first[:60]] == [message.topic for message in other[:60]]


def test_a_device_id_is_unique_in_the_fleet(catalog):
    placements = [
        DevicePlacement("m01-temp", RTD, "line-01"),
        DevicePlacement("m01-temp", RTD, "line-02"),
    ]

    with pytest.raises(CatalogDeviceError, match="a device id is unique in the fleet"):
        catalog_fleet(catalog, GROUP, placements, Streams(), clock=SimClock(tick_hz=1_000))


def test_a_placement_of_a_type_the_catalog_does_not_hold_is_refused(catalog):
    placements = [DevicePlacement("m01-flow", "flow_meter", "line-01")]

    with pytest.raises(CatalogDeviceError, match="is of type 'flow_meter', which the catalog"):
        catalog_fleet(catalog, GROUP, placements, Streams(), clock=SimClock(tick_hz=1_000))


def test_a_scheduled_fault_names_a_device_the_fleet_holds_as_the_type_it_holds(catalog, tmp_path):
    schedule = _schedule(tmp_path, catalog)
    clock = SimClock(tick_hz=1_000)
    without = [p for p in _placements() if p.device_id != "line-02-m03-temp"]
    swapped = [
        DevicePlacement(p.device_id, VIBRATION, p.edge_node_id)
        if p.device_id == "line-04-m01-temp"
        else p
        for p in _placements()
    ]

    with pytest.raises(
        CatalogDeviceError, match="F-DEV-DRIFT.0001 is on device 'line-02-m03-temp', which the"
    ):
        catalog_fleet(catalog, GROUP, without, Streams(), clock=clock, schedule=schedule)
    with pytest.raises(CatalogDeviceError, match="as a rtd_pt100, and the fleet holds it as a"):
        catalog_fleet(catalog, GROUP, swapped, Streams(), clock=clock, schedule=schedule)


def test_a_deadband_for_a_type_no_device_is_of_is_refused(catalog):
    placements = [DevicePlacement("m01-temp", RTD, "line-01")]

    with pytest.raises(CatalogDeviceError, match="a deadband was given for type"):
        catalog_fleet(
            catalog,
            GROUP,
            placements,
            Streams(),
            clock=SimClock(tick_hz=1_000),
            deadband={VIBRATION: absolute(0.5)},
        )


def test_one_deadband_policy_covers_every_device_of_the_fleet(catalog):
    clock = SimClock(tick_hz=1_000)
    placements = [
        DevicePlacement("m01-temp", RTD, "line-01"),
        DevicePlacement("m01-vib", VIBRATION, "line-01"),
    ]
    (node,) = catalog_fleet(
        catalog, GROUP, placements, Streams(), clock=clock, deadband=absolute(50.0)
    )
    node.session.connect()
    node.births()

    for step in range(9):
        _advance(clock, step * QUARTER)
        node.sample(ctx(step * QUARTER))

    # A band no reading crosses leaves the first sample of each device.
    assert node.counters.published == 2
    assert node.counters.deadbanded == 10


def test_a_clock_for_each_edge_node_reaches_the_session_of_that_node(catalog):
    first, second = SimClock(tick_hz=1_000), SimClock(tick_hz=1_000)
    placements = [
        DevicePlacement("m01-temp", RTD, "line-01"),
        DevicePlacement("m02-temp", RTD, "line-02"),
    ]
    nodes = catalog_fleet(
        catalog,
        GROUP,
        placements,
        Streams(),
        clock={"line-02": second, "line-01": first},
        epoch_ms=EPOCH_MS,
    )
    _advance(second, 60.0)

    stamps = []
    for node in nodes:
        node.session.connect()
        stamps.append(node.births()[0].payload.timestamp - EPOCH_MS)

    assert [node.ids.edge_node_id for node in nodes] == ["line-01", "line-02"]
    assert stamps == [0, 60_000]


def test_a_clock_is_given_for_each_edge_node_and_for_no_other(catalog):
    clock = SimClock(tick_hz=1_000)
    placements = [
        DevicePlacement("m01-temp", RTD, "line-01"),
        DevicePlacement("m02-temp", RTD, "line-02"),
    ]

    with pytest.raises(CatalogDeviceError, match="without one: line-02; on no placement: none"):
        catalog_fleet(catalog, GROUP, placements, Streams(), clock={"line-01": clock})
    with pytest.raises(CatalogDeviceError, match="without one: none; on no placement: line-09"):
        catalog_fleet(
            catalog,
            GROUP,
            placements,
            Streams(),
            clock={"line-01": clock, "line-02": clock, "line-09": clock},
        )


# A type written at run time.


def test_catalog_entry_needs_no_code(tmp_path):
    sensors = tmp_path / "catalog" / "sensors"
    sensors.mkdir(parents=True)
    (tmp_path / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(NEW_TYPE, encoding="utf-8")
    before = sorted(sys.modules)

    catalog = load_sensor_catalog(sensors)
    clock = SimClock(tick_hz=1_000)
    (node,) = catalog_fleet(
        catalog,
        GROUP,
        [DevicePlacement("pump-07-flow", "flow_meter", "line-03")],
        Streams(),
        clock=clock,
        epoch_ms=EPOCH_MS,
    )
    node.session.connect()
    node.births()
    (message,) = node.sample(SampleContext(at_s=0.0)).messages
    (record,) = node.session.mirror_records(message)

    assert record.topic == "twinflow/dc-01/conveyance/line-03/pump-07-flow/flow_l_min"
    assert record.payload["unit"] == "L/min"
    assert record.payload["value"] == pytest.approx(120.0, abs=10.0)
    assert [name for name in sorted(sys.modules) if name not in before] == []
