"""The `iot.uns.mirror.v1` contract, held against the records a gateway makes.

The schema is hand-written. Each kind of record a `MirrorPublisher` makes is
put against it here: a reading, a value that is not a number, a lost device, a
lost edge node, and a host that disconnects.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from twinflow.kernel import SimClock, SimInstant
from twinflow.sensors import (
    MIRROR_SCHEMA,
    DataType,
    EdgeNodeSession,
    HostAppSession,
    MetricSpec,
    MirrorPublisher,
    encode_mirror,
)

SCHEMAS_DIR = Path(__file__).resolve().parents[1] / "schemas"


def schema() -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / MIRROR_SCHEMA).read_text(encoding="utf-8"))


def payloads(stale_after_s: float | None) -> list[dict[str, Any]]:
    clock = SimClock(tick_hz=1_000)
    edge = EdgeNodeSession(
        group_id="twinflow:dc-01:receiving",
        edge_node_id="inbound-line-01",
        clock=clock,
        epoch_ms=1_767_225_600_000,
        devices={
            "door-07": (MetricSpec(name="is_open", datatype=DataType.Boolean, unit="1"),),
            "motor-01": (MetricSpec(name="motor_temp_c", datatype=DataType.Double, unit="Cel"),),
        },
    )
    host = HostAppSession(host_id="site-01", clock=clock, epoch_ms=1_767_225_600_000)
    host.connect()
    host.subscribe()
    host.birth()
    gateway = MirrorPublisher(host, stale_after_s=stale_after_s)
    will = edge.connect()
    records = []

    def publish(message: Any) -> None:
        records.extend(gateway.take(message).records)
        clock.advance_to(SimInstant(int(clock.now()) + 1_000))

    publish(edge.node_birth())
    publish(edge.device_birth("door-07"))
    publish(edge.device_birth("motor-01"))
    publish(edge.device_data("door-07", {"is_open": True}))
    publish(edge.device_data("motor-01", {"motor_temp_c": 41.5}))
    publish(edge.device_data("motor-01", {"motor_temp_c": math.nan}))
    publish(edge.device_data("motor-01", {"motor_temp_c": 41.6}))
    publish(edge.device_death("door-07"))
    publish(will.message)
    host.disconnect()
    records.extend(gateway.refresh())
    return [json.loads(encode_mirror(record)) for record in records]


def test_the_registry_names_the_schema() -> None:
    registry = yaml.safe_load((SCHEMAS_DIR / "registry.yaml").read_text(encoding="utf-8"))
    entry = registry["subjects"]["iot/uns_mirror"]
    assert entry["owner"] == "twinflow-sensors"
    assert entry["versions"][0]["file"] == MIRROR_SCHEMA
    assert schema()["$id"] == f"twinflow:schemas/{MIRROR_SCHEMA}"
    assert schema()["$schema"] == registry["dialect"]
    assert schema()["x-twinflow-since"] == entry["versions"][0]["since"]


def test_the_schema_is_valid_against_its_own_dialect() -> None:
    jsonschema.validators.validator_for(schema()).check_schema(schema())


@pytest.mark.parametrize("stale_after_s", [None, 300.0], ids=["no-limit", "limit"])
def test_every_record_a_gateway_makes_is_one_the_schema_takes(stale_after_s: float | None) -> None:
    made = payloads(stale_after_s)
    assert {record["quality"] for record in made} == {"good", "bad"}
    assert {type(record["value"]) for record in made} == {bool, float, type(None)}
    for record in made:
        jsonschema.validate(record, schema())


def test_the_example_of_the_design_is_one_the_schema_takes() -> None:
    """docs/design/iot-fleet.md 4.2."""
    example = {
        "uns_path": "acme/dc-01/receiving/dock-3/portal-a/ant_vswr",
        "value": 1.31,
        "unit": "1",
        "quality": "good",
        "device_ts": 1730000000.123,
        "ingest_ts": 1730000000.161,
        "clock_epoch_id": "portal-dock3-a:3",
        "device_id": "portal-dock3-a",
        "edge_node_id": "dock-3",
        "stale_after_s": 300,
        "seq": 187,
    }
    jsonschema.validate(example, schema())


@pytest.mark.parametrize(
    "changed",
    [
        {"value": None},
        {"uns_path": "acme/dc-01/receiving"},
        {"seq": -1},
        {"fault_tags": []},
        {"stale_after_s": 0},
    ],
    ids=["good-null", "three-levels", "negative-seq", "answer-key", "zero-limit"],
)
def test_a_record_that_is_wrong_is_refused(changed: dict[str, Any]) -> None:
    good = next(record for record in payloads(300.0) if record["quality"] == "good")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**good, **changed}, schema())
