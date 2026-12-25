"""The reading a device publishes, the answer key beside it, and the fault files of a run.

docs/design/iot-fleet.md 4.4 and 5.12, and
docs/design/variability-and-faults.md R7, C.2 and C.3. A reading is held
against the published schema of `twinflow.telemetry.sensor_reading`. The
answer-key record is held against the three things that can become of a
sample. The leakage check is run over what a detector can read of a faulted
`rtd_pt100`: its readings, the Sparkplug messages that carry them, and the
plain mirror of those messages. The answer key of the same series is the
positive control, so a check that finds nothing anywhere fails here.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    ANSWER_KEY_FIELDS,
    FAULT_GROUND_TRUTH_FILE,
    FAULT_SCHEDULE_FILE,
    READING_SCHEMA,
    ChannelSample,
    DataType,
    DeadbandFilter,
    DeadbandKind,
    DeadbandPolicy,
    Disposition,
    EdgeNodeSession,
    FaultInjector,
    FaultInstance,
    FaultRunFiles,
    FaultTransformError,
    MetricSpec,
    ObservedSample,
    SampleContext,
    SensorCatalog,
    SensorFaultSchedule,
    bind_channel,
    drift_stream,
    ground_truth_record,
    label_leaks,
    load_fault_schedule,
    load_sensor_catalog,
    noise_stream,
    read_fault_ground_truth,
    reading_record,
    schedule_labels,
    write_fault_run_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED = REPO_ROOT / "catalog" / "sensors"
MINUTE = 60.0
HOUR = 3600.0

GROUP = "twinflow:dc-01:receiving"
NODE = "inbound-line-01"
DEVICE = "conv-01-motor"
UNS = "twinflow/dc-01/receiving/inbound-line-01/conv-01-motor/temperature_c"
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
      datatype: Double
      uns_parameter: thing_c
      publish_policy: { kind: periodic, interval_s: 60 }
      signal_model:
        kind: steady_state
        baseline: { kind: constant, value: 20.0 }
        noise: { kind: gaussian, sigma: 0.5 }
      drift: { kind: none, why: "the test declares none" }
      msa:
        msa_note: "no gauge study reads this channel"
  failure_modes:
    - mode_id: a_drift
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: value
      params: { drift_rate_per_day: 0.5 }
      detection_signature: "the test declares none"
    - mode_id: a_stuck_at
      catalog_id: F-DEV-STUCK
      kind: stuck_at
      target_channel: value
      params: { mode: fixed, stuck_value: 35.0 }
      detection_signature: "the test declares none"
    - mode_id: a_dropout
      catalog_id: F-DEV-DROP
      kind: dropout
      target_channel: value
      params: {}
      detection_signature: "the test declares none"
"""

SCHEDULE = """\
format: 1
faults:
  - instance_id: F-DEV-STUCK.0001
    device_id: dev-b
    type_id: test_type
    mode_id: a_stuck_at
    onset_s: 7200
    clear_s: 10800
  - instance_id: F-DEV-DRIFT.0001
    device_id: dev-a
    type_id: test_type
    mode_id: a_drift
    onset_s: 86400
  - instance_id: F-DEV-DROP.0001
    device_id: dev-a
    type_id: test_type
    mode_id: a_dropout
    onset_s: 3600
    clear_s: 5400
"""

#: The level a held value is measured against, for the one device that holds one.
LEVELS = {("dev-b", "value"): 20.0}

SHIPPED_SCHEDULE = f"""\
format: 1
faults:
  - instance_id: F-DEV-DRIFT.0001
    device_id: {DEVICE}
    type_id: rtd_pt100
    mode_id: excess_drift
    onset_s: 172800
    params: {{ drift_rate_per_day: 0.5 }}
  - instance_id: F-DEV-STUCK.0001
    device_id: {DEVICE}
    type_id: rtd_pt100
    mode_id: held_at_rail
    onset_s: 432000
    clear_s: 518400
    params: {{ stuck_value: 850.0 }}
"""


def _catalog(root: Path) -> SensorCatalog:
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True, exist_ok=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(ENTRY, encoding="utf-8")
    return load_sensor_catalog(sensors)


