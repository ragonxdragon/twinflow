"""The sensor catalog loader: what it reads, what it refuses, and where it points.

docs/design/iot-fleet.md 3.1 and 3.9. Every test writes its catalog into a
temporary directory. The catalog this repository ships is held by
tests/test_sensor_catalog.py, which may import the packages a capability
names.

A refusal is checked three ways: the code, the words that name the thing at
fault, and the line the finding points at.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.config import ConfigError, Diagnostic
from twinflow.sensors import (
    FAULT_CATALOG_IDS,
    SENSOR_CAPABILITIES_SCHEMA,
    SENSOR_CATALOG_SCHEMA,
    SENSOR_CATEGORIES,
    SIGNAL_MODEL_KINDS,
    CatalogBlock,
    CatalogDegradation,
    CatalogMsa,
    DataType,
    ResourceSelector,
    SelectorError,
    SensorCatalog,
    load_sensor_catalog,
)

SCHEMAS = Path(__file__).resolve().parents[3] / "schemas"

REGISTRY = """\
capabilities:
  - id: rfid_read_counting
    realised_by: "twinflow.rf.simulate_pass"
    proven_by: "tests/rf/test_simulate_pass.py::test_pass_produces_read_events"
  - id: cable_health
    proven_by: "tests/rf/test_cable.py::test_vswr_trend"
"""

PORTAL = """\
- type_id: rfid_portal_reader_uhf
  display_name: UHF RFID portal reader
  category: warehouse_logistics
  status: implemented
  phase: P1
  attaches_to: "receiving.dock.*.portal"
  edge_tier_default: 1
  capability_unlocks:
    - rfid_read_counting
    - cable_health
  limit_source: "repo default"
  channels:
    - channel_id: read_event
      measurand: rfid_read
      unit: "1"
      datatype: Template
      uns_parameter: read
      publish_policy: { kind: event }
      signal_model:
        kind: rf_read_zone
        params: { portal_ref: self }
        baseline: { kind: delegated, to: twinflow_rf }
        noise: { kind: delegated, to: twinflow_rf }
      drift: { kind: none, why: "a read carries no analog drift term" }
      msa:
        msa_note: "a read is a Bernoulli outcome"
    - channel_id: antenna_vswr
      measurand: voltage_standing_wave_ratio
      unit: "1"
      datatype: Float
      uns_parameter: ant_vswr
      publish_policy: { kind: periodic, interval_s: 60 }
      signal_model:
        kind: steady_state
        baseline: { kind: constant, value: 1.25 }
        noise: { kind: gaussian, sigma: 0.02 }
      drift: { kind: wiener, per_day: 0.004, sigma_per_sqrt_day: 0.002 }
      degradation:
        kind: random_walk
        rate_per_day: 0.01
        warn_limit: 1.6
        alarm_limit: 2.0
        trip_limit: 2.4
      range: { min: 1.0, max: 10.0 }
      resolution: 0.01
      accuracy: { kind: absolute, value: 0.05 }
      msa:
        repeatability_sigma: 0.018
        reproducibility_sigma: 0.009
        msa_source: "modeling assumption"
  failure_modes:
    - mode_id: antenna_cable_degradation
      catalog_id: F-DEV-DRIFT
      kind: drift
      target_channel: antenna_vswr
      hazard: { kind: weibull, shape: 2.1, scale_hours: 26000 }
      params: { rate_multiplier: 12.0 }
      detection_signature: "VSWR rises while the read rate falls"
      severity: 6
      pf_interval_hours: 720
  device_faults:
    - link_flap
    - brownout_crash_loop
"""

MOTOR = """\
- type_id: motor_winding_temp_ptc
  display_name: Motor winding thermistor
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.motor"
  edge_tier_default: 0
  capability_unlocks:
    - cable_health
  channels:
    - channel_id: winding_temp
      measurand: temperature
      unit: "Cel"
      datatype: Double
      uns_parameter: winding_temp_c
      publish_policy: { kind: periodic, interval_s: 30 }
      signal_model:
        kind: first_order_lag
        baseline: { kind: ambient }
        noise: { kind: gaussian, sigma: 0.1 }
      drift: { kind: linear, per_day: 0.001 }
      msa:
        msa_note: "no gauge study reads this channel"
  device_faults:
    - link_flap
