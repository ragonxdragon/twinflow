"""A catalog device publishes a whole-number channel as a whole number.

docs/design/sensor-catalog.md D.3.2 gives a monotone counter the Sparkplug
datatype `UInt64` and a count in a window `UInt32`. A device of the catalog
publishes a channel of any of the eight whole-number datatypes, `Int8` to
`UInt64`, with an `int` in its reading and in its metric. A value the
datatype cannot carry is refused and not wrapped.
"""

from __future__ import annotations

import dataclasses
import json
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
    DataType,
    Disposition,
    EdgeNodeSession,
    FaultInstance,
    HostAppSession,
    SampleContext,
    SignalModelError,
    SparkplugIds,
    changed_metrics,
    decode_payload,
    encode_payload,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED = 7
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
DEVICE = "enc-01"
IDS = SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=DEVICE)
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000

REGISTRY = """\
capabilities:
  - id: anything
    realised_by: "twinflow.sensors.CatalogDevice"
"""

#: A register that wraps at 2^32, and a level with noise on it.
ENTRY = """\
- type_id: test_whole
  display_name: A type of whole-number channels written for a test
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.motor"
  edge_tier_default: 0
  capability_unlocks:
    - anything
  channels:
    - channel_id: register
      measurand: count
      unit: "1"
      datatype: UInt64
      uns_parameter: pulse_count
      publish_policy: { kind: periodic, interval_s: 60 }
      resolution: 1
      signal_model:
        kind: counter
        params: { rollover: 4294967296, start: 4294967000 }
        baseline: { kind: constant, value: 2.5 }
        noise: { kind: none }
      drift: { kind: none, why: "a register does not drift" }
      msa:
        msa_note: "no gauge study reads this channel"
    - channel_id: level
      measurand: level
      unit: "1"
      datatype: Int16
      uns_parameter: level_steps
      publish_policy: { kind: periodic, interval_s: 60 }
      resolution: 1
      signal_model:
        kind: steady_state
        baseline: { kind: constant, value: 20.0 }
        noise: { kind: gaussian, sigma: 3.0 }
      drift: { kind: none, why: "the test declares none" }
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
    - mode_id: reads_nothing
      catalog_id: F-DEV-STUCK
      kind: stuck_at
      target_channel: level
      params: { mode: nan }
      detection_signature: "the test declares none"
"""

LEVEL_DATATYPE = "      datatype: Int16\n"
LEVEL_BASELINE = "baseline: { kind: constant, value: 20.0 }"
LEVEL_NOISE = "noise: { kind: gaussian, sigma: 3.0 }"
LEVEL_RESOLUTION = (
    "      uns_parameter: level_steps\n"
    "      publish_policy: { kind: periodic, interval_s: 60 }\n"
    "      resolution: 1\n"
)


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


def _entry(root: Path, *edits: tuple[str, str]) -> CatalogEntry:
    """The test entry, with each `(old, new)` piece of its YAML replaced."""
    text = ENTRY
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(text, encoding="utf-8")
    return load_sensor_catalog(sensors).entry("test_whole")


def _device(root: Path, *edits: tuple[str, str], **options: Any) -> CatalogDevice:
    return CatalogDevice(_entry(root, *edits), IDS, _streams, **options)


def _quiet_level(datatype: str, value: float) -> tuple[tuple[str, str], ...]:
    """Edits that make the level channel a noise-free constant of one datatype."""
    return (
        (LEVEL_DATATYPE, f"      datatype: {datatype}\n"),
        (LEVEL_BASELINE, f"baseline: {{ kind: constant, value: {value} }}"),
        (LEVEL_NOISE, "noise: { kind: none }"),
    )


def _minute(step: int) -> SampleContext:
    return SampleContext(at_s=step * 60.0, state="running")


# What a whole-number channel publishes.


def test_a_whole_number_channel_carries_an_int_in_its_reading_and_its_metric(tmp_path):
    device = _device(tmp_path)

    readings = []
    for step in range(4):
        register, level = device.sample(_minute(step))
        assert register.disposition is Disposition.PUBLISHED
        assert register.reading is not None and level.reading is not None
        readings.append(register.reading["observed_value"])
        assert type(level.reading["observed_value"]) is int
        metrics = changed_metrics([register, level])
        assert {name: type(value) for name, value in metrics.items()} == {
            "pulse_count": int,
            "level_steps": int,
        }

    # 150 counts a minute from 296 below the rollover of 2^32.
    assert readings == [4294967000, 4294967150, 4, 154]
    assert all(type(reading) is int for reading in readings)


