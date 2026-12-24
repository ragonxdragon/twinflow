"""The `twinflow.telemetry.sensor_reading` contract and what it refuses.

The schema is the payload the historian's stored bytes are measured on, so a
payload it does not fix is a row size nobody published. This file pins the
refusals a consumer leans on: a reading always names its device, its channel,
its series, its unit, and its quality; a reading with no value is never called
good; and a replayed record always says how long it waited.

The schema is hand-written. `tools/gen_schemas.py` generates only the subjects
that have a model, so the shape is asserted here and not by a round trip.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = REPO_ROOT / "schemas"
SCHEMA_PATH = SCHEMAS_DIR / "telemetry" / "sensor_reading" / "v1.json"
SUBJECT_KEY = "telemetry/sensor_reading"


def schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def registry() -> dict:
    return yaml.safe_load((SCHEMAS_DIR / "registry.yaml").read_text(encoding="utf-8"))


def reading(**overrides) -> dict:
    """The example record of docs/design/iot-fleet.md section 4.4."""
    base = {
        "device_id": "conv-02-motor-temp",
        "edge_node_id": "conv-02",
        "channel_id": "winding_temp",
        "uns_path": "acme/dc-01/sortation/conv-02/motor/winding_temp",
        "observed_value": 71.4,
        "unit": "Cel",
        "quality": "good",
        "device_ts": 1730000000.5,
        "ingest_ts": 1730000000.56,
        "clock_epoch_id": "conv-02-motor-temp:7",
        "seq": 41,
        "sparkplug_alias": 12,
        "replayed": False,
        "buffer_latency_s": 0.0,
    }
    base.update(overrides)
    return base


def without(*fields: str) -> dict:
    return {key: value for key, value in reading().items() if key not in fields}


def validate(instance: dict) -> None:
    jsonschema.validate(instance=instance, schema=schema())


def test_the_registry_declares_this_subject():
    entry = registry()["subjects"][SUBJECT_KEY]
    assert entry["owner"] == "twinflow-sensors"
    assert entry["versions"][0]["file"] == "telemetry/sensor_reading/v1.json"
    assert entry["versions"][0]["status"] == "current"


def test_the_subject_is_published_from_the_tag_of_the_phase_that_builds_it():
    """roadmap.yaml places the work package in P3, and the registry says the same tag."""
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    package = next(wp for wp in roadmap["work_packages"] if wp["id"] == "WP-P3-21")
    assert "schemas/telemetry/sensor_reading/v1.json" in package["deliverables"]
    since = registry()["subjects"][SUBJECT_KEY]["versions"][0]["since"]
    assert since == package["release"].lstrip("v")
    assert schema()["x-twinflow-since"] == since


def test_the_schema_declares_the_dialect_the_registry_names():
    assert schema()["$schema"] == registry()["dialect"]


def test_the_schema_names_itself_the_way_an_envelope_points_at_it():
    assert schema()["$id"] == "twinflow:schemas/telemetry/sensor_reading/v1.json"


def test_the_schema_is_valid_against_its_own_dialect():
    document = schema()
    validator = jsonschema.validators.validator_for(document)
    validator.check_schema(document)


def test_no_field_is_marked_as_carrying_personal_data():
    assert schema()["x-twinflow-pii"] is False


def test_the_design_example_validates():
    validate(reading())


def test_a_reading_with_only_its_required_fields_validates():
    validate(
        without(
            "edge_node_id",
            "ingest_ts",
            "clock_epoch_id",
            "sparkplug_alias",
            "replayed",
            "buffer_latency_s",
        )
    )


@pytest.mark.parametrize(
    "field",
    [
        "device_id",
        "channel_id",
        "uns_path",
        "observed_value",
        "unit",
        "quality",
        "device_ts",
        "seq",
    ],
)
def test_every_part_of_a_reading_a_consumer_leans_on_is_required(field):
    with pytest.raises(jsonschema.ValidationError):
        validate(without(field))


def test_an_unknown_field_is_refused():
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(clean_value=68.9))


def test_the_answer_key_has_no_place_in_a_reading():
    """The clean value and the fault tags are a separate record, per section 4.4."""
    properties = schema()["properties"]
    assert not {"clean_value", "fault_tags", "fault_instance_ids"} & set(properties)


def test_a_reading_that_could_not_be_taken_carries_null_and_not_zero():
    validate(reading(observed_value=None, quality="bad"))


def test_a_reading_with_no_value_is_never_called_good():
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(observed_value=None, quality="good"))


def test_a_value_that_is_a_string_is_refused():
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(observed_value="71.4"))


@pytest.mark.parametrize("quality", ["good", "uncertain", "bad", "substituted"])
def test_each_declared_quality_code_validates(quality):
    validate(reading(quality=quality))


def test_an_undeclared_quality_code_is_refused_by_this_version():
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(quality="GOOD"))


def test_the_quality_codes_may_grow_inside_this_major():
    assert schema()["properties"]["quality"]["x-twinflow-open-enum"] is True


@pytest.mark.parametrize("path", ["", "/dc-01", "dc-01/", "dc-01//conv-02"])
def test_a_series_path_with_an_empty_segment_is_refused(path):
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(uns_path=path))


def test_a_replayed_record_says_how_long_it_waited():
    validate(reading(replayed=True, buffer_latency_s=3600.0))
    with pytest.raises(jsonschema.ValidationError):
        validate({**without("buffer_latency_s"), "replayed": True})
    with pytest.raises(jsonschema.ValidationError):
        validate({**without("ingest_ts"), "replayed": True})


def test_a_negative_sequence_number_or_wait_is_refused():
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(seq=-1))
    with pytest.raises(jsonschema.ValidationError):
        validate(reading(buffer_latency_s=-0.5))


def test_every_time_field_is_declared_in_seconds():
    properties = schema()["properties"]
    for field in ("device_ts", "ingest_ts", "buffer_latency_s"):
        assert properties[field]["x-twinflow-unit"] == "s"
