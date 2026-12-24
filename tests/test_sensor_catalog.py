"""The sensor catalog this repository ships, held against the code it describes.

packages/twinflow-sensors/tests/test_catalog.py holds the loader on catalogs
written for the test. This file holds `catalog/` itself, and it sits at the
root because it imports what the catalog names: the fleet code a capability
points at, and the device model an entry's numbers describe.

Four things would otherwise drift with nothing to notice:

- a capability naming code or a test that has been renamed or removed,
- an entry whose numbers no longer match the model, the design table or the
  demo it documents,
- the fault ids and the device-fault names, which two design documents print
  as tables and the catalog repeats,
- the order a catalog loads in, which must not depend on the hash seed.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from twinflow.kernel import SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    BEARING_FAULT_ID,
    FAULT_CATALOG_IDS,
    RAW_PARAMETER,
    SENSOR_CATALOG_SCHEMA,
    SIGNAL_MODEL_KINDS,
    SIGNAL_MODELS,
    VIBRATION_PARAMETER,
    MotorVibration,
    PlausibilityBand,
    SampleContext,
    SensorCatalog,
    TemperatureSensor,
    TemperatureSensorConfig,
    VibrationChannelConfig,
    bind_channel,
    drift_stream,
    load_sensor_catalog,
    noise_stream,
    shift_schedule,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_ROOT = REPO_ROOT / "catalog" / "sensors"
IOT_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
DEMO_FILE = REPO_ROOT / "scripts" / "demo" / "ten_minute_demo.py"


def _phases() -> list[str]:
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    return [phase["id"] for phase in roadmap["phases"]]


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    # The load a release makes: no planned entry, and every phase on the roadmap.
    return load_sensor_catalog(CATALOG_ROOT, phases=_phases())


def test_the_shipped_catalog_loads_with_no_planned_entry_and_known_phases(catalog):
    assert catalog.entries
    assert all(entry.status == "implemented" for entry in catalog.entries)


def test_inv_cat_3_the_shipped_kinds_are_among_the_twelve(catalog):
    assert set(catalog.signal_model_kinds()) <= set(SIGNAL_MODEL_KINDS)


# The capability registry: the anti-padding rule, checked and not asserted.


def test_every_capability_names_code_that_imports(catalog):
    for capability in catalog.capabilities:
        assert capability.realised_by, f"{capability.id} names no code"
        module_name, _, attribute = capability.realised_by.rpartition(".")
        module = importlib.import_module(module_name)
        assert hasattr(module, attribute), f"{capability.realised_by} does not exist"


def test_every_capability_names_a_test_that_exists(catalog):
    for capability in catalog.capabilities:
        assert capability.proven_by, f"{capability.id} names no test"
        path, _, name = capability.proven_by.partition("::")
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert re.search(rf"^def {re.escape(name)}\(", source, flags=re.MULTILINE), (
            f"{path} has no test named {name}"
        )


def test_every_capability_is_unlocked_by_some_entry(catalog):
    unlocked = [name for entry in catalog.entries for name in entry.capability_unlocks]

    assert [row.id for row in catalog.capabilities if row.id not in unlocked] == []


# The vibration entry and the model it documents.


def test_the_vibration_entry_states_the_defaults_of_the_vibration_model(catalog):
    entry = catalog.entry("vibration_velocity_iso")
    (channel,) = entry.channels
    model = VibrationChannelConfig(device_id="any")

    assert channel.uns_parameter == VIBRATION_PARAMETER
    assert channel.publish_policy.kind == "periodic"
    assert channel.publish_policy.get("interval_s") == model.sample_period_s
    assert channel.baseline.get("running") == model.running_rms
    assert channel.baseline.get("idle") == model.idle_rms
    assert channel.noise.kind == "gaussian"
    assert channel.noise.get("sigma") == model.noise_sd
    assert channel.degradation is not None
    assert channel.degradation.limits() == (("alarm_limit", model.alarm_limit_rms),)


def test_the_vibration_entry_fails_the_way_the_bearing_fault_does(catalog):
    entry = catalog.entry("vibration_velocity_iso")
    (mode,) = entry.failure_modes

    assert mode.catalog_id == BEARING_FAULT_ID
    assert mode.target_channel == entry.channels[0].channel_id


def test_every_shipped_channel_binds_to_a_model_that_is_registered(catalog):
    assert set(catalog.signal_model_kinds()) <= set(SIGNAL_MODELS.kinds())
    for entry in catalog.entries:
        for channel in entry.channels:
            assert bind_channel(entry, channel.channel_id).channel is channel


def test_the_vibration_entry_sampled_by_its_kind_is_the_vibration_model_sample_for_sample(catalog):
    # The entry and a generic model give what the module written for this one
    # type gives: the same noise-free level and the same reading in every
    # window, to the last bit, on the stream the bearing trend test draws from.
    device = "conv-02-motor"
    entry = catalog.entry("vibration_velocity_iso")
    channel = bind_channel(entry, "velocity_rms")
    stream = noise_stream(channel.channel, device)
    model = MotorVibration(VibrationChannelConfig(device_id=device))
    states = shift_schedule(
        14, sample_period_s=model.config.sample_period_s, first_day_hours=10.0, last_day_hours=18.0
    )

    written = model.series(states, generator_for(stream, base_seed=20260101))
    contexts = [
        SampleContext(at_s=at, state=state) for at, state in zip(written.times, states, strict=True)
    ]
    sampled = channel.series(contexts, generator_for(stream, base_seed=20260101))

    assert stream == f"sensor.vibration.{device}.noise"
    assert len(sampled) == 14 * 96
    assert tuple(sample.level for sample in sampled) == written.clean
    assert tuple(sample.clean_value for sample in sampled) == written.observed
    assert {"running", "idle"} == set(states)


def test_the_vibration_selector_selects_a_motor_and_nothing_shallower(catalog):
    selector = catalog.entry("vibration_velocity_iso").attaches_to

    assert selector.matches("receiving.inbound-line-01.conveyor-02.motor")
    assert not selector.matches("receiving.inbound-line-01.motor")
    assert not selector.matches("receiving.inbound-line-01.conveyor-02.gearbox")


# The temperature entry, the design row it states, and the sensor it feeds.


def _contact_temperature_row() -> dict[str, float]:
    """The lag, the noise and the drift of the "Thermocouple / RTD" row of B.11."""
    text = FAULT_DESIGN.read_text(encoding="utf-8")
    (row,) = [line for line in text.splitlines() if line.startswith("| Thermocouple / RTD ")]
    _, baseline, noise, drift, *_ = (cell.strip() for cell in row.strip("|").split("|"))
    tau = re.fullmatch(r".*first-order lag `tau=(\d+) s`", baseline)
    sigma = re.fullmatch(r"`normal\(0, ([\d.]+) C\)`", noise)
    walk = re.fullmatch(r"`wiener\(([\d.]+) C/day, ([\d.]+)\)`", drift)
    assert tau and sigma and walk, f"the row no longer reads as it did: {row}"
    return {
        "tau_s": float(tau.group(1)),
        "sigma": float(sigma.group(1)),
        "per_day": float(walk.group(1)),
        "sigma_per_sqrt_day": float(walk.group(2)),
    }


def _demo_constant(name: str) -> float:
    """A module-level number of the demo, read from its source without running it."""
    source = DEMO_FILE.read_text(encoding="utf-8")
    (value,) = re.findall(rf"^{name} = ([\d.]+)$", source, flags=re.MULTILINE)
    return float(value)


def test_the_temperature_entry_states_the_contact_temperature_row_of_the_design(catalog):
    row = _contact_temperature_row()
    (channel,) = catalog.entry("rtd_pt100").channels

    assert channel.signal_kind == "first_order_lag"
    assert dict(channel.signal_params) == {"tau_s": row["tau_s"]}
    assert channel.baseline.kind == "environment"
    assert (channel.noise.kind, dict(channel.noise.params)) == ("gaussian", {"sigma": row["sigma"]})
    assert (channel.drift.kind, dict(channel.drift.params)) == (
        "wiener",
        {"per_day": row["per_day"], "sigma_per_sqrt_day": row["sigma_per_sqrt_day"]},
    )


def test_the_temperature_entry_states_what_its_sensor_and_the_demo_publish(catalog):
    entry = catalog.entry("rtd_pt100")
    (channel,) = entry.channels

    assert channel.uns_parameter == RAW_PARAMETER
    assert channel.noise.get("sigma") == _demo_constant("TEMPERATURE_NOISE_C")
    assert channel.publish_policy.kind == "periodic"
    assert channel.publish_policy.get("interval_s") == _demo_constant("WINDOW_SECONDS")
    assert entry.attaches_to.matches("receiving.inbound-line-01.conveyor-02.motor")


def test_a_month_of_the_temperature_entry_is_plausible_to_the_sensor_and_carries_its_drift(
    catalog,
):
    # The entry's channel feeds the sensor it describes: a month of hourly
    # samples around a steady 18 C, every one of which the sensor accepts,
    # with the probe's drift in the reading and the rail reading refused.
    device, days, ambient = "conv-02-motor", 30, 18.0
    entry = catalog.entry("rtd_pt100")
    channel = bind_channel(entry, "temperature")
    interval = channel.channel.publish_policy.get("interval_s")
    contexts = [
        SampleContext(at_s=index * float(interval), environment=ambient)
        for index in range(days * 24 + 1)
    ]

    samples = channel.series(
        contexts,
        generator_for(noise_stream(channel.channel, device), base_seed=20260101),
        generator_for(drift_stream(channel.channel, device), base_seed=20260101),
    )
    sensor = TemperatureSensor(
        config=TemperatureSensorConfig(
            plausibility=PlausibilityBand(low_c=-40.0, high_c=120.0), ewma_alpha=0.3
        )
    )
    readings = [
        sensor.read(sample.clean_value, now=SimInstant(int(sample.at_s))) for sample in samples
    ]

    per_day = channel.channel.drift.get("per_day")
    walk = channel.channel.drift.get("sigma_per_sqrt_day")
    assert drift_stream(channel.channel, device) == f"sensor.temperature.{device}.drift"
    assert all(reading.plausible for reading in readings)
    assert all(sample.level == ambient for sample in samples)
    assert samples[0].drift == 0.0
    assert abs(samples[-1].drift) == pytest.approx(per_day * days, abs=5 * walk * math.sqrt(days))
    assert sensor.ewma_c == pytest.approx(ambient + samples[-1].drift, abs=1.0)
    assert not sensor.read(850.0, now=SimInstant(int(samples[-1].at_s) + 1)).plausible


# The two vocabularies the catalog repeats from the design documents.


def _section(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin + len(start))]


def test_the_fault_ids_are_the_ids_of_the_two_fault_tables():
    text = FAULT_DESIGN.read_text(encoding="utf-8")
    device = _section(text, "### C.4 ", "\n### ")
    process = _section(text, "### C.5 ", "\n### ")
    printed = re.findall(r"^\| (F-[A-Z]+-[A-Z]+) ", device + process, flags=re.MULTILINE)

    assert tuple(printed) == FAULT_CATALOG_IDS


def test_the_device_fault_names_are_the_modes_of_the_fault_mapping_table():
    text = IOT_DESIGN.read_text(encoding="utf-8")
    table = _section(text, "| Source phrase ", "\n\n")
    printed: list[str] = []
    for row in table.splitlines()[2:]:
        modes = row.strip().strip("|").split("|")[1]
        printed += re.findall(r"`([a-z0-9_]+)`", modes)
    schema = json.loads((REPO_ROOT / "schemas" / SENSOR_CATALOG_SCHEMA).read_text(encoding="utf-8"))
    declared = schema["$defs"]["entry"]["properties"]["device_faults"]["items"]["enum"]

    assert declared == printed


#: The C.4 ids the mapping table of 5.12 leaves out on purpose, each with the
#: design section that owns it.
NOT_OWNED_BY_THE_FLEET_SECTION = {
    "F-CV-OCCLUSION": "the computer-vision section",
    "F-SEC-RANSOM": "the IT and security section",
}


def test_inv_cat_6_every_device_and_network_fault_is_in_the_fault_mapping_table():
    faults = FAULT_DESIGN.read_text(encoding="utf-8")
    device = _section(faults, "### C.4 ", "\n### ")
    owned = re.findall(r"^\| (F-[A-Z]+-[A-Z]+) ", device, flags=re.MULTILINE)
    table = _section(IOT_DESIGN.read_text(encoding="utf-8"), "| Source phrase ", "\n\n")
    mapped = re.findall(r"F-[A-Z]+-[A-Z]+", table)

    assert sorted(set(owned) - set(mapped)) == sorted(NOT_OWNED_BY_THE_FLEET_SECTION)
    assert set(mapped) <= set(FAULT_CATALOG_IDS)


# INV-CAT-7.

# One device of every shipped type below one edge node, and the alias table
# its session assigns.
_DUMP = (
    "from twinflow.kernel import SimClock; "
    "from twinflow.rng import generator_for; "
    "from twinflow.sensors import CatalogDevice, CatalogEdgeNode, SparkplugIds, "
    "load_sensor_catalog; "
    "import sys; "
    "catalog = load_sensor_catalog(sys.argv[1]); "
    "print(repr(catalog.channel_bindings())); "
    "print(repr(catalog)); "
    "devices = [CatalogDevice(entry, SparkplugIds(group_id='twinflow:dc-01:conveyance', "
    "edge_node_id='line-01', device_id=entry.type_id.replace('_', '-')), "
    "lambda stream: generator_for(stream, base_seed=1)) for entry in catalog.entries]; "
    "node = CatalogEdgeNode('twinflow:dc-01:conveyance', 'line-01', devices, "
    "clock=SimClock(tick_hz=1000)); "
    "print(repr(node.session.alias_table()))"
)


def _dump_under(hash_seed: str) -> str:
    environment = {**os.environ, "PYTHONHASHSEED": hash_seed}
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _DUMP, str(CATALOG_ROOT)],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    )
    return done.stdout


def test_inv_cat_7_two_hash_seeds_load_the_same_catalog_in_the_same_order():
    first = _dump_under("0")

    # The binding order, the catalog, and the alias table, one line each.
    assert first.count("\n") == 3
    aliases = first.splitlines()[2]
    assert "('rtd-pt100', 'motor_temp_c')" in aliases
    assert "('vibration-velocity-iso', 'vibration_rms_mm_s')" in aliases
    assert first == _dump_under("1")
    assert first == _dump_under("4242")