def _schedule(root: Path, catalog: SensorCatalog, text: str = SCHEDULE) -> SensorFaultSchedule:
    path = root / "schedule.yaml"
    path.write_text(text, encoding="utf-8")
    return load_fault_schedule(path, catalog)


def _sample(at_s: float, clean: float = 20.0) -> ChannelSample:
    return ChannelSample(at_s=at_s, level=clean, clean_value=clean, unit="Cel", noise=0.0)


def _observed(value: float | None, at_s: float = 120.0, **answer: Any) -> ObservedSample:
    return ObservedSample(at_s=at_s, observed_value=value, unit="Cel", clean_value=20.0, **answer)


def _reading(observed: ObservedSample, seq: int = 0, **extra: Any) -> dict[str, Any]:
    return reading_record(
        observed, device_id="dev-a", channel_id="value", uns_path=UNS, seq=seq, **extra
    )


def _truth(observed: ObservedSample, **arguments: Any) -> dict[str, Any]:
    return ground_truth_record(observed, device_id="dev-a", channel_id="value", **arguments)


@pytest.fixture(scope="module")
def validator() -> Any:
    schema = json.loads((REPO_ROOT / "schemas" / READING_SCHEMA).read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


# The reading.


def test_a_reading_holds_what_the_device_reported_and_validates_against_the_schema(validator):
    record = _reading(_observed(20.25, fault_tags=("drift:a_drift",)), seq=7)

    validator.validate(record)
    assert record == {
        "device_id": "dev-a",
        "channel_id": "value",
        "uns_path": UNS,
        "observed_value": 20.25,
        "unit": "Cel",
        "quality": "good",
        "device_ts": 120.0,
        "seq": 7,
    }


def test_a_reading_names_its_edge_node_only_when_it_reports_through_one(validator):
    record = _reading(_observed(20.25), edge_node_id=NODE)

    validator.validate(record)
    assert record["edge_node_id"] == NODE
    assert "edge_node_id" not in _reading(_observed(20.25))


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_a_value_that_is_not_finite_is_published_as_null_and_never_as_good(validator, value):
    record = _reading(_observed(value))

    validator.validate(record)
    assert record["observed_value"] is None
    assert record["quality"] == "bad"
    # The record is JSON as it stands, which a not-a-number is not.
    json.dumps(record, allow_nan=False)


def test_the_schema_refuses_a_null_value_marked_good(validator):
    record = _reading(_observed(math.nan))
    record["quality"] = "good"

    with pytest.raises(jsonschema.ValidationError):
        validator.validate(record)


def test_a_sample_the_device_did_not_report_makes_no_reading():
    with pytest.raises(ValueError, match=r"dev-a\.value reported nothing at 120 s"):
        _reading(_observed(None))


@pytest.mark.parametrize("seq", [-1, True, 1.5, "3", None])
def test_a_reading_refuses_a_seq_that_is_not_a_count_from_zero(seq):
    with pytest.raises(ValueError, match="it counts from 0"):
        _reading(_observed(20.0), seq=cast(Any, seq))


def test_a_reading_holds_no_field_of_the_answer_key():
    observed = _observed(
        31.5, fault_tags=("drift:a_drift",), fault_instance_ids=("F-DEV-DRIFT.0001",)
    )

    record = _reading(observed)

    assert set(record).isdisjoint(ANSWER_KEY_FIELDS)
    assert label_leaks(record, labels=["F-DEV-DRIFT.0001", "F-DEV-DRIFT"]) == ()
    assert 20.0 not in record.values()


# The answer key of one sample.


def test_the_answer_key_of_a_published_sample_joins_its_reading_by_seq():
    observed = _observed(
        31.5, fault_tags=("drift:a_drift",), fault_instance_ids=("F-DEV-DRIFT.0001",)
    )

    reading = _reading(observed, seq=4)
    truth = _truth(observed, seq=4)

    assert truth == {
        "device_id": "dev-a",
        "channel_id": "value",
        "device_ts": 120.0,
        "seq": 4,
        "disposition": "published",
        "clean_value": 20.0,
        "fault_tags": ["drift:a_drift"],
        "fault_instance_ids": ["F-DEV-DRIFT.0001"],
    }
    shared = set(reading) & set(truth)
    assert shared == {"device_id", "channel_id", "device_ts", "seq"}
    assert all(reading[key] == truth[key] for key in shared)


def test_the_answer_key_of_a_sample_the_deadband_held_back_has_no_seq():
    truth = _truth(_observed(20.1), disposition=Disposition.DEADBANDED)

    assert truth["seq"] is None
    assert truth["disposition"] == "deadbanded"
    assert truth["clean_value"] == 20.0


def test_the_answer_key_of_a_dropped_sample_still_holds_its_clean_value_and_its_fault():
    observed = _observed(
        None, fault_tags=("dropout:a_dropout",), fault_instance_ids=("F-DEV-DROP.0001",)
    )

    truth = _truth(observed, disposition="dropped")

    assert truth["disposition"] == "dropped"
    assert truth["seq"] is None
    assert truth["clean_value"] == 20.0
    assert truth["fault_instance_ids"] == ["F-DEV-DROP.0001"]


def test_an_answer_key_record_is_json_as_it_stands():
    truth = _truth(_observed(20.0, fault_tags=("drift:a_drift",)), seq=0)

    assert json.loads(json.dumps(truth, allow_nan=False)) == truth


@pytest.mark.parametrize(
    ("value", "arguments", "message"),
    [
        (20.0, {}, "a sample that was published or not sent has the seq of its reading"),
        (20.0, {"disposition": "unsent"}, "published or not sent has the seq of its reading"),
        (20.0, {"disposition": "deadbanded", "seq": 3}, "and no other has one"),
        (None, {"disposition": "dropped", "seq": 3}, "and no other has one"),
        (None, {"seq": 3}, "a dropped sample is the one with no reported value"),
        (None, {"disposition": "deadbanded"}, "a dropped sample is the one with no reported"),
        (20.0, {"disposition": "dropped"}, "a dropped sample is the one with no reported"),
    ],
)
def test_an_answer_key_record_refuses_a_disposition_its_sample_contradicts(
    value, arguments, message
):
    with pytest.raises(ValueError, match=message):
        _truth(_observed(value), **arguments)


def test_an_answer_key_record_refuses_a_disposition_that_is_not_one_of_the_four():
    with pytest.raises(ValueError, match="lost"):
        _truth(_observed(20.0), disposition=cast(Any, "lost"), seq=0)


def test_a_sample_a_node_did_not_send_keeps_its_seq_in_the_answer_key():
    truth = _truth(_observed(20.0), disposition="unsent", seq=7)

    # The device numbered the reading, so a listener sees the loss as a gap
    # in `seq`, and the key says which sample the gap is.
    assert (truth["disposition"], truth["seq"], truth["clean_value"]) == ("unsent", 7, 20.0)
    with pytest.raises(ValueError, match="a dropped sample is the one with no reported value"):
        _truth(_observed(None), disposition="unsent", seq=7)


def test_every_generated_sample_has_an_answer_key_and_only_a_published_one_has_a_reading(
    tmp_path, validator
):
    entry = _catalog(tmp_path).entry("test_type")
    faults = [
        FaultInstance("F-DEV-DROP.0001", "a_dropout", 20 * MINUTE, clear_s=30 * MINUTE),
        FaultInstance("F-DEV-DRIFT.0001", "a_drift", 40 * MINUTE),
    ]
    # A sawtooth of 0.3 a step, so a band of 0.5 holds some samples back.
    samples = [_sample(index * MINUTE, 20.0 + 0.3 * (index % 5)) for index in range(60)]
    series = FaultInjector(entry, "value", faults).series(samples)
    filter_ = DeadbandFilter(DeadbandPolicy(DeadbandKind.ABSOLUTE, 0.5, 600.0))

    readings: list[dict[str, Any]] = []
    truth: list[dict[str, Any]] = []
    for observed in series:
        if observed.observed_value is None:
            truth.append(_truth(observed, disposition=Disposition.DROPPED))
        elif filter_.offer(observed.at_s, observed.observed_value).published:
            truth.append(_truth(observed, seq=len(readings)))
            readings.append(_reading(observed, seq=len(readings)))
        else:
            truth.append(_truth(observed, disposition=Disposition.DEADBANDED))

    by_disposition = {
        disposition.value: [record for record in truth if record["disposition"] == disposition]
        for disposition in Disposition
    }
    assert len(truth) == len(samples)
    assert [record["device_ts"] for record in truth] == [sample.at_s for sample in samples]
    assert len(by_disposition["dropped"]) == 10
    assert len(by_disposition["deadbanded"]) == filter_.counters.deadbanded > 0
    assert len(by_disposition["published"]) == filter_.counters.published == len(readings) > 0
    assert filter_.counters.balanced
    for record in readings:
        validator.validate(record)
    joined = {record["seq"]: record for record in by_disposition["published"]}
    assert sorted(joined) == [record["seq"] for record in readings]
    assert all(joined[record["seq"]]["device_ts"] == record["device_ts"] for record in readings)
    assert label_leaks(readings, labels=["F-DEV-DROP", "F-DEV-DRIFT"]) == ()


# The leakage check.


def test_a_field_named_as_the_answer_key_is_named_is_a_leak_at_any_depth():
    document = {"rows": [{"value": 1.0}, {"value": 2.0, "meta": {"clean_value": 2.0}}]}

    assert label_leaks(document) == ("field clean_value at $.rows[1].meta.clean_value",)


@pytest.mark.parametrize("field", ANSWER_KEY_FIELDS)
def test_each_answer_key_field_name_is_a_leak(field):
    assert label_leaks({field: None}) == (f"field {field} at $.{field}",)


def test_a_label_is_a_leak_in_a_value_in_a_key_in_bytes_and_inside_a_longer_string():
    document = {
        "topic": "spBv1.0/g/DDATA/n/F-DEV-DRIFT.0001",
        "tags": ("quiet", "F-DEV-STUCK.0002"),
        "F-DEV-STUCK.0002": 1,
        "body": b'{"note": "F-DEV-DRIFT.0001"}',
    }

    assert label_leaks(document, labels=["F-DEV-DRIFT.0001", "F-DEV-STUCK.0002"]) == (
        "label F-DEV-STUCK.0002 at $.F-DEV-STUCK.0002",
        "label F-DEV-DRIFT.0001 at $.body",
        "label F-DEV-STUCK.0002 at $.tags[1]",
        "label F-DEV-DRIFT.0001 at $.topic",
    )


def test_a_dataclass_is_read_field_by_field():
    observed = _observed(20.0, fault_instance_ids=("F-DEV-DRIFT.0001",))

    assert label_leaks([observed], labels=["F-DEV-DRIFT.0001"]) == (
        "field clean_value at $[0].clean_value",
        "field fault_instance_ids at $[0].fault_instance_ids",
        "label F-DEV-DRIFT.0001 at $[0].fault_instance_ids[0]",
        "field fault_tags at $[0].fault_tags",
    )


def test_a_clean_document_has_no_leak_and_an_empty_label_matches_nothing():
    document = {"value": 20.0, "unit": "Cel", "notes": ["", "steady"], "count": 3, "ok": True}

    assert label_leaks(document, labels=["", "F-DEV-DRIFT.0001"]) == ()
    assert label_leaks(None) == ()
    assert label_leaks("F-DEV-DRIFT.0001") == ()


def test_the_labels_of_a_schedule_are_its_instance_ids_and_its_class_ids(tmp_path):
    schedule = _schedule(tmp_path, _catalog(tmp_path))

    assert schedule_labels(schedule) == (
        "F-DEV-DRIFT",
        "F-DEV-DRIFT.0001",
        "F-DEV-DROP",
        "F-DEV-DROP.0001",
        "F-DEV-STUCK",
        "F-DEV-STUCK.0001",
    )
    assert schedule_labels(SensorFaultSchedule()) == ()


def _faulted_rtd(root: Path) -> tuple[SensorFaultSchedule, tuple[ObservedSample, ...]]:
    """Ten days of one shipped `rtd_pt100` in still air at 18 C, with a drift and a held value."""
    catalog = load_sensor_catalog(SHIPPED)
    schedule = _schedule(root, catalog, SHIPPED_SCHEDULE)
    rtd = catalog.entry("rtd_pt100")
    channel = bind_channel(rtd, "temperature")
    samples = channel.series(
        [SampleContext(at_s=index * HOUR, environment=18.0) for index in range(240)],
        generator_for(noise_stream(channel.channel, DEVICE), base_seed=3),
        generator_for(drift_stream(channel.channel, DEVICE), base_seed=3),
    )
    injector = FaultInjector(rtd, "temperature", schedule.for_device(DEVICE))
    return schedule, injector.series(list(samples))


def test_no_label_leakage(tmp_path):
    schedule, series = _faulted_rtd(tmp_path)
    labels = schedule_labels(schedule)
    clock = SimClock(tick_hz=1_000)
    edge = EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=clock,
        node_metrics=(MetricSpec(name="sf_dropped_records", datatype=DataType.UInt64, unit="1"),),
        devices={DEVICE: (MetricSpec(name="temperature_c", datatype=DataType.Double, unit="Cel"),)},
        epoch_ms=EPOCH_MS,
    )
    edge.connect()
    messages = [edge.node_birth(), edge.device_birth(DEVICE)]
    readings = []
    for seq, observed in enumerate(series):
        clock.advance_to(SimInstant(int(observed.at_s * 1_000)))
        reading = reading_record(
            observed,
            device_id=DEVICE,
            channel_id="temperature",
            uns_path=UNS,
            seq=seq,
            edge_node_id=NODE,
        )
        readings.append(reading)
        messages.append(edge.device_data(DEVICE, {"temperature_c": reading["observed_value"]}))
    mirrors = [record for message in messages for record in edge.mirror_records(message)]

    # The run holds both faults, and the device reports what they did to it.
    assert labels == ("F-DEV-DRIFT", "F-DEV-DRIFT.0001", "F-DEV-STUCK", "F-DEV-STUCK.0001")
    assert {tag for observed in series for tag in observed.fault_tags} == {
        "drift:excess_drift",
        "stuck_at:held_at_rail",
    }
    assert 850.0 in [reading["observed_value"] for reading in readings]
    # The device's birth is mirrored as well as each of its readings.
    assert len(mirrors) == len(readings) + 1
    assert {record.topic for record in mirrors} == {UNS}

    # Nothing a detector reads holds the answer key.
    assert label_leaks(readings, labels=labels) == ()
    assert label_leaks(messages, labels=labels) == ()
    assert label_leaks(mirrors, labels=labels) == ()

    # The same check finds it in each place it is kept.
    truth = [
        ground_truth_record(observed, device_id=DEVICE, channel_id="temperature", seq=seq)
        for seq, observed in enumerate(series)
    ]
    leaks = label_leaks(truth, labels=labels)
    assert "field clean_value at $[0].clean_value" in leaks
    assert "label F-DEV-DRIFT.0001 at $[48].fault_instance_ids[0]" in leaks
    assert "label F-DEV-STUCK.0001 at $[120].fault_instance_ids[1]" in leaks
    assert label_leaks(series, labels=labels)
    assert label_leaks(json.loads(schedule.to_json()), labels=labels)
    answer_key = schedule.ground_truth(
        load_sensor_catalog(SHIPPED), levels={(DEVICE, "temperature"): 18.0}
    )
    assert label_leaks([record.as_record() for record in answer_key], labels=labels)