def test_a_whole_number_metric_is_declared_under_its_datatype(tmp_path):
    device = _device(tmp_path)

    specs = {spec.name: spec.datatype for spec in device.metric_specs}

    assert specs == {"pulse_count": DataType.UInt64, "level_steps": DataType.Int16}


def test_the_reading_of_a_whole_number_channel_is_valid_against_the_published_schema(tmp_path):
    schema = json.loads((REPO_ROOT / "schemas" / READING_SCHEMA).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    device = _device(tmp_path)

    for step in range(3):
        for outcome in device.sample(_minute(step)):
            assert outcome.reading is not None
            assert list(validator.iter_errors(outcome.reading)) == []


def test_the_reading_is_the_reported_value_rounded_to_a_whole_number(tmp_path):
    device = _device(tmp_path)

    values = []
    for step in range(200):
        _, level = device.sample(_minute(step))
        assert level.reading is not None
        reported = level.observed.observed_value
        assert reported is not None
        assert level.reading["observed_value"] == reported == round(reported)
        assert abs(reported - level.observed.clean_value) <= 0.5
        values.append(level.reading["observed_value"])

    # Noise of 3 on a level of 20 gives more than a handful of whole numbers.
    assert len(set(values)) > 5


def test_a_whole_number_message_goes_through_the_codec_and_reaches_a_host(tmp_path):
    clock = SimClock(tick_hz=1_000)
    device = _device(tmp_path)
    session = EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        devices={DEVICE: device.metric_specs},
        clock=clock,
        epoch_ms=EPOCH_MS,
    )
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    host.birth()
    session.connect()
    host.receive(session.node_birth())
    host.receive(session.device_birth(DEVICE))
    names: dict[int | None, str] = {
        alias: name for (_, name), alias in session.alias_table().items()
    }
    datatypes = {spec.name: spec.datatype for spec in device.metric_specs}

    for step in range(3):
        clock.advance_to(SimInstant(step * 60_000))
        message = device.ddata(session, device.sample(_minute(step)))
        assert message is not None
        # A data metric of the session leaves its datatype out, and the codec
        # writes none without one, so the datatype of the birth is put back.
        typed = dataclasses.replace(
            message.payload,
            metrics=tuple(
                dataclasses.replace(metric, datatype=datatypes[names[metric.alias]])
                for metric in message.payload.metrics
            ),
        )
        decoded = decode_payload(encode_payload(typed))
        assert [metric.value for metric in decoded.metrics] == [
            metric.value for metric in message.payload.metrics
        ]
        assert all(type(metric.value) is int for metric in decoded.metrics)
        assert host.receive(message) == ()
        mirrored = {
            record.topic.rsplit("/", 1)[1]: record for record in session.mirror_records(message)
        }
        assert set(mirrored) == {"pulse_count", "level_steps"}

    (held,) = host.node(GROUP, NODE).devices
    by_name = {metric.name: metric.value for metric in held.metrics}
    assert by_name["pulse_count"] == 4
    assert type(by_name["level_steps"]) is int


@pytest.mark.parametrize(
    "datatype", ["Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64"]
)
def test_each_of_the_eight_whole_number_datatypes_is_published(tmp_path, datatype):
    device = _device(tmp_path, *_quiet_level(datatype, 20.0))

    _, level = device.sample(_minute(0))

    assert level.reading is not None
    assert level.reading["observed_value"] == 20
    assert type(level.reading["observed_value"]) is int


def test_a_whole_number_channel_that_reads_nothing_publishes_a_null_of_bad_quality(tmp_path):
    fault = FaultInstance("F-DEV-STUCK.0001", "reads_nothing", 60.0)
    device = _device(tmp_path, faults=[fault])

    _, before = device.sample(_minute(0))
    _, during = device.sample(_minute(1))

    assert before.reading is not None and during.reading is not None
    assert type(before.reading["observed_value"]) is int
    assert before.reading["quality"] == "good"
    assert during.reading["observed_value"] is None
    assert during.reading["quality"] == "bad"
    assert changed_metrics([during]) == {"level_steps": None}


# What a whole-number channel refuses.


