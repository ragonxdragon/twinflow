"""Three published event payloads, held against the records a day makes.

`schemas/iot/device_boot/v1.json`, `schemas/iot/fault_injected/v1.json`,
and `schemas/fleet/fault_detected/v1.json` publish the key fields
docs/design/iot-fleet.md 4.3 and 4.6 list for `iot.device.boot.v1`,
`iot.fault.injected.v1`, and `fleet.fault.detected.v1`. The schemas are
hand-written: `tools/gen_schemas.py` generates only the subjects that have
a model, and the records here are made by three functions of
`twinflow.sensors`.

So this file holds two things. Each schema refuses what a consumer leans
on it to refuse. And every record one day of a scheduled fleet makes, of
each of the three kinds, is one its schema takes: the boots of two edge
nodes, the answer key of a sensor fault and five node faults, and the
alarms a listener raises on the arrivals and the boots.

`twinflow.fleet` is the other side of two of the payloads. Its three
rules over boot events make a detected-fault record each, and its scoring
models read an injected fault and a detected fault from a payload. The
last part of this file holds the records of the rules to the schema, and
scores the day through the payloads alone.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from twinflow.fleet import (
    CRASH_LOOP_MODE_ID,
    CrashLoopDetector,
    DetectedFault,
    DeviceBooted,
    DuplicateClientDetector,
    HeapExhaustionDetector,
    InjectedFault,
    MttdAccountant,
    MttdConfig,
)
from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    CRASHLOOP_FAULT_ID,
    BootRecord,
    CarriedMessage,
    DevicePlacement,
    FaultGroundTruth,
    ListenerLimits,
    NodeListener,
    ResetReason,
    SampleContext,
    ScheduledFleet,
    SensorCatalog,
    SensorFaultSchedule,
    load_fault_schedule,
    load_sensor_catalog,
    node_mode_compatibility,
    scheduled_fleet,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = REPO_ROOT / "schemas"
BOOT, INJECTED, DETECTED = "iot/device_boot", "iot/fault_injected", "fleet/fault_detected"
SUBJECTS = (BOOT, INJECTED, DETECTED)

HOUR = 3600.0
QUARTER = 900.0
DAY = 24 * HOUR
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODES = ("line-01", "line-02")
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
#: Two vibration sensors below each node, and a temperature sensor below the first.
PLACEMENTS = (
    *(
        DevicePlacement(f"m{motor:02d}-vib", "vibration_velocity_iso", NODES[(motor - 1) // 2])
        for motor in range(1, 5)
    ),
    DevicePlacement("m01-temp", "rtd_pt100", NODES[0]),
)
DEVICES = {placement.device_id: placement.type_id for placement in PLACEMENTS}

SCHEDULE = """\
format: 1
faults:
  - instance_id: F-DEV-DRIFT.0001
    device_id: m01-temp
    type_id: rtd_pt100
    mode_id: excess_drift
    onset_s: 3600
    params: { drift_rate_per_day: 0.5 }
