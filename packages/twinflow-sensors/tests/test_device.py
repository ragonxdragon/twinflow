"""A device of a catalog type, held against the order docs/design/iot-fleet.md 5.2 gives the chain.

A catalog is written for the test and loaded by the loader. A device is
sampled, and each test reads one property of the chain: the order of its
steps, the streams it draws from, what a fault leaves alone, what the
deadband counts, and what reaches a Sparkplug host. The last tests build a
device from the shipped `rtd_pt100` and carry its readings through an edge
node session to a host application session.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    READING_SCHEMA,
    CatalogDevice,
    CatalogDeviceError,
    CatalogEntry,
    ChannelOutcome,
    DataType,
    DeadbandError,
    DeadbandKind,
    DeadbandPolicy,
    Disposition,
    EdgeNodeSession,
    FaultInstance,
    FaultTransformError,
    HostAppSession,
    MessageType,
    MetricSpec,
    SampleContext,
    SparkplugIds,
    bind_channel,
    changed_metrics,
    label_leaks,
    load_sensor_catalog,
    mirror_topic_for,
    noise_stream,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
MINUTE = 60.0
HOUR = 3600.0
SEED = 7

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
DEVICE = "conv-01-motor"
IDS = SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=DEVICE)
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.FaultInjector"
"""

ENTRY = """\
- type_id: test_type
  display_name: A type written for a test
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.motor"
  edge_tier_default: 0
  capability_unlocks:
    - anything
  channels:
    - channel_id: value
      measurand: thing
      unit: "Cel"
      datatype: {datatype}
      uns_parameter: thing_c
      publish_policy: {{ kind: periodic, interval_s: 60 }}
      signal_model:
        kind: steady_state
        baseline: {{ kind: constant, value: 20.0 }}
        noise: {{ kind: gaussian, sigma: 0.5 }}
        unit_offset_sigma: 0.4
      drift: {{ kind: wiener, per_day: 0.02, sigma_per_sqrt_day: 0.01 }}
      range: {{ min: 0, max: 50 }}
      resolution: 0.1
      msa:
        msa_note: "no gauge study reads this channel"
    - channel_id: other
      measurand: other
      unit: "kPa"
      datatype: Double
      uns_parameter: other_kpa
      publish_policy: {{ kind: periodic, interval_s: 600 }}
      signal_model:
        kind: steady_state
        baseline: {{ kind: constant, value: 5.0 }}
        noise: {{ kind: none }}
      drift: {{ kind: none, why: "the test declares none" }}
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
    - mode_id: a_drift
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: value
      params: {{ drift_rate_per_day: 240.0 }}
      detection_signature: "the test declares none"
    - mode_id: a_noise_up
      catalog_id: F-DEV-NOISEUP
      kind: noise_up
      target_channel: value
      params: {{ sigma_multiplier: 4.0 }}
      detection_signature: "the test declares none"
    - mode_id: a_dropout
      catalog_id: F-DEV-DROP
      kind: dropout
      target_channel: value
      params: {{}}
      detection_signature: "the test declares none"
    - mode_id: other_drift
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: other
      params: {{ drift_rate_per_day: 24.0 }}
      detection_signature: "the test declares none"
"""


def _entry(root: Path, datatype: str = "Float", text: str = ENTRY) -> CatalogEntry:
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(
        text.format(datatype=datatype), encoding="utf-8"
    )
    return load_sensor_catalog(sensors).entry("test_type")