@pytest.mark.parametrize("resolution", ["0.5", "2.5"])
def test_a_whole_number_channel_has_a_resolution_that_is_a_whole_number(tmp_path, resolution):
    edit = (
        LEVEL_RESOLUTION,
        LEVEL_RESOLUTION.replace("resolution: 1", f"resolution: {resolution}"),
    )

    with pytest.raises(CatalogDeviceError) as caught:
        _device(tmp_path, edit)

    assert "test_whole.level is of datatype Int16 with a resolution of" in str(caught.value)
    assert "a whole number of 1 or more" in str(caught.value)


def test_a_whole_number_channel_with_no_resolution_is_refused(tmp_path):
    edit = (LEVEL_RESOLUTION, LEVEL_RESOLUTION.replace("      resolution: 1\n", ""))

    with pytest.raises(CatalogDeviceError, match="with a resolution of None"):
        _device(tmp_path, edit)


def test_a_resolution_of_several_whole_numbers_rounds_to_its_multiples(tmp_path):
    edit = (LEVEL_RESOLUTION, LEVEL_RESOLUTION.replace("resolution: 1", "resolution: 5"))
    device = _device(tmp_path, edit)

    values = []
    for step in range(50):
        _, level = device.sample(_minute(step))
        assert level.reading is not None
        values.append(level.reading["observed_value"])

    assert all(type(value) is int and value % 5 == 0 for value in values)


@pytest.mark.parametrize(
    ("datatype", "value", "carries"),
    [
        ("UInt8", 256.0, "carries 0 to 255"),
        ("UInt16", -1.0, "carries 0 to 65535"),
        ("Int8", -129.0, "carries -128 to 127"),
        ("Int16", 32768.0, "carries -32768 to 32767"),
        ("UInt32", 4294967296.0, "carries 0 to 4294967295"),
    ],
)
def test_a_value_the_datatype_cannot_carry_is_refused_and_not_wrapped(
    tmp_path, datatype, value, carries
):
    device = _device(tmp_path, *_quiet_level(datatype, value))

    with pytest.raises(CatalogDeviceError) as caught:
        device.sample(_minute(0), channels=["level"])

    assert f"test_whole.level of {DEVICE} reports" in str(caught.value)
    assert carries in str(caught.value)
    assert "refused and not wrapped" in str(caught.value)


@pytest.mark.parametrize(
    ("datatype", "value"),
    [("UInt8", 255.0), ("UInt8", 0.0), ("Int8", -128.0), ("Int8", 127.0), ("UInt16", 65535.0)],
)
def test_the_least_and_the_greatest_value_of_a_datatype_are_published(tmp_path, datatype, value):
    device = _device(tmp_path, *_quiet_level(datatype, value))

    (level,) = device.sample(_minute(0), channels=["level"])

    assert level.reading is not None
    assert level.reading["observed_value"] == int(value)


def test_a_datatype_that_is_not_a_number_is_refused_by_name(tmp_path):
    edit = (LEVEL_DATATYPE, "      datatype: Boolean\n")

    with pytest.raises(CatalogDeviceError) as caught:
        _device(tmp_path, edit)

    assert "test_whole.level is of datatype Boolean" in str(caught.value)
    assert "a whole number from Int8 to UInt64" in str(caught.value)


# The register stays exact.


def test_a_rollover_above_the_exact_range_of_a_float_is_refused(tmp_path):
    edit = ("rollover: 4294967296, start: 4294967000", "rollover: 18446744073709551616")

    with pytest.raises(SignalModelError, match="above 2\\^53 counts"):
        _device(tmp_path, edit)


def test_a_register_with_no_rollover_is_refused_once_it_passes_the_exact_range(tmp_path):
    device = _device(
        tmp_path,
        ("params: { rollover: 4294967296, start: 4294967000 }", "params: {}"),
        ("baseline: { kind: constant, value: 2.5 }", "baseline: { kind: constant, value: 1.0e15 }"),
    )
    device.sample(_minute(0), channels=["register"])

    with pytest.raises(SignalModelError, match="exact up to 2\\^53 counts"):
        device.sample(_minute(1), channels=["register"])


def test_a_register_with_a_rollover_stays_exact_over_a_long_run(tmp_path):
    device = _device(tmp_path, ("start: 4294967000", "start: 0"))

    last = None
    for day in (0, 400, 800, 100_000):
        (register,) = device.sample(
            SampleContext(at_s=day * 86400.0, state="running"), channels=["register"]
        )
        assert register.reading is not None
        last = register.reading["observed_value"]

    # 2.5 counts a second for 100,000 days, less the whole rollovers of 2^32.
    assert last == int(2.5 * 100_000 * 86400) % 4294967296