# The fault files of a run directory.


def test_the_fault_files_of_a_run_are_the_schedule_artifact_and_one_line_per_fault(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)
    run = tmp_path / "runs" / "run_0001"

    files = write_fault_run_files(run, schedule, catalog, levels=LEVELS)

    assert files == FaultRunFiles(
        schedule_path=run / FAULT_SCHEDULE_FILE,
        schedule_sha256=schedule.digest(),
        ground_truth_path=run / FAULT_GROUND_TRUTH_FILE,
        ground_truth_sha256=hashlib.sha256(files.ground_truth_path.read_bytes()).hexdigest(),
        faults=3,
    )
    assert FAULT_SCHEDULE_FILE == "fault_schedule.json"
    assert FAULT_GROUND_TRUTH_FILE == "ground_truth/faults.jsonl"
    assert files.schedule_path.read_bytes() == schedule.to_json().encode("utf-8")
    assert hashlib.sha256(files.schedule_path.read_bytes()).hexdigest() == schedule.digest()
    lines = files.ground_truth_path.read_bytes().decode("utf-8").splitlines(keepends=True)
    expected = [record.as_record() for record in schedule.ground_truth(catalog, levels=LEVELS)]
    assert [json.loads(line) for line in lines] == expected
    assert all(line.endswith("\n") and "\r" not in line for line in lines)
    assert all(
        line == json.dumps(json.loads(line), sort_keys=True, separators=(",", ":")) + "\n"
        for line in lines
    )