"""


def _catalog(tmp_path: Path, files: dict[str, str], registry: str = REGISTRY) -> Path:
    root = tmp_path / "catalog" / "sensors"
    root.mkdir(parents=True)
    (tmp_path / "catalog" / "capabilities.yaml").write_text(registry, encoding="utf-8")
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    return root


def _load(
    tmp_path: Path, files: dict[str, str], registry: str = REGISTRY, **options
) -> SensorCatalog:
    return load_sensor_catalog(_catalog(tmp_path, files, registry), **options)


def _refused(
    tmp_path: Path, files: dict[str, str], registry: str = REGISTRY, **options
) -> list[Diagnostic]:
    with pytest.raises(ConfigError) as caught:
        _load(tmp_path, files, registry, **options)
    return caught.value.diagnostics


def _line_of(text: str, fragment: str) -> int:
    """The 1-based line of the one line that holds a fragment."""
    lines = [number for number, line in enumerate(text.splitlines(), 1) if fragment in line]
    assert len(lines) == 1, f"{fragment!r} is on lines {lines}"
    return lines[0]


def _swap(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"{old!r} occurs {text.count(old)} times"
    return text.replace(old, new)


BOTH = {"warehouse_logistics.yaml": PORTAL, "industrial_equipment.yaml": MOTOR}


# What a load returns.


def test_an_entry_loads_with_every_field_the_file_declares(tmp_path):
    catalog = _load(tmp_path, {"warehouse_logistics.yaml": PORTAL})
    entry = catalog.entry("rfid_portal_reader_uhf")

    assert entry.display_name == "UHF RFID portal reader"
    assert entry.category == "warehouse_logistics"
    assert (entry.status, entry.phase, entry.edge_tier_default) == ("implemented", "P1", 1)
    assert entry.attaches_to == ResourceSelector("receiving.dock.*.portal")
    assert entry.limit_source == "repo default"
    assert entry.physics_note is None
    assert [channel.channel_id for channel in entry.channels] == ["read_event", "antenna_vswr"]

    vswr = entry.channel("antenna_vswr")
    assert (vswr.measurand, vswr.unit, vswr.datatype) == (
        "voltage_standing_wave_ratio",
        "1",
        "Float",
    )
    assert vswr.uns_parameter == "ant_vswr"
    assert vswr.publish_policy == CatalogBlock("periodic", (("interval_s", 60),))
    assert vswr.signal_kind == "steady_state"
    assert vswr.signal_params == ()
    assert vswr.baseline == CatalogBlock("constant", (("value", 1.25),))
    assert vswr.noise.get("sigma") == 0.02
    assert vswr.drift == CatalogBlock("wiener", (("per_day", 0.004), ("sigma_per_sqrt_day", 0.002)))
    assert vswr.degradation == CatalogDegradation("random_walk", 0.01, 1.6, 2.0, 2.4)
    assert vswr.range == (1.0, 10.0)
    assert vswr.resolution == 0.01
    assert vswr.accuracy == CatalogBlock("absolute", (("value", 0.05),))
    assert vswr.msa == CatalogMsa(0.018, 0.009, None, "modeling assumption")
    assert vswr.msa.declared

    read = entry.channel("read_event")
    assert read.signal_params == (("portal_ref", "self"),)
    assert read.drift.get("why") == "a read carries no analog drift term"
    assert read.msa.note == "a read is a Bernoulli outcome"
    assert not read.msa.declared
    assert read.degradation is None and read.range is None and read.accuracy is None

    (mode,) = entry.failure_modes
    assert (mode.mode_id, mode.catalog_id, mode.kind) == (
        "antenna_cable_degradation",
        "F-DEV-DRIFT",
        "drift",
    )
    assert mode.target_channel == "antenna_vswr"
    assert mode.hazard == CatalogBlock("weibull", (("scale_hours", 26000), ("shape", 2.1)))
    assert mode.params == (("rate_multiplier", 12.0),)
    assert (mode.severity, mode.pf_interval_hours) == (6, 720.0)


def test_a_failure_mode_loads_without_the_ratings_nothing_reads_yet(tmp_path):
    text = PORTAL
    for line in (
        "      hazard: { kind: weibull, shape: 2.1, scale_hours: 26000 }\n",
        "      params: { rate_multiplier: 12.0 }\n",
        "      severity: 6\n",
        "      pf_interval_hours: 720\n",
    ):
        text = _swap(text, line, "")
    (mode,) = _load(tmp_path, {"warehouse_logistics.yaml": text}).entries[0].failure_modes

    assert mode.hazard is None
    assert mode.params == ()
    assert mode.severity is None and mode.pf_interval_hours is None


def test_declaration_order_is_kept_where_the_design_says_it_is(tmp_path):
    entry = _load(tmp_path, {"warehouse_logistics.yaml": PORTAL}).entries[0]

    assert entry.capability_unlocks == ("rfid_read_counting", "cable_health")
    assert entry.device_faults == ("link_flap", "brownout_crash_loop")


def test_entries_follow_the_category_order_and_then_the_type_id(tmp_path):
    second = _swap(MOTOR, "motor_winding_temp_ptc", "accelerometer_triaxial_mems")
    second = _swap(second, "winding_temp_c", "accel_rms_g")
    catalog = _load(
        tmp_path,
        {"warehouse_logistics.yaml": PORTAL, "industrial_equipment.yaml": MOTOR + second},
    )

    assert [entry.type_id for entry in catalog.entries] == [
        "accelerometer_triaxial_mems",
        "motor_winding_temp_ptc",
        "rfid_portal_reader_uhf",
    ]
    by_category = catalog.entries_by_category()
    assert tuple(category for category, _ in by_category) == SENSOR_CATEGORIES
    assert [len(entries) for _, entries in by_category] == [2, 0, 1, 0, 0, 0, 0, 0]


def test_the_capability_registry_is_sorted_by_id(tmp_path):
    catalog = _load(tmp_path, BOTH)

    assert [row.id for row in catalog.capabilities] == ["cable_health", "rfid_read_counting"]
    assert catalog.capability("cable_health").realised_by is None
    assert catalog.capability("rfid_read_counting").realised_by == "twinflow.rf.simulate_pass"


def test_the_kinds_in_use_and_the_bindings_come_back_in_a_fixed_order(tmp_path):
    catalog = _load(tmp_path, BOTH)

    assert catalog.signal_model_kinds() == ("steady_state", "first_order_lag", "rf_read_zone")
    assert catalog.channel_bindings() == (
        ("motor_winding_temp_ptc", "winding_temp", "*.*.*.motor", "winding_temp_c"),
        ("rfid_portal_reader_uhf", "read_event", "receiving.dock.*.portal", "read"),
        ("rfid_portal_reader_uhf", "antenna_vswr", "receiving.dock.*.portal", "ant_vswr"),
    )


def test_a_lookup_that_finds_nothing_says_what_it_looked_for(tmp_path):
    catalog = _load(tmp_path, BOTH)

    with pytest.raises(KeyError, match="no sensor type 'nope'"):
        catalog.entry("nope")
    with pytest.raises(KeyError, match="no capability 'nope'"):
        catalog.capability("nope")
    with pytest.raises(KeyError, match="rfid_portal_reader_uhf has no channel 'nope'"):
        catalog.entry("rfid_portal_reader_uhf").channel("nope")


def _holds_only_fixed_data(value: object) -> bool:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return all(
            _holds_only_fixed_data(getattr(value, field.name))
            for field in dataclasses.fields(value)
        )
    if isinstance(value, tuple):
        return all(_holds_only_fixed_data(item) for item in value)
    return value is None or isinstance(value, (str, int, float, bool))


def test_nothing_a_load_returns_is_a_set_a_dict_or_a_list(tmp_path):
    # D-03. A set would let the hash seed pick an iteration order, and a dict
    # or a list could be changed after the checks ran.
    catalog = _load(tmp_path, BOTH)

    assert _holds_only_fixed_data(catalog)
    with pytest.raises(dataclasses.FrozenInstanceError):
        catalog.entries[0].status = "planned"  # ty: ignore[invalid-assignment]


def test_a_directory_with_no_category_file_is_an_empty_catalog(tmp_path):
    catalog = _load(tmp_path, {})

    assert catalog.entries == ()
    assert len(catalog.capabilities) == 2


# The shape stage: the published schema, with a line for every finding.


def test_a_misspelled_key_is_an_error_that_names_the_key_meant(tmp_path):
    # The design's own case: `noize:` would leave a channel noiseless and the
    # run would look fine.
    text = _swap(
        MOTOR, "        noise: { kind: gaussian, sigma: 0.1 }", "        noize: { kind: gaussian }"
    )
    found = _refused(tmp_path, {"industrial_equipment.yaml": text})

    unknown = [d for d in found if d.code == "TF-C012"]
    assert [d.message for d in unknown] == ["unknown key 'noize'"]
    assert unknown[0].suggestion == "did you mean 'noise'?"
    assert unknown[0].line == _line_of(text, "noize")
    assert any(d.code == "TF-C011" and "'noise'" in d.message for d in found)


@pytest.mark.parametrize(
    ("old", "new", "code", "words"),
    [
        ("  status: implemented\n", "", "TF-C011", "'status'"),
        ("kind: first_order_lag", "kind: thermal_blob", "TF-C013", "thermal_blob"),
        ('attaches_to: "*.*.*.motor"', 'attaches_to: "line.mo*tor"', "TF-C013", "mo*tor"),
        ("edge_tier_default: 0", "edge_tier_default: 4", "TF-C013", "4"),
        ("datatype: Double", "datatype: Real", "TF-C013", "Real"),
        ("uns_parameter: winding_temp_c", "uns_parameter: WindingTemp", "TF-C013", "WindingTemp"),
        ("    - link_flap\n", "    - gremlins\n", "TF-C013", "gremlins"),
        ("category: industrial_equipment", "category: gadgets", "TF-C013", "gadgets"),
        ("type_id: motor_winding_temp_ptc", "type_id: Motor", "TF-C013", "Motor"),
    ],
)
def test_a_value_outside_the_schema_is_refused(tmp_path, old, new, code, words):
    found = _refused(tmp_path, {"industrial_equipment.yaml": _swap(MOTOR, old, new)})

    assert [d.code for d in found] == [code]
    assert words in found[0].message
    assert found[0].suggestion


def test_broken_yaml_is_reported_where_it_breaks(tmp_path):
    text = _swap(MOTOR, 'attaches_to: "*.*.*.motor"', 'attaches_to: "*.*.*.motor')
    found = _refused(tmp_path, {"industrial_equipment.yaml": text})

    assert [d.code for d in found] == ["TF-C001"]
    assert found[0].path.endswith("industrial_equipment.yaml")


def test_an_empty_capability_registry_file_is_refused(tmp_path):
    found = _refused(tmp_path, {}, registry="# nothing here\n")

    assert [d.code for d in found] == ["TF-C013"]
    assert found[0].path.endswith("capabilities.yaml")


# The rules stage, one code at a time.


def test_c501_a_file_that_is_not_named_for_a_category_is_refused(tmp_path):
    found = _refused(tmp_path, {"industrial_equipmnt.yaml": MOTOR})

    assert [d.code for d in found] == ["TF-C501"]
    assert found[0].message == "industrial_equipmnt.yaml is not a category file"
    assert found[0].suggestion == "did you mean industrial_equipment.yaml?"


def test_c501_an_entry_in_another_category_file_is_refused(tmp_path):
    found = _refused(tmp_path, {"structural.yaml": MOTOR})

    assert [d.code for d in found] == ["TF-C501"]
    assert (
        "declares category 'industrial_equipment' in the file of 'structural'" in found[0].message
    )
    assert found[0].line == _line_of(MOTOR, "category:")


def test_c502_one_type_in_two_category_files_is_refused(tmp_path):
    copy = _swap(PORTAL, "category: warehouse_logistics", "category: safety_compliance")
    copy = _swap(
        copy, 'attaches_to: "receiving.dock.*.portal"', 'attaches_to: "shipping.dock.*.portal"'
    )
    found = _refused(tmp_path, {"warehouse_logistics.yaml": PORTAL, "safety_compliance.yaml": copy})

    assert [d.code for d in found] == ["TF-C502"]
    assert found[0].path.endswith("safety_compliance.yaml")
    assert "warehouse_logistics.yaml:1" in found[0].notes[0]


def test_c503_a_repeated_channel_id_is_refused(tmp_path):
    text = _swap(PORTAL, "channel_id: antenna_vswr", "channel_id: read_event")
    text = _swap(text, "target_channel: antenna_vswr", "target_channel: read_event")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C503"]
    assert "channel 'read_event' is declared twice" in found[0].message
    assert found[0].line > _line_of(PORTAL, "channel_id: read_event")


def test_c503_a_repeated_mode_id_is_refused(tmp_path):
    again = """\
    - mode_id: antenna_cable_degradation
      catalog_id: F-DEV-STUCK
      kind: stuck_at_last
      target_channel: antenna_vswr
      detection_signature: "the variance collapses"
