"""The offset a sensor model provisions is the bias a gauge study measures.

docs/design/variability-and-faults.md B.10 gives every device a unit offset,
drawn once and carried in every reading, and says why: unit-to-unit variation
is the gauge bias of a measurement system analysis, and it has to persist per
device to be measurable. The sensors package provisions the offset and the
LSS package estimates bias, and neither imports the other. This file sits at
the root because it holds the two together: readings sampled from a catalog
channel go into the studies of `twinflow.lss`, and the studies return the
offsets and the noise the channel was built with.

The channel is written for the test. No shipped catalog entry declares a
`unit_offset_sigma`, because B.11 fixes no value for one.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from twinflow.lss import GageStudy, bias_study, gage_rr
from twinflow.rng import generator_for
from twinflow.sensors import (
    BoundChannel,
    CatalogEntry,
    SampleContext,
    bind_channel,
    load_sensor_catalog,
    noise_stream,
    provision_unit_offsets,
    unit_offset_stream,
)

OFFSET_SIGMA = 0.4
NOISE_SIGMA = 0.35
SEED = 20260101

REGISTRY = """\
capabilities:
  - id: gauge_bias
    realised_by: "twinflow.lss.bias_study"
"""

# A lag of one second sampled every 10,000 s has settled at each sample, so
# the level is the reference the environment gives it and nothing else.
CATALOG = f"""\
- type_id: reference_probe
  display_name: A probe read against a reference
  category: industrial_equipment
  status: implemented
  phase: P3
  attaches_to: "*.*.*.bath"
  edge_tier_default: 0
  capability_unlocks:
    - gauge_bias
  channels:
    - channel_id: temperature
      measurand: temperature
      unit: "Cel"
      datatype: Double
      uns_parameter: bath_temp_c
      publish_policy: {{ kind: periodic, interval_s: 10000 }}
      signal_model:
        kind: first_order_lag
        params: {{ tau_s: 1 }}
        unit_offset_sigma: {OFFSET_SIGMA}
        baseline: {{ kind: environment }}
        noise: {{ kind: gaussian, sigma: {NOISE_SIGMA} }}
      drift: {{ kind: none, why: "a study is shorter than any drift" }}
      msa:
        repeatability_sigma: {NOISE_SIGMA}
        reproducibility_sigma: {OFFSET_SIGMA}
        msa_source: "the noise and the unit offset this test declares"
  device_faults:
    - link_flap
"""


@pytest.fixture(scope="module")
def probe(tmp_path_factory) -> CatalogEntry:
    root: Path = tmp_path_factory.mktemp("probe")
    sensors = root / "catalog" / "sensors"
    sensors.mkdir(parents=True)
    (root / "catalog" / "capabilities.yaml").write_text(REGISTRY, encoding="utf-8")
    (sensors / "industrial_equipment.yaml").write_text(CATALOG, encoding="utf-8")
    return load_sensor_catalog(sensors).entry("reference_probe")


def _device(probe: CatalogEntry, device: str) -> BoundChannel:
    """One provisioned device: its offset drawn from its own stream, then bound."""
    rng = generator_for(unit_offset_stream(device), base_seed=SEED)
    offset = provision_unit_offsets(probe, rng)["temperature"]
    return bind_channel(probe, "temperature", unit_offset=offset)


def _readings(channel: BoundChannel, device: str, references: list[float]) -> list[float]:
    """One reading of each reference in turn, far enough apart to have settled."""
    rng = generator_for(noise_stream(channel.channel, device), base_seed=SEED)
    contexts = [
        SampleContext(at_s=index * 10_000.0, environment=reference)
        for index, reference in enumerate(references)
    ]
    samples = channel.series(contexts, rng)
    assert [sample.level for sample in samples] == references
    return [sample.clean_value for sample in samples]


def test_a_bias_study_of_one_device_returns_the_offset_it_was_provisioned_with(probe):
    # 400 devices each read a 20 C reference 50 times. The 95% interval on a
    # device's bias holds its true offset for about 95% of the devices: with
    # 400 devices the share has a standard error near 1.1%, and the band is
    # three of them. No estimate is further out than five standard errors of
    # a 50-reading mean.
    devices, repeats, reference = 400, 50, 20.0
    held, worst, offsets = 0, 0.0, []
    for index in range(devices):
        name = f"probe-{index:03d}"
        channel = _device(probe, name)
        result = bias_study(_readings(channel, name, [reference] * repeats), reference)
        held += result.ci_lower <= channel.unit_offset <= result.ci_upper
        worst = max(worst, abs(result.bias - channel.unit_offset))
        offsets.append(channel.unit_offset)

    spread = math.sqrt(sum(value**2 for value in offsets) / devices)
    assert 0.92 <= held / devices <= 0.98
    assert worst < 5 * NOISE_SIGMA / math.sqrt(repeats)
    assert spread == pytest.approx(OFFSET_SIGMA, rel=0.1)


def test_a_crossed_study_with_devices_as_appraisers_separates_offset_from_noise(probe):
    # Eight devices each read ten references three times. The repeatability
    # is the channel's noise, on 160 degrees of freedom. The appraiser
    # variation is the spread of the eight offsets the devices carry, which
    # the model reports as ground truth, so the estimate is held to that
    # spread and not to the sigma eight draws only loosely show.
    references = [10.0 * part for part in range(1, 11)]
    parts, operators, values, offsets = [], [], [], []
    for index in range(8):
        name = f"probe-{index:03d}"
        channel = _device(probe, name)
        offsets.append(channel.unit_offset)
        order = [reference for reference in references for _ in range(3)]
        for reference, value in zip(order, _readings(channel, name, order), strict=True):
            parts.append(f"ref-{reference:g}")
            operators.append(name)
            values.append(value)

    result = gage_rr(GageStudy.from_columns(parts, operators, values))

    mean = sum(offsets) / len(offsets)
    carried = math.sqrt(sum((value - mean) ** 2 for value in offsets) / (len(offsets) - 1))
    assert (result.n_parts, result.n_operators, result.n_replicates) == (10, 8, 3)
    assert result.ev == pytest.approx(NOISE_SIGMA, rel=0.15)
    assert result.av == pytest.approx(carried, abs=0.1)
    assert result.av > result.ev / 2