def test_the_written_schedule_loads_back_as_the_schedule_it_was(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)

    files = write_fault_run_files(tmp_path / "run", schedule, catalog, levels=LEVELS)

    restored = load_fault_schedule(files.schedule_path, catalog)
    assert restored == schedule
    assert restored.digest() == files.schedule_sha256


def test_the_scoring_harness_reads_the_answer_key_back_in_the_order_of_the_schedule(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)
    run = tmp_path / "run"
    write_fault_run_files(run, schedule, catalog, levels=LEVELS)

    records = read_fault_ground_truth(run)

    assert [record["instance_id"] for record in records] == [
        "F-DEV-DROP.0001",
        "F-DEV-STUCK.0001",
        "F-DEV-DRIFT.0001",
    ]
    assert records == tuple(
        record.as_record() for record in schedule.ground_truth(catalog, levels=LEVELS)
    )
    assert records[2]["detectable_from_sim_ts"] > records[2]["inject_sim_ts"]


def test_two_runs_of_one_schedule_write_the_same_bytes(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)

    first = write_fault_run_files(tmp_path / "a", schedule, catalog, levels=LEVELS)
    second = write_fault_run_files(tmp_path / "b", schedule, catalog, levels=LEVELS)

    assert first.schedule_sha256 == second.schedule_sha256
    assert first.ground_truth_sha256 == second.ground_truth_sha256
    assert first.ground_truth_path.read_bytes() == second.ground_truth_path.read_bytes()