"""
    text = _swap(PORTAL, "  device_faults:\n", again + "  device_faults:\n")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C503"]
    assert "failure mode 'antenna_cable_degradation' is declared twice" in found[0].message


def test_c503_a_repeated_capability_id_is_refused(tmp_path):
    registry = REGISTRY + '  - id: cable_health\n    realised_by: "twinflow.rf.cable"\n'
    found = _refused(tmp_path, {}, registry=registry)

    assert [d.code for d in found] == ["TF-C503"]
    assert found[0].path.endswith("capabilities.yaml")
    assert found[0].line == 7


def test_c504_a_capability_the_registry_does_not_list_is_refused(tmp_path):
    text = _swap(MOTOR, "    - cable_health\n", "    - cable_helth\n")
    found = _refused(tmp_path, {"industrial_equipment.yaml": text})

    assert [d.code for d in found] == ["TF-C504"]
    assert "unlocks 'cable_helth'" in found[0].message
    assert found[0].suggestion == "did you mean 'cable_health'?"
    assert found[0].line == _line_of(text, "cable_helth")


def test_c505_a_capability_with_nothing_behind_it_is_refused(tmp_path):
    # The anti-padding rule: a capability no code realizes cannot be claimed.
    registry = REGISTRY + "  - id: vibes\n"
    found = _refused(tmp_path, {}, registry=registry)

    assert [d.code for d in found] == ["TF-C505"]
    assert "capability 'vibes' names nothing that realizes or proves it" in found[0].message
    assert found[0].line == 7


def test_c506_no_drift_without_a_reason_is_refused(tmp_path):
    # INV-CAT-1.
    text = _swap(
        PORTAL,
        'drift: { kind: none, why: "a read carries no analog drift term" }',
        "drift: { kind: none }",
    )
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C506"]
    assert "rfid_portal_reader_uhf.read_event declares no drift" in found[0].message
    assert found[0].line == _line_of(text, "drift: { kind: none }")


def test_c506_a_blank_reason_is_no_reason(tmp_path):
    text = _swap(PORTAL, 'why: "a read carries no analog drift term"', 'why: "  "')
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C506"]


@pytest.mark.parametrize(
    "block",
    [
        "      msa: {}\n",
        "      msa:\n        repeatability_sigma: 0.1\n",
        '      msa:\n        reproducibility_sigma: 0.1\n        msa_source: "a study"\n',
    ],
)
def test_c507_an_msa_block_that_declares_too_little_is_refused(tmp_path, block):
    text = _swap(
        MOTOR,
        '      msa:\n        msa_note: "no gauge study reads this channel"\n',
        block,
    )
    found = _refused(tmp_path, {"industrial_equipment.yaml": text})

    assert [d.code for d in found] == ["TF-C507"]
    assert "motor_winding_temp_ptc.winding_temp" in found[0].message


def test_c508_two_channels_on_one_topic_are_refused(tmp_path):
    other = _swap(MOTOR, "motor_winding_temp_ptc", "thermocouple_type_k")
    found = _refused(tmp_path, {"industrial_equipment.yaml": MOTOR + other})

    assert [d.code for d in found] == ["TF-C508"]
    assert "'winding_temp_c' on '*.*.*.motor'" in found[0].message
    assert "motor_winding_temp_ptc.winding_temp already does" in found[0].message


def test_c508_the_same_parameter_on_another_selector_is_admitted(tmp_path):
    other = _swap(MOTOR, "motor_winding_temp_ptc", "thermocouple_type_k")
    other = _swap(other, '"*.*.*.motor"', '"*.*.*.gearbox"')

    catalog = _load(tmp_path, {"industrial_equipment.yaml": MOTOR + other})

    assert len(catalog.entries) == 2


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        ("warn_limit: 1.6", "warn_limit: 2.0", "warn_limit 2 at or above alarm_limit 2"),
        ("trip_limit: 2.4", "trip_limit: 1.9", "alarm_limit 2 at or above trip_limit 1.9"),
        ("trip_limit: 2.4", "trip_limit: 12.0", "trip_limit 12 outside its range of 1 to 10"),
        ("warn_limit: 1.6", "warn_limit: 0.5", "warn_limit 0.5 outside its range of 1 to 10"),
        (
            "range: { min: 1.0, max: 10.0 }",
            "range: { min: 10.0, max: 10.0 }",
            "range min 10 at or above max 10",
        ),
    ],
)
def test_c509_limits_out_of_order_or_out_of_range_are_refused(tmp_path, old, new, words):
    found = _refused(tmp_path, {"warehouse_logistics.yaml": _swap(PORTAL, old, new)})

    assert [d.code for d in found] == ["TF-C509"]
    assert words in found[0].message


def test_c509_two_limits_are_ordered_with_the_middle_one_absent(tmp_path):
    text = _swap(PORTAL, "        alarm_limit: 2.0\n", "")
    text = _swap(text, "warn_limit: 1.6", "warn_limit: 3.0")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C509"]
    assert "warn_limit 3 at or above trip_limit 2.4" in found[0].message


def test_a_limit_on_the_edge_of_the_range_is_admitted(tmp_path):
    text = _swap(PORTAL, "trip_limit: 2.4", "trip_limit: 10.0")

    assert _load(tmp_path, {"warehouse_logistics.yaml": text}).entries


def test_c510_a_numeric_limit_with_no_source_is_refused(tmp_path):
    text = _swap(PORTAL, '  limit_source: "repo default"\n', "")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C510"]
    assert "rfid_portal_reader_uhf has a numeric limit and no limit_source" in found[0].message


def test_an_entry_with_no_limit_needs_no_limit_source(tmp_path):
    assert _load(tmp_path, {"industrial_equipment.yaml": MOTOR}).entries[0].limit_source is None


def test_c511_an_entry_that_cannot_fail_is_refused(tmp_path):
    text = _swap(MOTOR, "  device_faults:\n    - link_flap\n", "")
    found = _refused(tmp_path, {"industrial_equipment.yaml": text})

    assert [d.code for d in found] == ["TF-C511"]
    assert "declares no failure mode and no device fault" in found[0].message


def test_c512_a_mode_that_targets_no_channel_of_its_entry_is_refused(tmp_path):
    text = _swap(PORTAL, "target_channel: antenna_vswr", "target_channel: antenna_vswr_db")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C512"]
    assert found[0].suggestion == "did you mean 'antenna_vswr'?"
    assert found[0].line == _line_of(text, "target_channel")


def test_c513_a_fault_id_the_fault_catalog_does_not_hold_is_refused(tmp_path):
    text = _swap(PORTAL, "catalog_id: F-DEV-DRIFT", "catalog_id: F-DEV-DRFT")
    found = _refused(tmp_path, {"warehouse_logistics.yaml": text})

    assert [d.code for d in found] == ["TF-C513"]
    assert found[0].suggestion == "did you mean 'F-DEV-DRIFT'?"


def test_c514_a_planned_entry_loads_only_when_the_caller_admits_it(tmp_path):
    text = _swap(MOTOR, "status: implemented", "status: planned")
    root = _catalog(tmp_path, {"industrial_equipment.yaml": text})

    with pytest.raises(ConfigError) as caught:
        load_sensor_catalog(root)
    assert [d.code for d in caught.value.diagnostics] == ["TF-C514"]
    assert load_sensor_catalog(root, allow_status_planned=True).entries[0].status == "planned"


def test_c515_a_phase_the_caller_does_not_know_is_refused(tmp_path):
    root = _catalog(tmp_path, {"industrial_equipment.yaml": MOTOR})

    with pytest.raises(ConfigError) as caught:
        load_sensor_catalog(root, phases=["P0", "P1"])
    assert [d.code for d in caught.value.diagnostics] == ["TF-C515"]
    assert "phase 'P3'" in caught.value.diagnostics[0].message
    assert load_sensor_catalog(root, phases=["P3"]).entries
    assert load_sensor_catalog(root).entries


@pytest.mark.parametrize(
    ("old", "new", "words"),
    [
        (
            "{ kind: periodic, interval_s: 30 }",
            "{ kind: periodic }",
            "periodically with no interval",
        ),
        (
            "{ kind: periodic, interval_s: 30 }",
            "{ kind: event, interval_s: 30 }",
            "also declares an interval",
        ),
    ],
)
def test_c516_a_publish_policy_and_its_interval_agree(tmp_path, old, new, words):
    found = _refused(tmp_path, {"industrial_equipment.yaml": _swap(MOTOR, old, new)})

    assert [d.code for d in found] == ["TF-C516"]
    assert words in found[0].message


# Every finding at once.


def test_every_finding_in_every_file_is_reported_in_one_load(tmp_path):
    portal = _swap(PORTAL, "catalog_id: F-DEV-DRIFT", "catalog_id: F-DEV-DRFT")
    portal = _swap(portal, "    - cable_health\n", "    - cable_helth\n")
    motor = _swap(MOTOR, "{ kind: periodic, interval_s: 30 }", "{ kind: periodic }")
    registry = REGISTRY + "  - id: vibes\n"

    with pytest.raises(ConfigError) as caught:
        _load(
            tmp_path,
            {"warehouse_logistics.yaml": portal, "industrial_equipment.yaml": motor},
            registry,
        )

    found = caught.value.diagnostics
    assert [d.code for d in found] == ["TF-C505", "TF-C516", "TF-C504", "TF-C513"]
    assert [Path(d.path).name for d in found] == [
        "capabilities.yaml",
        "industrial_equipment.yaml",
        "warehouse_logistics.yaml",
        "warehouse_logistics.yaml",
    ]
    # Each finding is drawn against the line of its own file.
    assert "publish_policy: { kind: periodic }" in caught.value.rendered
    assert "catalog_id: F-DEV-DRFT" in caught.value.rendered
    assert "- id: vibes" in caught.value.rendered


def test_a_file_that_fails_its_schema_keeps_the_rules_running_on_the_others(tmp_path):
    motor = _swap(MOTOR, "edge_tier_default: 0", "edge_tier_default: 9")
    portal = _swap(PORTAL, "catalog_id: F-DEV-DRIFT", "catalog_id: F-DEV-DRFT")
    found = _refused(
        tmp_path, {"warehouse_logistics.yaml": portal, "industrial_equipment.yaml": motor}
    )

    assert [d.code for d in found] == ["TF-C013", "TF-C513"]


def test_an_unreadable_registry_does_not_bury_the_entries_in_unresolved_ids(tmp_path):
    found = _refused(tmp_path, BOTH, registry="capabilities:\n  - idd: x\n")

    assert sorted({d.code for d in found}) == ["TF-C011", "TF-C012"]
    assert all(d.path.endswith("capabilities.yaml") for d in found)


# The selector grammar of section 3.9.


@pytest.mark.parametrize(
    "text",
    ["receiving.dock.*.portal", "*", "**", "a", "a-b.c_d.0", "**.motor", "a.**", "x" * 32],
)
def test_a_selector_inside_the_grammar_is_accepted(text):
    assert ResourceSelector(text).segments == tuple(text.split("."))


@pytest.mark.parametrize(
    "text",
    ["", "a..b", ".a", "a.", "A.b", "a.b*", "***", "a.-b", "a b", "x" * 33, "a/b"],
)
def test_a_selector_outside_the_grammar_is_refused(text):
    with pytest.raises(SelectorError, match="is not a selector"):
        ResourceSelector(text)


@pytest.mark.parametrize(
    ("selector", "resource", "selected"),
    [
        ("receiving.dock.*.portal", "receiving.dock.3.portal", True),
        ("receiving.dock.*.portal", "receiving.dock.portal", False),
        ("receiving.dock.*.portal", "receiving.dock.3.4.portal", False),
        ("receiving.dock.*.portal", "shipping.dock.3.portal", False),
        ("*", "a", True),
        ("*", "a.b", False),
        ("**", "a", True),
        ("**", "a.b.c", True),
        ("a.**", "a", False),
        ("a.**", "a.b", True),
        ("a.**.z", "a.z", False),
        ("a.**.z", "a.b.z", True),
        ("a.**.z", "a.b.c.z", True),
        ("**.motor", "receiving.line-1.conveyor-02.motor", True),
        ("**.motor", "motor", False),
        ("a.**.b.**", "a.x.b.y", True),
        ("a.**.b.**", "a.b.b.b", True),
        ("a.**.b.**", "a.b.b", False),
    ],
)
def test_one_star_is_one_level_and_two_stars_are_one_or_more(selector, resource, selected):
    assert ResourceSelector(selector).matches(resource) is selected


@pytest.mark.parametrize("resource", ["", "a.*", "a..b", "A.b"])
def test_a_resource_path_is_names_only(resource):
    with pytest.raises(SelectorError, match="is not a resource path"):
        ResourceSelector("**").matches(resource)


_NAMES = st.sampled_from(["a", "b", "c"])
_SELECTORS = st.lists(st.one_of(_NAMES, st.just("*"), st.just("**")), min_size=1, max_size=6)
_RESOURCES = st.lists(_NAMES, min_size=1, max_size=7)


def _as_pattern(segments: list[str]) -> re.Pattern[str]:
    parts = {"*": r"[^.]+", "**": r"[^.]+(?:\.[^.]+)*"}
    return re.compile(r"\.".join(parts.get(segment, re.escape(segment)) for segment in segments))


@given(segments=_SELECTORS, levels=_RESOURCES)
def test_a_selector_selects_what_the_grammar_read_as_a_pattern_selects(segments, levels):
    # Fails when the matcher and the grammar disagree on any selector of up to
    # six segments against any path of up to seven levels.
    resource = ".".join(levels)

    selected = ResourceSelector(".".join(segments)).matches(resource)

    assert selected is (_as_pattern(segments).fullmatch(resource) is not None)


@given(levels=_RESOURCES)
def test_a_path_selects_itself_and_survives_any_one_level_becoming_a_star(levels):
    resource = ".".join(levels)

    assert ResourceSelector(resource).matches(resource)
    for index in range(len(levels)):
        widened = [*levels[:index], "*", *levels[index + 1 :]]
        assert ResourceSelector(".".join(widened)).matches(resource)


# The constants and the published schemas say the same thing.


def _schema(name: str) -> dict:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


def test_the_categories_and_kinds_in_the_schema_are_the_ones_the_module_orders_by():
    defs = _schema(SENSOR_CATALOG_SCHEMA)["$defs"]

    assert tuple(defs["entry"]["properties"]["category"]["enum"]) == SENSOR_CATEGORIES
    kinds = defs["channel"]["properties"]["signal_model"]["properties"]["kind"]["enum"]
    assert tuple(kinds) == SIGNAL_MODEL_KINDS
    assert len(SIGNAL_MODEL_KINDS) == 12
    assert len(SENSOR_CATEGORIES) == 8


def test_the_datatypes_in_the_schema_are_the_sparkplug_ones_this_package_encodes():
    declared = _schema(SENSOR_CATALOG_SCHEMA)["$defs"]["channel"]["properties"]["datatype"]["enum"]

    assert declared == [member.name for member in DataType if member is not DataType.Unknown]


def test_the_fault_ids_are_distinct_and_shaped_like_fault_ids():
    assert len(set(FAULT_CATALOG_IDS)) == len(FAULT_CATALOG_IDS)
    assert all(re.fullmatch(r"F-[A-Z]+-[A-Z]+", fault_id) for fault_id in FAULT_CATALOG_IDS)


def test_the_registry_schema_is_the_one_the_loader_reads():
    schema = _schema(SENSOR_CAPABILITIES_SCHEMA)

    assert schema["$id"] == f"twinflow:schemas/{SENSOR_CAPABILITIES_SCHEMA}"
    assert set(schema["$defs"]["capability"]["properties"]) == {"id", "realised_by", "proven_by"}
