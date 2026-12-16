"""Gate VAL-GATE-SIM-001: gage study variance-component intervals cover the injected truth.

Truth source: ``twinflow.lss.testing.gage_study_generator``, a balanced crossed
study of 10 parts, 3 operators, and 3 replicates with injected standard
deviations part 2.0, operator 0.5, interaction 0.3, and repeatability 0.4 about
a process mean of 50, drawn from the named stream ``lss.testing.gage_study`` of
a ``StreamRegistry`` at base seeds 0 to 99.

The engine's 95 percent interval for each variance component must cover the
injected variance in at least 91 of the 100 runs. The threshold is the exact
one-sided binomial acceptance region at n = 100 and p = 0.95: P(X <= 90) =
0.0282 rejects and P(X <= 91) = 0.0631 accepts, and
``test_the_threshold_is_the_binomial_acceptance_region`` recomputes both.

Interaction pooling is off for this gate (``interaction_pool_alpha=1.0``), so
every run reports an interval for every one of the four components; a pooled
run has no interaction interval to score.

Null model: an interval of the same width centered on the grand mean of the
study's observations, which covers a variance only by coincidence. Noise
floor: the seed-to-seed standard deviation of each estimated variance
component over the same 100 seeds. Both are published in
fixtures/gage_sim_001_measured.json, with the observed coverage counts, and the
test fails when a fresh run disagrees with that record. Regenerate it with
``uv run python packages/twinflow-lss/tests/test_validation_gage_sim.py --write``.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest
from scipy.stats import binom

from twinflow.lss.core import summarize
from twinflow.lss.msa import MsaConfig, gage_rr
from twinflow.lss.testing import gage_study_generator
from twinflow.rng import StreamRegistry

RECORD = Path(__file__).resolve().parent / "fixtures" / "gage_sim_001_measured.json"
SEEDS = range(100)
SIGMAS = {"part": 2.0, "operator": 0.5, "interaction": 0.3, "repeatability": 0.4}
THRESHOLD = 91
COMPONENTS = ("part", "operator", "interaction", "repeatability")


def measure() -> dict:
    truth = {name: sigma**2 for name, sigma in SIGMAS.items()}
    cfg = MsaConfig(interaction_pool_alpha=1.0)
    covered = dict.fromkeys(COMPONENTS, 0)
    null_covered = dict.fromkeys(COMPONENTS, 0)
    estimates: dict[str, list[float]] = {name: [] for name in COMPONENTS}
    for seed in SEEDS:
        study = gage_study_generator(
            StreamRegistry(base_seed=seed),
            n_parts=10,
            n_operators=3,
            n_replicates=3,
            sigma_part=SIGMAS["part"],
            sigma_operator=SIGMAS["operator"],
            sigma_interaction=SIGMAS["interaction"],
            sigma_repeatability=SIGMAS["repeatability"],
            mean=50.0,
        )
        result = gage_rr(study, cfg)
        grand_mean = summarize([m.value for m in study.measurements]).mean
        by_source = {component.source: component for component in result.components}
        for name in COMPONENTS:
            component = by_source[name]
            estimates[name].append(component.variance)
            assert component.ci_lower is not None and component.ci_upper is not None, name
            if component.ci_lower <= truth[name] <= component.ci_upper:
                covered[name] += 1
            half_width = (component.ci_upper - component.ci_lower) / 2.0
            if abs(truth[name] - grand_mean) <= half_width:
                null_covered[name] += 1
    return {
        "gate": "VAL-GATE-SIM-001",
        "design": {"parts": 10, "operators": 3, "replicates": 3, "mean": 50.0},
        "injected_sd": SIGMAS,
        "seeds": [SEEDS.start, SEEDS.stop - 1],
        "ci_level": 0.95,
        "ci_method": "modified_large_sample",
        "threshold": THRESHOLD,
        "coverage": covered,
        "null_model_coverage": null_covered,
        "noise_floor_sd": {
            name: float(f"{summarize(values).sd:.6g}") for name, values in estimates.items()
        },
        "mean_estimate": {
            name: float(f"{summarize(values).mean:.6g}") for name, values in estimates.items()
        },
    }


@pytest.fixture(scope="module")
def measured() -> dict:
    return measure()


def test_sim_001_every_component_interval_covers_the_truth(measured: dict) -> None:
    for name in COMPONENTS:
        assert measured["coverage"][name] >= THRESHOLD, (name, measured["coverage"])


def test_sim_001_the_engine_beats_the_null_model(measured: dict) -> None:
    for name in COMPONENTS:
        assert measured["coverage"][name] > measured["null_model_coverage"][name], name


def test_sim_001_the_published_record_is_what_the_code_measures(measured: dict) -> None:
    """The observed counts are published whatever they are, and stay true."""
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    assert record["coverage"] == measured["coverage"]
    assert record["null_model_coverage"] == measured["null_model_coverage"]
    for key in ("noise_floor_sd", "mean_estimate"):
        for name in COMPONENTS:
            assert math.isclose(record[key][name], measured[key][name], rel_tol=1e-5), (key, name)
    assert {k: v for k, v in record.items() if k not in ("coverage", "null_model_coverage",
            "noise_floor_sd", "mean_estimate")} == {
        k: v for k, v in measured.items() if k not in ("coverage", "null_model_coverage",
            "noise_floor_sd", "mean_estimate")
    }  # fmt: skip


def test_the_threshold_is_the_binomial_acceptance_region() -> None:
    assert f"{binom.cdf(90, 100, 0.95):.4f}" == "0.0282"
    assert f"{binom.cdf(91, 100, 0.95):.4f}" == "0.0631"


if __name__ == "__main__":
    if "--write" in sys.argv:
        RECORD.write_text(json.dumps(measure(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        print(json.dumps(measure(), indent=2, sort_keys=True))