class Streams:
    """The generator of a named stream of one seed, with the names asked for."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed
        self.asked: list[str] = []

    def __call__(self, stream: str) -> Any:
        self.asked.append(stream)
        return generator_for(stream, base_seed=self._seed)


def _device(entry: CatalogEntry, streams: Callable[[str], Any] | None = None, **options: Any):
    return CatalogDevice(entry, IDS, streams or Streams(), **options)


def _run(device: CatalogDevice, count: int, step_s: float = MINUTE) -> list[ChannelOutcome]:
    """`count` samples of the channel `value`, one a step."""
    return [
        device.sample(SampleContext(at_s=index * step_s), ["value"])[0] for index in range(count)
    ]


def _read(outcome: ChannelOutcome) -> Mapping[str, Any]:
    """The reading of an outcome that has one."""
    assert outcome.reading is not None
    return outcome.reading


def _value(outcome: ChannelOutcome) -> float:
    """The reported value of an outcome that was not dropped."""
    value = outcome.observed.observed_value
    assert value is not None
    return value


def _reason(outcome: ChannelOutcome) -> str:
    """Why the deadband decided as it did, for an outcome it was offered."""
    assert outcome.decision is not None
    return outcome.decision.reason


def absolute(value: float, heartbeat: float | None = None) -> DeadbandPolicy:
    return DeadbandPolicy(DeadbandKind.ABSOLUTE, value, heartbeat)


# What the device is.


def test_a_device_declares_one_metric_for_each_channel_under_its_uns_parameter(tmp_path):
    device = _device(_entry(tmp_path))

    assert device.device_id == DEVICE
    assert device.ids == IDS
    assert device.channels == ("value", "other")
    assert device.metric_specs == (
        MetricSpec(name="thing_c", datatype=DataType.Float, unit="Cel", eng_low=0.0, eng_high=50.0),
        MetricSpec(name="other_kpa", datatype=DataType.Double, unit="kPa"),
    )


def test_the_address_of_a_channel_is_the_address_of_the_device_and_its_parameter(tmp_path):
    device = _device(_entry(tmp_path))

    path = device.uns_path("value")

    assert path == IDS.to_uns_path("thing_c")
    assert path.topic == "twinflow/dc-01/receiving/inbound-line-01/conv-01-motor/thing_c"
    assert SparkplugIds.for_path(path) == IDS


def test_a_device_needs_a_device_id(tmp_path):
    node = SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id="")

    with pytest.raises(CatalogDeviceError, match="a device is a level below its edge node"):
        CatalogDevice(_entry(tmp_path), node, Streams())


def test_a_channel_whose_datatype_is_not_a_number_is_refused_by_name(tmp_path):
    with pytest.raises(CatalogDeviceError, match=r"test_type\.value is of datatype Boolean"):
        _device(_entry(tmp_path, datatype="Boolean"))


def test_a_whole_number_channel_with_a_fraction_for_a_resolution_is_refused(tmp_path):
    with pytest.raises(CatalogDeviceError, match="Int32 with a resolution of 0.1"):
        _device(_entry(tmp_path, datatype="Int32"))


def test_a_channel_the_entry_does_not_declare_is_refused_with_the_ones_it_does(tmp_path):
    device = _device(_entry(tmp_path))

    with pytest.raises(
        CatalogDeviceError, match="no channel 'valve'; its channels are value, other"
    ):
        device.sample(SampleContext(at_s=0.0), ["valve"])
    with pytest.raises(CatalogDeviceError, match="no channel 'valve'"):
        device.uns_path("valve")
    with pytest.raises(CatalogDeviceError, match="no channel 'valve'"):
        device.published("valve")


# The cadence.


def test_a_periodic_channel_is_due_at_first_and_then_once_its_interval_has_passed(tmp_path):
    # The channel `value` publishes every 60 s and the channel `other` every 600 s.
    device = _device(_entry(tmp_path))

    assert device.due(0.0) == ("value", "other")
    device.sample(SampleContext(at_s=0.0))
    assert device.due(59.0) == ()
    assert device.due(60.0) == ("value",)
    device.sample(SampleContext(at_s=60.0), device.due(60.0))
    assert device.due(119.9) == ()
    assert device.due(600.0) == ("value", "other")


def test_a_channel_is_not_due_at_an_instant_before_its_last_sample(tmp_path):
    device = _device(_entry(tmp_path))
    device.sample(SampleContext(at_s=1200.0))

    assert device.due(30.0) == ()
    assert device.due(1200.0) == ()


def test_stepping_by_what_is_due_samples_each_channel_at_its_interval(tmp_path):
    device = _device(_entry(tmp_path))
    taken = {"value": [], "other": []}

    # Steps of 0.1 s are not whole in binary, and the count still comes out.
    for step in range(12_001):
        at_s = step * 0.1
        for outcome in device.sample(SampleContext(at_s=at_s), device.due(at_s)):
            taken[outcome.channel_id].append(at_s)

    assert len(taken["value"]) == 21
    assert len(taken["other"]) == 3
    assert taken["value"][:3] == pytest.approx([0.0, 60.0, 120.0])


def test_a_channel_published_on_an_event_has_no_cadence_and_is_never_due(tmp_path):
    on_event = ENTRY.replace("{{ kind: periodic, interval_s: 600 }}", "{{ kind: event }}")
    device = _device(_entry(tmp_path, text=on_event))

    assert device.due(0.0) == ("value",)
    device.sample(SampleContext(at_s=0.0), ["other"])
    assert device.due(86400.0) == ("value",)
    assert device.published("other") == 1


# The streams.


def test_a_device_asks_once_for_each_stream_it_draws_from_and_for_no_other(tmp_path):
    streams = Streams()
    faults = [
        FaultInstance("F-DEV-NOISEUP.0001", "a_noise_up", 0.0),
        FaultInstance("F-DEV-DRIFT.0002", "other_drift", 0.0),
    ]

    device = _device(_entry(tmp_path), streams, faults=faults)
    _run(device, 5)
    device.sample(SampleContext(at_s=5 * MINUTE))

    assert sorted(streams.asked) == [
        "fault.F-DEV-DRIFT.0002.progression",
        "fault.F-DEV-NOISEUP.0001.progression",
        "provision.device.conv-01-motor.unit_offset",
        "sensor.other.conv-01-motor.noise",
        "sensor.thing.conv-01-motor.drift",
        "sensor.thing.conv-01-motor.noise",
    ]


def test_two_devices_of_one_seed_report_the_same_and_another_device_does_not(tmp_path):
    entry = _entry(tmp_path)
    other_ids = SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id="conv-02-motor")

    first = [_read(outcome) for outcome in _run(_device(entry), 20)]
    second = [_read(outcome) for outcome in _run(_device(entry), 20)]
    elsewhere = [_read(outcome) for outcome in _run(CatalogDevice(entry, other_ids, Streams()), 20)]

    assert first == second
    assert [reading["observed_value"] for reading in first] != [
        reading["observed_value"] for reading in elsewhere
    ]


def test_the_noise_of_a_device_is_the_noise_of_its_stream(tmp_path):
    entry = _entry(tmp_path)
    device = _device(entry)
    outcomes = _run(device, 6)

    # The same channel, bound by hand with the offset the device carries.
    offset = outcomes[0].observed.clean_value - 20.0
    rng = generator_for(noise_stream(entry.channel("value"), DEVICE), base_seed=SEED)
    drift_rng = generator_for("sensor.thing.conv-01-motor.drift", base_seed=SEED)
    by_hand = bind_channel(entry, "value", unit_offset=0.0).series(
        [SampleContext(at_s=index * MINUTE) for index in range(6)], rng, drift_rng
    )

    offsets = [
        outcome.observed.clean_value - sample.clean_value
        for outcome, sample in zip(outcomes, by_hand, strict=True)
    ]
    assert offsets == pytest.approx([offset - by_hand[0].noise - by_hand[0].drift] * 6)
    assert offsets[0] != 0.0


# The order of the chain.


def test_a_fault_leaves_the_clean_values_of_the_device_where_they_were(tmp_path):
    entry = _entry(tmp_path)
    fault = FaultInstance("F-DEV-NOISEUP.0001", "a_noise_up", 10 * MINUTE, clear_s=20 * MINUTE)

    healthy = _run(_device(entry), 30)
    faulted = _run(_device(entry, faults=[fault]), 30)

    assert [o.observed.clean_value for o in faulted] == [o.observed.clean_value for o in healthy]
    differs = [
        index
        for index, (a, b) in enumerate(zip(faulted, healthy, strict=True))
        if a.observed.observed_value != b.observed.observed_value
    ]
    assert differs
    assert set(differs) <= set(range(10, 20))
    assert all(faulted[index].observed.fault_tags == ("noise_up:a_noise_up",) for index in differs)


def test_the_reported_value_is_rounded_after_the_fault_and_the_clean_value_is_not(tmp_path):
    fault = FaultInstance("F-DEV-DRIFT.0001", "a_drift", 0.0)

    outcomes = _run(_device(_entry(tmp_path), faults=[fault]), 30)

    for outcome in outcomes:
        value = _value(outcome)
        assert value == round(value, 1)
        assert _read(outcome)["observed_value"] == value
    # 240 a day is 1/6 a minute, which is off the grid of 0.1.
    drifted = [_value(o) - o.observed.clean_value for o in outcomes]
    assert drifted[29] == pytest.approx(29 / 6, abs=0.05)
    assert any(o.observed.clean_value != round(o.observed.clean_value, 1) for o in outcomes)
    assert all(o.ground_truth["clean_value"] == o.observed.clean_value for o in outcomes)


def test_a_dropped_sample_is_never_offered_to_the_deadband(tmp_path):
    fault = FaultInstance("F-DEV-DROP.0001", "a_dropout", 5 * MINUTE, clear_s=10 * MINUTE)
    device = _device(_entry(tmp_path), faults=[fault])

    outcomes = _run(device, 15)

    dropped = [index for index, o in enumerate(outcomes) if o.disposition is Disposition.DROPPED]
    assert dropped == [5, 6, 7, 8, 9]
    for index in dropped:
        outcome = outcomes[index]
        assert outcome.reading is None
        assert outcome.decision is None
        assert outcome.ground_truth["disposition"] == "dropped"
        assert outcome.ground_truth["fault_instance_ids"] == ["F-DEV-DROP.0001"]
        assert math.isfinite(outcome.ground_truth["clean_value"])
    assert device.dropouts == 5
    assert device.counters.generated == 10
    assert device.counters.published == 10
    assert device.published("value") == 10
    assert [_read(o)["seq"] for o in outcomes if o.reading] == list(range(10))


def test_samples_of_a_channel_go_in_time_order_and_a_refused_instant_takes_no_draw(tmp_path):
    entry = _entry(tmp_path)
    device, untouched = _device(entry), _device(entry)
    for each in (device, untouched):
        each.sample(SampleContext(at_s=0.0))
        each.sample(SampleContext(at_s=120.0), ["other"])

    # The channel `value` could take a sample at 60 s. The channel `other` could not.
    with pytest.raises(
        CatalogDeviceError,
        match=r"test_type\.other of conv-01-motor is sampled at 60 s after 120 s",
    ):
        device.sample(SampleContext(at_s=60.0))

    after = device.sample(SampleContext(at_s=180.0))
    assert after == untouched.sample(SampleContext(at_s=180.0))
    assert device.counters == untouched.counters


# The deadband and the counts.


def test_a_device_with_no_deadband_publishes_every_sample(tmp_path):
    device = _device(_entry(tmp_path))

    outcomes = _run(device, 12)

    assert [o.disposition for o in outcomes] == [Disposition.PUBLISHED] * 12
    assert {_reason(o) for o in outcomes} == {"no_deadband"}
    assert device.counters.published == 12
    assert device.counters.deadbanded == 0


def test_the_deadband_holds_samples_back_and_only_a_published_one_takes_a_seq(tmp_path):
    device = _device(_entry(tmp_path), deadband=absolute(1.0, heartbeat=10 * MINUTE))

    outcomes = _run(device, 120)

    published = [o for o in outcomes if o.disposition is Disposition.PUBLISHED]
    held = [o for o in outcomes if o.disposition is Disposition.DEADBANDED]
    assert len(published) + len(held) == 120
    assert held
    assert [_read(o)["seq"] for o in published] == list(range(len(published)))
    assert all(o.reading is None and o.ground_truth["seq"] is None for o in held)
    assert all(_reason(o) == "inside_band" for o in held)
    assert {_reason(o) for o in published} >= {"first", "interval"}
    assert device.counters.generated == 120
    assert device.counters.published == len(published) == device.published("value")
    assert device.counters.deadbanded == len(held)
    assert device.counters.balanced
    assert device.counters.suppression_rate == pytest.approx(len(held) / 120)


def test_every_sample_has_an_answer_key_record_whatever_became_of_it(tmp_path):
    fault = FaultInstance("F-DEV-DROP.0001", "a_dropout", 30 * MINUTE, clear_s=40 * MINUTE)
    device = _device(_entry(tmp_path), faults=[fault], deadband=absolute(1.0, 10 * MINUTE))

    outcomes = _run(device, 60)

    assert [o.ground_truth["device_ts"] for o in outcomes] == [i * MINUTE for i in range(60)]
    assert {o.ground_truth["disposition"] for o in outcomes} == {
        "published",
        "deadbanded",
        "dropped",
    }
    assert all(o.ground_truth["disposition"] == o.disposition.value for o in outcomes)
    assert device.counters.generated + device.dropouts == 60


def test_one_policy_covers_every_channel_and_a_mapping_covers_the_ones_it_names(tmp_path):
    entry = _entry(tmp_path)
    everywhere = _device(entry, deadband=absolute(1.0))
    named = _device(entry, deadband={"other": absolute(1.0)})
    contexts = [SampleContext(at_s=index * MINUTE) for index in range(40)]

    for device in (everywhere, named):
        for ctx in contexts:
            device.sample(ctx)

    # The channel `other` holds one level, so its deadband holds back all but the first.
    assert everywhere.published("other") == named.published("other") == 1
    assert everywhere.published("value") < 40
    assert named.published("value") == 40
    assert named.counters.generated == everywhere.counters.generated == 80
    assert named.counters.balanced
    assert everywhere.counters.balanced


def test_a_deadband_for_a_channel_the_entry_does_not_declare_is_refused(tmp_path):
    with pytest.raises(CatalogDeviceError, match="a deadband was given for channel 'valve'"):
        _device(_entry(tmp_path), deadband={"valve": absolute(1.0)})


def test_a_percent_deadband_is_refused_on_a_channel_with_no_range(tmp_path):
    percent = DeadbandPolicy(DeadbandKind.PERCENT, 0.5)

    with pytest.raises(DeadbandError, match=r"test_type\.other declares no range"):
        _device(_entry(tmp_path), deadband=percent)

    # The channel `value` declares a range of 50, so half a percent is 0.25.
    device = _device(_entry(tmp_path), deadband={"value": percent})
    assert _reason(_run(device, 2)[0]) == "first"


# The faults.


def test_a_fault_of_a_mode_the_entry_does_not_declare_is_refused_with_a_hint(tmp_path):
    fault = FaultInstance("F-DEV-DRIFT.0001", "a_drif", 0.0)

    with pytest.raises(FaultTransformError, match="did you mean 'a_drift'"):
        _device(_entry(tmp_path), faults=[fault])


def test_a_fault_changes_only_the_channel_its_mode_targets(tmp_path):
    entry = _entry(tmp_path)
    fault = FaultInstance("F-DEV-DRIFT.0002", "other_drift", 0.0)
    healthy, faulted = _device(entry), _device(entry, faults=[fault])
    contexts = [SampleContext(at_s=index * HOUR) for index in range(1, 4)]

    clean = [healthy.sample(ctx) for ctx in contexts]
    drifted = [faulted.sample(ctx) for ctx in contexts]

    for (value, _), (value_f, other_f) in zip(clean, drifted, strict=True):
        assert value_f.reading == value.reading
        assert value_f.observed.fault_tags == ()
        assert other_f.observed.fault_tags == ("drift:other_drift",)
    assert [_read(other)["observed_value"] for _, other in drifted] == pytest.approx(
        [6.0, 7.0, 8.0]
    )


def test_a_fault_the_reading_does_not_carry_is_refused_on_the_shipped_vibration_entry():
    entry = load_sensor_catalog(SHIPPED).entry("vibration_velocity_iso")
    wear = FaultInstance("F-MECH-BEARING.0001", "bearing_wear", 0.0)

    with pytest.raises(FaultTransformError, match="power_law_ramp"):
        _device(entry, faults=[wear])


# From a device to a host.


def _edge(clock: SimClock, device: CatalogDevice) -> EdgeNodeSession:
    return EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=clock,
        devices={device.device_id: device.metric_specs},
        epoch_ms=EPOCH_MS,
    )


def test_changed_metrics_are_the_readings_and_nothing_else(tmp_path):
    fault = FaultInstance("F-DEV-DROP.0001", "a_dropout", 0.0, clear_s=MINUTE)
    device = _device(_entry(tmp_path), faults=[fault], deadband={"other": absolute(1.0)})

    first = device.sample(SampleContext(at_s=0.0))
    second = device.sample(SampleContext(at_s=MINUTE))

    assert changed_metrics(first) == {"other_kpa": 5.0}
    assert changed_metrics(second) == {"thing_c": _read(second[0])["observed_value"]}
    assert changed_metrics([]) == {}


def test_a_ddata_carries_the_published_samples_and_no_message_is_made_for_none(tmp_path):
    device = _device(_entry(tmp_path), deadband=absolute(5.0))
    clock = SimClock(tick_hz=1_000)
    edge = _edge(clock, device)
    edge.connect()
    edge.node_birth()
    edge.device_birth(DEVICE)

    first = device.ddata(edge, device.sample(SampleContext(at_s=0.0)))
    second = device.ddata(edge, device.sample(SampleContext(at_s=MINUTE)))

    assert first is not None
    assert first.message_type is MessageType.DDATA
    assert len(first.payload.metrics) == 2
    assert all(metric.name is None for metric in first.payload.metrics)
    assert second is None


def test_the_readings_of_a_shipped_rtd_reach_a_host_and_carry_no_answer_key():
    catalog = load_sensor_catalog(SHIPPED)
    faults = [
        FaultInstance(
            "F-DEV-DRIFT.0001", "excess_drift", 48 * HOUR, params=(("drift_rate_per_day", 0.5),)
        ),
        FaultInstance(
            "F-DEV-STUCK.0001",
            "held_at_rail",
            120 * HOUR,
            clear_s=144 * HOUR,
            params=(("stuck_value", 850.0),),
        ),
    ]
    device = CatalogDevice(
        catalog.entry("rtd_pt100"),
        IDS,
        Streams(),
        faults=faults,
        deadband=absolute(0.35, heartbeat=6 * HOUR),
    )
    schema = json.loads((REPO_ROOT / "schemas" / READING_SCHEMA).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    clock = SimClock(tick_hz=1_000)
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    host.birth()
    edge = _edge(clock, device)
    edge.connect()
    messages = [edge.node_birth(), edge.device_birth(DEVICE)]
    readings, truth = [], []
    for hour in range(240):
        clock.advance_to(SimInstant(int(hour * HOUR * 1_000)))
        outcomes = device.sample(SampleContext(at_s=hour * HOUR, environment=18.0))
        truth.extend(outcome.ground_truth for outcome in outcomes)
        readings.extend(outcome.reading for outcome in outcomes if outcome.reading is not None)
        message = device.ddata(edge, outcomes)
        if message is not None:
            messages.append(message)
    for message in messages:
        assert host.receive(message) == ()
    mirrors = [record for message in messages for record in edge.mirror_records(message)]

    # The chain ran whole: samples were held back, and both faults reached a reading.
    assert len(truth) == 240
    assert 0 < len(readings) == device.counters.published < 240
    assert device.counters.balanced
    assert {tag for record in truth for tag in record["fault_tags"]} == {
        "drift:excess_drift",
        "stuck_at:held_at_rail",
    }
    assert 850.0 in [reading["observed_value"] for reading in readings]
    for reading in readings:
        validator.validate(reading)
    assert [reading["seq"] for reading in readings] == list(range(len(readings)))

    # The host holds the last reading the device published, under the metric of the channel.
    (held,) = host.node(GROUP, NODE).devices
    (metric,) = held.metrics
    assert held.device_id == DEVICE
    assert metric.name == "motor_temp_c"
    assert metric.value == readings[-1]["observed_value"]
    assert rx_count(messages) == len(readings)
    assert {record.topic for record in mirrors} == {
        mirror_topic_for(device.uns_path("temperature")),
        readings[0]["uns_path"],
    }

    # Nothing that left the device holds the answer key, and the answer key does.
    labels = ["F-DEV-DRIFT", "F-DEV-DRIFT.0001", "F-DEV-STUCK", "F-DEV-STUCK.0001"]
    assert label_leaks(readings, labels=labels) == ()
    assert label_leaks(messages, labels=labels) == ()
    assert label_leaks(mirrors, labels=labels) == ()
    assert label_leaks(host.nodes(), labels=labels) == ()
    assert label_leaks(truth, labels=labels)


def rx_count(messages: list[Any]) -> int:
    return sum(1 for message in messages if message.message_type is MessageType.DDATA)