node_faults:
  - instance_id: F-NET-REORDER.0001
    edge_node_id: line-01
    mode_id: out_of_order_delivery
    onset_s: 7200
    clear_s: 18000
    params: { reorder_p: 0.4, max_displacement: 2 }
  - instance_id: F-NET-LATENCY.0001
    edge_node_id: line-01
    mode_id: uplink_latency_inflation
    onset_s: 21600
    clear_s: 32400
    params: { median_multiplier: 4.0, sigma_log_delta: 0.3 }
  - instance_id: F-DEV-CLOCKDRIFT.0001
    edge_node_id: line-01
    mode_id: clock_step
    onset_s: 43200
    clear_s: 46800
    params: { jump_s: 45 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 21600
    clear_s: 43200
    params: { mean_up_s: 3600, mean_down_s: 1800 }
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-02
    mode_id: heap_leak
    onset_s: 57600
    clear_s: 61200
    params:
      crash_period_s: 100
      boot_time_s: 20
      jitter_s: 10
      free_heap_min_bytes: 40000
      heap_drop_bytes: 400
      heap_jitter_bytes: 2000
"""


# The published files.


def schema(subject: str) -> dict:
    return json.loads((SCHEMAS_DIR / subject / "v1.json").read_text(encoding="utf-8"))


def registry() -> dict:
    return yaml.safe_load((SCHEMAS_DIR / "registry.yaml").read_text(encoding="utf-8"))


def validate(subject: str, instance: dict) -> None:
    jsonschema.validate(instance=instance, schema=schema(subject))


def refused(subject: str, instance: dict) -> bool:
    try:
        validate(subject, instance)
    except jsonschema.ValidationError:
        return True
    return False


def boot(**overrides: Any) -> dict:
    base = {
        "device_id": "line-02",
        "reset_reason": "panic",
        "uptime_before_reset_s": 81.5,
        "boot_count": 7,
        "crash_loop_count": 1,
        "brownout_count": 0,
        "free_heap_min_bytes": 38_400,
        "firmware_version": "1.4.0",
        "firmware_hash": "f0" * 32,
        "ota_slot": "a",
        "ota_pending_verify": False,
    }
    base.update(overrides)
    return base


def injected(**overrides: Any) -> dict:
    base = {
        "fault_id": "F-DEV-DRIFT",
        "instance_id": "F-DEV-DRIFT.0001",
        "device_id": "m01-temp",
        "channel_id": "temperature",
        "mode_id": "excess_drift",
        "catalog_id": "F-DEV-DRIFT",
        "params": {"drift_rate_per_day": 0.5},
        "inject_sim_ts": 3600.0,
        "detectable_from_sim_ts": 185_040.0,
    }
    base.update(overrides)
    return base


def detected(**overrides: Any) -> dict:
    base = {
        "detector_id": "uptime_monitor",
        "device_id": "line-02",
        "channel_id": None,
        "mode_id_guess": "crash_loop",
        "evidence_window": {"start_sim_ts": 57_700.0, "end_sim_ts": 57_700.0},
        "detect_sim_ts": 57_700.0,
        "confidence": None,
    }
    base.update(overrides)
    return base


EXAMPLES = {BOOT: boot, INJECTED: injected, DETECTED: detected}
#: The key fields 4.3 and 4.6 list for each event, in the order of the design.
KEY_FIELDS = {
    BOOT: (
        "device_id",
        "reset_reason",
        "uptime_before_reset_s",
        "boot_count",
        "crash_loop_count",
        "brownout_count",
        "free_heap_min_bytes",
        "firmware_version",
        "firmware_hash",
        "ota_slot",
        "ota_pending_verify",
    ),
    INJECTED: (
        "fault_id",
        "instance_id",
        "device_id",
        "channel_id",
        "mode_id",
        "catalog_id",
        "params",
        "inject_sim_ts",
        "detectable_from_sim_ts",
    ),
    DETECTED: (
        "detector_id",
        "device_id",
        "channel_id",
        "mode_id_guess",
        "evidence_window",
        "detect_sim_ts",
        "confidence",
    ),
}
DESIGN_NAMES = {
    BOOT: "iot.device.boot.v1",
    INJECTED: "iot.fault.injected.v1",
    DETECTED: "fleet.fault.detected.v1",
}


def _design_row(name: str) -> list[str]:
    """The key fields the fleet design lists for one event, as its table writes them."""
    design = (REPO_ROOT / "docs" / "design" / "iot-fleet.md").read_text(encoding="utf-8")
    line = next(line for line in design.splitlines() if line.startswith(f"| `{name}`"))
    cell = line.split("|")[2]
    return [part.split("`")[1] for part in cell.split(", ") if "`" in part]


@pytest.mark.parametrize("subject", SUBJECTS)
def test_the_registry_declares_the_subject_at_the_tag_of_its_phase(subject):
    entry = registry()["subjects"][subject]
    version = entry["versions"][0]

    assert entry["owner"] == "twinflow-sensors"
    assert (version["file"], version["status"]) == (f"{subject}/v1.json", "current")
    # P3 is v0.4.0 in roadmap.yaml, and WP-P3-04 builds the three makers.
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    package = next(wp for wp in roadmap["work_packages"] if wp["id"] == "WP-P3-04")
    assert version["since"] == package["release"].lstrip("v")
    assert schema(subject)["x-twinflow-since"] == version["since"]


@pytest.mark.parametrize("subject", SUBJECTS)
def test_the_schema_is_of_the_dialect_and_names_itself_and_is_valid(subject):
    document = schema(subject)

    assert document["$schema"] == registry()["dialect"]
    assert document["$id"] == f"twinflow:schemas/{subject}/v1.json"
    assert document["x-twinflow-pii"] is False
    jsonschema.validators.validator_for(document).check_schema(document)


@pytest.mark.parametrize("subject", SUBJECTS)
def test_the_fields_are_the_key_fields_the_design_lists_and_every_one_is_required(subject):
    document = schema(subject)

    assert _design_row(DESIGN_NAMES[subject]) == list(KEY_FIELDS[subject])
    assert tuple(document["properties"]) == KEY_FIELDS[subject]
    assert tuple(document["required"]) == KEY_FIELDS[subject]
    assert DESIGN_NAMES[subject] in document["description"]
    validate(subject, EXAMPLES[subject]())
    for field in KEY_FIELDS[subject]:
        left = {key: value for key, value in EXAMPLES[subject]().items() if key != field}
        assert refused(subject, left), field


@pytest.mark.parametrize("subject", SUBJECTS)
def test_an_unknown_field_is_refused(subject):
    assert refused(subject, {**EXAMPLES[subject](), "clear_sim_ts": 7200.0})


@pytest.mark.parametrize("subject", SUBJECTS)
def test_every_time_is_declared_in_seconds(subject):
    properties = schema(subject)["properties"]
    names = {
        BOOT: ("uptime_before_reset_s",),
        INJECTED: ("inject_sim_ts", "detectable_from_sim_ts"),
        DETECTED: ("detect_sim_ts",),
    }[subject]
    times = [properties[name] for name in names]
    if subject == DETECTED:
        times.extend(properties["evidence_window"]["properties"].values())

    assert [one["x-twinflow-unit"] for one in times] == ["s"] * len(times)


# What the boot schema refuses.


def test_a_boot_takes_each_reset_reason_of_the_list_and_the_list_may_grow():
    reasons = schema(BOOT)["properties"]["reset_reason"]

    assert reasons["enum"] == [str(reason) for reason in ResetReason]
    assert reasons["x-twinflow-open-enum"] is True
    for reason in ResetReason:
        validate(BOOT, boot(reset_reason=str(reason)))
    assert refused(BOOT, boot(reset_reason="watchdog"))


def test_a_figure_a_device_does_not_report_is_null_and_never_left_out():
    validate(
        BOOT,
        boot(
            uptime_before_reset_s=None,
            free_heap_min_bytes=None,
            firmware_version=None,
            firmware_hash=None,
            ota_slot=None,
            ota_pending_verify=None,
        ),
    )
    for field in ("device_id", "reset_reason", "boot_count", "crash_loop_count", "brownout_count"):
        assert refused(BOOT, boot(**{field: None})), field


@pytest.mark.parametrize(
    "field,bad",
    [
        ("device_id", ""),
        ("uptime_before_reset_s", -0.5),
        ("boot_count", -1),
        ("boot_count", 2.5),
        ("crash_loop_count", -1),
        ("brownout_count", -1),
        ("free_heap_min_bytes", -1),
        ("free_heap_min_bytes", 38_400.5),
        ("firmware_version", ""),
        ("firmware_hash", "f0" * 31),
        ("firmware_hash", "F0" * 32),
        ("ota_slot", "c"),
        ("ota_pending_verify", "true"),
    ],
)
def test_a_boot_with_a_figure_out_of_range_is_refused(field, bad):
    assert refused(BOOT, boot(**{field: bad}))


# What the injected-fault schema refuses.


def test_a_fault_of_an_edge_node_has_no_channel_and_a_fault_may_never_show():
    validate(
        INJECTED,
        injected(
            fault_id="F-DEV-DROP",
            instance_id="F-DEV-DROP.0001",
            device_id="line-02",
            channel_id=None,
            mode_id="link_flap",
            catalog_id="F-DEV-DROP",
            params={"mean_up_s": 3600, "mean_down_s": 1800},
            detectable_from_sim_ts=None,
        ),
    )


@pytest.mark.parametrize(
    "field,bad",
    [
        ("fault_id", "DEV-DRIFT"),
        ("fault_id", "F-DEV"),
        ("fault_id", "f-dev-drift"),
        ("instance_id", "F-DEV-DRIFT"),
        ("instance_id", "F-DEV-DRIFT.001"),
        ("catalog_id", "drift"),
        ("device_id", ""),
        ("channel_id", ""),
        ("mode_id", ""),
        ("params", [("drift_rate_per_day", 0.5)]),
        ("params", {"levels": [1.0, 2.0]}),
        ("params", {"": 0.5}),
        ("inject_sim_ts", None),
        ("inject_sim_ts", -1.0),
        ("detectable_from_sim_ts", -1.0),
        ("detectable_from_sim_ts", "never"),
    ],
)
def test_an_injected_fault_with_a_field_out_of_form_is_refused(field, bad):
    assert refused(INJECTED, injected(**{field: bad}))


# What the detected-fault schema refuses.


def test_a_detection_may_name_a_channel_and_give_a_confidence():
    validate(DETECTED, detected(channel_id="temperature", confidence=0.8))
    validate(DETECTED, detected(confidence=1))


@pytest.mark.parametrize(
    "field,bad",
    [
        ("detector_id", ""),
        ("device_id", ""),
        ("channel_id", ""),
        ("mode_id_guess", ""),
        ("mode_id_guess", None),
        ("detect_sim_ts", None),
        ("detect_sim_ts", -1.0),
        ("confidence", 0),
        ("confidence", 1.5),
        ("evidence_window", None),
        ("evidence_window", {"start_sim_ts": 10.0}),
        ("evidence_window", {"start_sim_ts": 10.0, "end_sim_ts": None}),
        ("evidence_window", {"start_sim_ts": -1.0, "end_sim_ts": 10.0}),
        ("evidence_window", {"start_sim_ts": 10.0, "end_sim_ts": 20.0, "points": 30}),
    ],
)
def test_a_detection_with_a_field_out_of_form_is_refused(field, bad):
    assert refused(DETECTED, detected(**{field: bad}))


def test_a_detection_has_no_field_of_the_answer_key():
    properties = set(schema(DETECTED)["properties"])

    assert not {"instance_id", "fault_id", "mode_id", "inject_sim_ts"} & properties


# One day of a fleet, and the records it makes.


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=SEED)


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


@pytest.fixture(scope="module")
def schedule(catalog, tmp_path_factory) -> SensorFaultSchedule:
    path = tmp_path_factory.mktemp("schedule") / "every_kind.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    return load_fault_schedule(path, catalog, devices=DEVICES, edge_nodes=NODES)


def _day(
    catalog: SensorCatalog, schedule: SensorFaultSchedule
) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    """A day of the fleet, a sample each quarter hour, and its arrivals in order of arrival."""
    run = SimClock(tick_hz=1_000)
    fleet = scheduled_fleet(
        catalog,
        GROUP,
        PLACEMENTS,
        _streams,
        clock=run,
        schedule=schedule,
        until_s=DAY,
        resync_interval_s=HOUR,
        epoch_ms=EPOCH_MS,
    )

    def advance(at_s: float) -> None:
        instant = SimInstant(int(at_s * 1_000))
        if instant > run.now():
            run.advance_to(instant)

    heard = list(fleet.start())
    for step in range(1, 97):
        at_s = step * QUARTER
        while (change_s := fleet.next_change_s) is not None and change_s <= at_s:
            advance(change_s)
            heard.extend(fleet.change())
        advance(at_s)
        for taken in fleet.sample(SampleContext(at_s=at_s, state="running", environment=18.0)):
            heard.extend(taken.carried)
        heard.extend(fleet.flush())
    return fleet, sorted(heard, key=lambda carried: carried.arrived_s)


@pytest.fixture(scope="module")
def day(catalog, schedule) -> tuple[ScheduledFleet, list[CarriedMessage]]:
    return _day(catalog, schedule)


def _boots(fleet: ScheduledFleet) -> list[BootRecord]:
    boots = [boot_ for node in fleet.nodes for boot_ in node.driver.boots]
    return sorted(boots, key=lambda boot_: (boot_.at_s, boot_.device_id))


def _truth(
    fleet: ScheduledFleet, catalog: SensorCatalog, schedule: SensorFaultSchedule
) -> list[FaultGroundTruth]:
    return [
        *schedule.ground_truth(catalog),
        *schedule.node_ground_truth(fleet.detectable_from()),
    ]


def _hear(fleet: ScheduledFleet, heard: list[CarriedMessage]) -> NodeListener:
    """A listener that has heard the arrivals and the boots of the day, in order of time.

    The limits are round figures and not fitted ones: this file holds the
    form of an alarm and not how well the monitors find the faults.
    """
    listener = NodeListener(
        ListenerLimits(
            reorder_window=30,
            reorder_rate=0.1,
            latency_window=30,
            latency_quantile=0.9,
            latency_limit_s=0.150,
            delta_lower_s=-1.0,
            delta_upper_s=1.0,
            gap_limit_s=1.5 * QUARTER,
            births_limit=2,
            uptime_limit_s=300.0,
        ),
        epoch_ms=EPOCH_MS,
    )
    events: list[tuple[float, int, Any]] = [(boot_.at_s, 0, boot_) for boot_ in _boots(fleet)]
    events.extend((carried.arrived_s, 1, carried) for carried in heard)
    events.extend((step * QUARTER, 2, None) for step in range(1, 97))
    for at_s, kind, event in sorted(events, key=lambda event: event[:2]):
        if kind == 0:
            listener.observe_boot(event, group_id=GROUP)
        elif kind == 1:
            listener.observe(at_s, event.message)
        else:
            listener.check(at_s)
    return listener


def test_every_boot_record_of_the_day_is_one_the_schema_takes(day):
    fleet, _ = day
    boots = _boots(fleet)

    for one in boots:
        validate(BOOT, one.record())
    # One boot a node at the start, and the boots of the crash loop, which
    # report a reason, an uptime, and a heap figure.
    reasons = {one.reset_reason for one in boots}
    assert reasons == {ResetReason.POWERON, ResetReason.PANIC}
    assert len(boots) > len(NODES)
    looped = [one for one in boots if one.reset_reason is ResetReason.PANIC]
    assert all(one.record()["free_heap_min_bytes"] is not None for one in looped)
    assert all(one.record()["uptime_before_reset_s"] is not None for one in looped)
    assert max(one.crash_loop_count for one in looped) == 1
    assert all(one.boot_count >= 1 for one in boots)


def test_a_boot_record_with_the_firmware_of_its_log_is_one_the_schema_takes(day):
    fleet, _ = day
    first = _boots(fleet)[0]

    record = {
        **first.record(),
        "firmware_version": "1.4.0",
        "firmware_hash": "f0" * 32,
        "ota_slot": "b",
    }

    validate(BOOT, record)


def test_every_injected_record_of_the_day_is_one_the_schema_takes(day, catalog, schedule):
    fleet, _ = day
    truth = _truth(fleet, catalog, schedule)

    for one in truth:
        validate(INJECTED, one.injected_record())
    # One sensor fault, which names its channel, and five node faults,
    # which name none, in order of onset and then of instance id.
    assert [(one.fault_id, one.channel_id) for one in truth] == [
        ("F-DEV-DRIFT", "temperature"),
        ("F-NET-REORDER", None),
        ("F-DEV-DROP", None),
        ("F-NET-LATENCY", None),
        ("F-DEV-CLOCKDRIFT", None),
        ("F-DEV-CRASHLOOP", None),
    ]
    assert all(one.catalog_id == one.fault_id for one in truth)
    assert all(one.instance_id.startswith(f"{one.fault_id}.") for one in truth)
    # The schema can not say that a fault shows no earlier than it starts.
    shown = [
        (one.inject_sim_ts, one.detectable_from_sim_ts)
        for one in truth
        if one.detectable_from_sim_ts is not None
    ]
    assert len(shown) == len(truth)
    assert all(shown_s >= injected_s for injected_s, shown_s in shown)


def test_the_answer_key_row_of_a_run_is_not_the_event(day, catalog, schedule):
    fleet, _ = day

    row = _truth(fleet, catalog, schedule)[0].as_record()

    # The row holds two fields more: the end of the fault and where the
    # instance came from.
    assert set(row) - set(KEY_FIELDS[INJECTED]) == {"clear_sim_ts", "schedule_source"}
    assert refused(INJECTED, row)


def test_every_detection_record_of_the_day_is_one_the_schema_takes(day):
    fleet, heard = day
    detections = _hear(fleet, heard).detections

    for one in detections:
        validate(DETECTED, one.record())
    # Five of the seven monitors of a node raise on this day, under limits
    # that are not fitted.
    assert {one.detector_id for one in detections} == {
        "births_per_hour_chart",
        "latency_percentile_monitor.p90",
        "message_gap_monitor",
        "timestamp_delta_chart",
        "uptime_monitor",
    }
    # The schema can not say that a window ends no earlier than it starts,
    # or that an alarm comes no earlier than its window ends.
    for one in detections:
        window = one.record()["evidence_window"]
        assert window["start_sim_ts"] <= window["end_sim_ts"] <= one.record()["detect_sim_ts"]
    assert {one.record()["confidence"] for one in detections} == {None}
    assert {one.record()["device_id"] for one in detections} <= set(NODES)


# The fleet side: the records of its rules, and scoring from the payloads.


def _event(boot_: BootRecord) -> DeviceBooted:
    """One boot record as the boot event the fleet reads.

    A node of the sensors package has no firmware and no OTA slot, and the
    event of the fleet needs all three, so the test gives one of each.
    """
    record = boot_.record()
    return DeviceBooted(
        sim_ts=boot_.at_s,
        producer_id=record["device_id"],
        seq=record["boot_count"],
        device_id=record["device_id"],
        reset_reason=record["reset_reason"],
        boot_count=record["boot_count"],
        crash_loop_count=record["crash_loop_count"],
        brownout_count=record["brownout_count"],
        firmware_version="0.0.0",
        firmware_hash="00" * 32,
        ota_slot="a",
        uptime_before_reset_s=record["uptime_before_reset_s"],
        free_heap_min_bytes=record["free_heap_min_bytes"],
    )


def _rule_records(fleet: ScheduledFleet) -> list[dict]:
    """The record of each signal the crash loop rule and the heap rule raise on the day."""
    crash_loops, heaps = CrashLoopDetector(), HeapExhaustionDetector()
    records = []
    for event in sorted((_event(one) for one in _boots(fleet)), key=lambda event: event.order):
        for detector in (crash_loops, heaps):
            signal = detector.observe(event)
            if signal is not None:
                records.append(signal.detected_record())
    return records


def test_the_record_of_each_rule_of_the_fleet_is_one_the_schema_takes(day):
    fleet, _ = day
    records = _rule_records(fleet)

    for record in records:
        validate(DETECTED, record)
    # The loop of the day is a leak: one crash loop signal, and the heap
    # rule raises twice.
    assert [(record["detector_id"], record["mode_id_guess"]) for record in records] == [
        ("crash_loop_rule", "crash_loop"),
        ("heap_exhaustion_rule", "heap_leak"),
        ("heap_exhaustion_rule", "heap_leak"),
    ]
    assert {record["device_id"] for record in records} == {"line-02"}
    for record in records:
        window = record["evidence_window"]
        assert window["start_sim_ts"] < window["end_sim_ts"] == record["detect_sim_ts"]


def test_the_record_of_the_duplicate_client_rule_is_one_the_schema_takes():
    sessions = DuplicateClientDetector(out_of_step=0)
    sessions.observe_boot(_event(BootRecord("line-01", 0.0, ResetReason.POWERON, None, 1, 0, 0)))
    sessions.observe_birth(1.0, "line-01", 0)

    signal = sessions.observe_birth(500.0, "line-01", 1)

    assert signal is not None
    validate(DETECTED, signal.detected_record())
    assert signal.detected_record()["detector_id"] == "duplicate_client_rule"


def test_the_day_is_scored_through_the_payloads_alone(day, catalog, schedule):
    fleet, heard = day
    truth = _truth(fleet, catalog, schedule)
    alarms = [(one.detector_id, one.record()) for one in _hear(fleet, heard).detections]
    alarms.extend((record["detector_id"], record) for record in _rule_records(fleet))

    faults = [
        InjectedFault.from_record(one.injected_record(), clear_sim_ts=one.clear_sim_ts)
        for one in truth
    ]
    detections = [
        DetectedFault.from_record(record, event_id=f"{detector_id}-{index:04d}")
        for index, (detector_id, record) in enumerate(alarms)
    ]
    outcomes = MttdAccountant().match(faults, detections)

    # Six alarms of the listener and three of the rules, on six faults.
    assert (len(faults), len(detections)) == (6, 9)
    assert {detection.confidence for detection in detections} == {1.0}
    found = sorted(
        (outcome.detected_event_id, outcome.injected_fault_id, round(outcome.latency_s or 0.0, 3))
        for outcome in outcomes
        if outcome.match_kind == "true_positive"
    )
    assert found == [
        ("heap_exhaustion_rule-0007", "F-DEV-CRASHLOOP.0001", 1224.193),
        ("latency_percentile_monitor.p90-0001", "F-NET-LATENCY.0001", 8100.049),
        ("message_gap_monitor-0000", "F-DEV-DROP.0001", 900.0),
    ]
    # A detection counts for a fault of the mode it guesses and of no other
    # here. The clock chart guesses another mode than the step, the reorder
    # monitor raises nothing, and no monitor of a node reads the drift.
    missed = sorted(
        outcome.injected_fault_id or "" for outcome in outcomes if outcome.match_kind == "miss"
    )
    assert missed == ["F-DEV-CLOCKDRIFT.0001", "F-DEV-DRIFT.0001", "F-NET-REORDER.0001"]
    # The crash loop rule, the births chart, and the uptime monitor guess
    # another mode than the leak, and the second gap alarm and the second
    # heap signal are repeats.
    false = sorted(
        (outcome.detected_event_id or "").rsplit("-", 1)[0]
        for outcome in outcomes
        if outcome.match_kind == "false_positive"
    )
    assert false == [
        "births_per_hour_chart",
        "crash_loop_rule",
        "heap_exhaustion_rule",
        "message_gap_monitor",
        "timestamp_delta_chart",
        "uptime_monitor",
    ]
    assert len(outcomes) == 12


def test_with_the_compatibility_rule_a_guess_counts_for_any_mode_of_its_class(
    day, catalog, schedule
):
    fleet, heard = day
    truth = _truth(fleet, catalog, schedule)
    alarms = [(one.detector_id, one.record()) for one in _hear(fleet, heard).detections]
    alarms.extend((record["detector_id"], record) for record in _rule_records(fleet))
    faults = [
        InjectedFault.from_record(one.injected_record(), clear_sim_ts=one.clear_sim_ts)
        for one in truth
    ]
    detections = [
        DetectedFault.from_record(record, event_id=f"{detector_id}-{index:04d}")
        for index, (detector_id, record) in enumerate(alarms)
    ]
    # The crash loop rule of the fleet names a loop and no defect behind it,
    # so its guess is given the class.
    rule = node_mode_compatibility({CRASH_LOOP_MODE_ID: CRASHLOOP_FAULT_ID})

    # Leakage is fatal here as it is by default, and none is raised.
    outcomes = MttdAccountant(compatible_modes=rule).match(faults, detections)

    found = sorted(
        (outcome.detected_event_id, outcome.injected_fault_id, round(outcome.latency_s or 0.0, 3))
        for outcome in outcomes
        if outcome.match_kind == "true_positive"
    )
    # The chart of the clock finds the step, and the uptime monitor finds
    # the leak 1,102.223 s before the heap rule names it.
    assert found == [
        ("latency_percentile_monitor.p90-0001", "F-NET-LATENCY.0001", 8100.049),
        ("message_gap_monitor-0000", "F-DEV-DROP.0001", 900.0),
        ("timestamp_delta_chart-0003", "F-DEV-CLOCKDRIFT.0001", 0.0),
        ("uptime_monitor-0004", "F-DEV-CRASHLOOP.0001", 121.97),
    ]
    missed = sorted(
        outcome.injected_fault_id or "" for outcome in outcomes if outcome.match_kind == "miss"
    )
    assert missed == ["F-DEV-DRIFT.0001", "F-NET-REORDER.0001"]
    # A fault takes one detection, so each of the five that are left is a
    # second alarm on a fault another detection has found.
    false = sorted(
        (outcome.detected_event_id or "").rsplit("-", 1)[0]
        for outcome in outcomes
        if outcome.match_kind == "false_positive"
    )
    assert false == [
        "births_per_hour_chart",
        "crash_loop_rule",
        "heap_exhaustion_rule",
        "heap_exhaustion_rule",
        "message_gap_monitor",
    ]
    assert len(outcomes) == 11


def test_with_repeats_marked_no_alarm_of_the_day_is_a_false_positive(day, catalog, schedule):
    fleet, heard = day
    truth = _truth(fleet, catalog, schedule)
    alarms = [(one.detector_id, one.record()) for one in _hear(fleet, heard).detections]
    alarms.extend((record["detector_id"], record) for record in _rule_records(fleet))
    faults = [
        InjectedFault.from_record(one.injected_record(), clear_sim_ts=one.clear_sim_ts)
        for one in truth
    ]
    detections = [
        DetectedFault.from_record(record, event_id=f"{detector_id}-{index:04d}")
        for index, (detector_id, record) in enumerate(alarms)
    ]
    rule = node_mode_compatibility({CRASH_LOOP_MODE_ID: CRASHLOOP_FAULT_ID})
    accountant = MttdAccountant(
        config=MttdConfig(repeat_is_false_positive=False), compatible_modes=rule
    )

    outcomes = accountant.match(faults, detections)

    repeats = sorted(
        (
            (outcome.detected_event_id or "").rsplit("-", 1)[0],
            outcome.injected_fault_id,
            round(outcome.latency_s or 0.0, 3),
        )
        for outcome in outcomes
        if outcome.match_kind == "repeat"
    )
    # Each of the five second alarms names the fault it repeats, with the
    # seconds from the instant that fault could be seen.
    assert repeats == [
        ("births_per_hour_chart", "F-DEV-CRASHLOOP.0001", 215.359),
        ("crash_loop_rule", "F-DEV-CRASHLOOP.0001", 418.626),
        ("heap_exhaustion_rule", "F-DEV-CRASHLOOP.0001", 1224.193),
        ("heap_exhaustion_rule", "F-DEV-CRASHLOOP.0001", 2420.516),
        ("message_gap_monitor", "F-DEV-DROP.0001", 18000.0),
    ]
    kinds = [outcome.match_kind for outcome in outcomes]
    assert (kinds.count("true_positive"), kinds.count("miss")) == (4, 2)
    assert kinds.count("false_positive") == 0
    assert len(outcomes) == 11