def test_a_run_with_no_fault_writes_an_empty_answer_key(tmp_path):
    catalog = _catalog(tmp_path)
    run = tmp_path / "run"

    files = write_fault_run_files(run, SensorFaultSchedule(), catalog)

    assert files.faults == 0
    assert files.ground_truth_path.read_bytes() == b""
    assert files.ground_truth_sha256 == hashlib.sha256(b"").hexdigest()
    assert read_fault_ground_truth(run) == ()
    assert load_fault_schedule(files.schedule_path, catalog) == SensorFaultSchedule()


@pytest.mark.parametrize("present", [FAULT_SCHEDULE_FILE, FAULT_GROUND_TRUTH_FILE])
def test_a_run_directory_is_written_once(tmp_path, present):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)
    run = tmp_path / "run"
    kept = run / present
    kept.parent.mkdir(parents=True)
    kept.write_text("kept\n", encoding="utf-8")

    with pytest.raises(FileExistsError, match="a run directory is written once"):
        write_fault_run_files(run, schedule, catalog, levels=LEVELS)

    assert kept.read_text(encoding="utf-8") == "kept\n"
    assert sorted(path.name for path in run.rglob("*") if path.is_file()) == [kept.name]


def test_a_schedule_with_no_answer_key_leaves_the_run_directory_as_it_was(tmp_path):
    catalog = _catalog(tmp_path)
    schedule = _schedule(tmp_path, catalog)
    run = tmp_path / "run"

    # The held value of dev-b is measured against a level, and none is given.
    with pytest.raises(FaultTransformError):
        write_fault_run_files(run, schedule, catalog)

    assert not run.exists()


def test_reading_the_answer_key_refuses_a_line_that_is_not_a_record(tmp_path):
    path = tmp_path / FAULT_GROUND_TRUTH_FILE
    path.parent.mkdir(parents=True)
    path.write_text('{"instance_id": "F-DEV-DRIFT.0001"}\n\n[1, 2]\n', encoding="utf-8")

    with pytest.raises(ValueError, match="line 3 is not a record"):
        read_fault_ground_truth(tmp_path)
