"""Behavior of the capability study beyond the published example."""

from __future__ import annotations

import math

import pytest

from twinflow.lss.capability import (
    CapabilityConfig,
    SpecLimits,
    capability,
    capability_indices,
    dpmo,
    sigma_level,
)
from twinflow.lss.findings import FindingKind, SubjectRef, capability_findings


def _sample(n: int = 200, mean: float = 10.0, spread: float = 1.0) -> list[float]:
    # A deterministic, roughly normal, in-control sample: sums of a fixed sequence.
    return [mean + spread * (((i * 37) % 101) / 101 + ((i * 53) % 97) / 97 - 1.0) * 2.4
            for i in range(n)]  # fmt: skip


def test_sigma_level_quotes_six_for_a_long_term_z_of_4_5() -> None:
    assert dpmo(4.5) == pytest.approx(3.3976731, rel=1e-6)
    assert sigma_level(dpmo(4.5)) == pytest.approx(6.0, abs=1e-9)
    assert sigma_level(dpmo(4.5), shift=0.0) == pytest.approx(4.5, abs=1e-9)


def test_a_one_sided_spec_yields_only_its_index() -> None:
    indices = capability_indices(10.0, 1.0, SpecLimits(usl=13.0))
    assert indices.cp is None and indices.cpl is None
    assert indices.cpk == indices.cpu == pytest.approx(1.0)


def test_spec_limits_validate_their_order() -> None:
    with pytest.raises(ValueError, match="must be below"):
        SpecLimits(lsl=5.0, usl=4.0)
    with pytest.raises(ValueError):
        SpecLimits()


def test_cpk_never_exceeds_cp_and_pp_over_cp_is_the_sigma_ratio() -> None:
    result = capability(_sample(), SpecLimits(lsl=6.0, usl=15.0))
    assert result.cp is not None and result.cpk is not None and result.pp is not None
    assert result.cpk <= result.cp
    assert result.cp / result.pp == pytest.approx(
        result.sigma_overall / result.sigma_within, rel=1e-12
    )
    assert result.ppm.expected_overall.total == pytest.approx(
        result.ppm.expected_overall.below_lsl + result.ppm.expected_overall.above_usl
    )


def test_the_three_verdict_bands() -> None:
    wide = capability(_sample(), SpecLimits(lsl=0.0, usl=20.0))
    assert wide.verdict == "capable"
    narrow = capability(_sample(), SpecLimits(lsl=8.5, usl=11.5))
    assert narrow.verdict == "shortfall"
    straddling = capability(_sample(n=12), SpecLimits(lsl=6.2, usl=13.8))
    assert straddling.verdict == "unproven"
    assert straddling.n_required is None  # point Cpk below target: no n clears it
    promising = capability(_sample(n=12), SpecLimits(lsl=5.0, usl=15.0))
    assert promising.verdict == "unproven"
    assert promising.n_required is not None and promising.n_required > 12


def test_an_unstable_process_raises_its_own_finding() -> None:
    shifted = _sample(100) + [v + 6.0 for v in _sample(100)]
    result = capability(shifted, SpecLimits(lsl=0.0, usl=30.0))
    assert result.stability == "unstable"
    subject = SubjectRef(type="metric", value="station.scan.cycle_time_s")
    kinds = {f.kind for f in capability_findings(result, run_id="run-1", subject=subject)}
    assert FindingKind.CAPABILITY_ON_UNSTABLE_PROCESS in kinds
    assert FindingKind.CAPABILITY_SHORTFALL not in kinds


def test_subgroups_use_the_average_range() -> None:
    values = _sample(100)
    groups = [values[i : i + 5] for i in range(0, 100, 5)]
    result = capability(groups, SpecLimits(lsl=5.0, usl=15.0), CapabilityConfig(subgroup_size=5))
    assert result.sigma_within_method == "rbar_d2"
    assert math.isfinite(result.cpk)
