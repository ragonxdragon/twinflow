"""Process capability against configured spec limits.

Design section 5.5 of docs/design/lss-engine.md. The order is enforced:
stability first, then normality, then the indices, the sigma level and DPMO,
the Cpk interval, and the three-band verdict.

Gates:

- VAL-GATE-EHB-002 checks ``capability_indices`` against the e-Handbook 6.1.6
  capability example (USL 20, LSL 8, mean 16, s 2), and checks that the mean
  and standard deviation ``capability`` feeds into the indices reach 13 digits
  against the NIST StRD univariate sets.

Pp, Ppk, the sigma level, and DPMO have no published worked value in that
example. They are computed and returned, and ROADMAP.md section 7 lists them
among the open questions until a retrievable published example exists.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator
from scipy.stats import norm

from twinflow.lss.core import summarize
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.hypothesis import NormalityCheck, anderson_darling
from twinflow.lss.spc import CONSTANTS, ControlChart, LimitPolicy, select_chart

__all__ = [
    "CapabilityConfig",
    "CapabilityIndices",
    "CapabilityResult",
    "CpkInterval",
    "PpmRow",
    "PpmTable",
    "SpecLimits",
    "capability",
    "capability_indices",
    "dpmo",
    "sigma_level",
]


class SpecLimits(BaseModel):
    """Specification limits for one metric, and where they came from."""

    model_config = ConfigDict(frozen=True)

    metric: str = ""
    lsl: float | None = None
    usl: float | None = None
    target: float | None = None
    unit: str = ""
    derivation: str = ""

    @model_validator(mode="after")
    def _ordered(self) -> SpecLimits:
        if self.lsl is None and self.usl is None:
            raise LssError("a spec needs at least one of lsl and usl")
        if self.lsl is not None and self.usl is not None and not self.lsl < self.usl:
            raise LssError(f"lsl {self.lsl} must be below usl {self.usl}")
        if self.target is not None:
            if self.lsl is not None and self.target < self.lsl:
                raise LssError(f"target {self.target} is below lsl {self.lsl}")
            if self.usl is not None and self.target > self.usl:
                raise LssError(f"target {self.target} is above usl {self.usl}")
        return self


class CapabilityConfig(BaseModel):
    """The ``capability:`` block of facility.yaml."""

    model_config = ConfigDict(frozen=True)

    subgroup_size: int = 1
    within_estimator: Literal["mr_d2", "rbar_d2", "sbar_c4", "pooled_sd"] | None = None
    sigma_shift: float = 1.5
    cpk_target: float = 1.33
    confidence: float = 0.95
    require_stability: bool = True
    stability_rules: tuple[str, ...] = ("we.1", "we.2", "nelson.1", "nelson.2")
    normality_alpha: float = 0.05


class CapabilityIndices(BaseModel):
    """Indices for one sigma. A one-sided spec leaves the two-sided ones None."""

    model_config = ConfigDict(frozen=True)

    sigma: float
    cp: float | None
    cpk: float
    cpu: float | None
    cpl: float | None
    k: float | None
    cpm: float | None


class PpmRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    below_lsl: float
    above_usl: float
    total: float


class PpmTable(BaseModel):
    """Parts per million out of spec: observed, expected within, expected overall."""

    model_config = ConfigDict(frozen=True)

    observed: PpmRow
    expected_within: PpmRow
    expected_overall: PpmRow


class CpkInterval(BaseModel):
    model_config = ConfigDict(frozen=True)

    lower: float
    upper: float
    level: float
    method: str = "bissell_1990"


class CapabilityResult(BaseModel):
    """Every capability figure design section 3.3 names, with the convention in words."""

    model_config = ConfigDict(frozen=True)

    spec: SpecLimits
    n: int
    mean: float
    sigma_within: float
    sigma_within_method: str
    sigma_overall: float
    cp: float | None
    cpk: float
    cpu: float | None
    cpl: float | None
    cpm: float | None
    pp: float | None
    ppk: float
    ppu: float | None
    ppl: float | None
    z_bench_within: float
    z_bench_overall: float
    sigma_level_z_within: float
    sigma_level_z_overall: float
    sigma_level_shifted: float
    sigma_shift_applied: float
    sigma_level_convention: str
    ppm: PpmTable
    cpk_ci: CpkInterval
    cpk_target: float
    n_required: int | None
    normality: NormalityCheck | None
    transform: Literal["none"] = "none"
    stability: Literal["stable", "unstable", "not_checked"]
    stability_rules: tuple[str, ...]
    stability_violations: tuple[str, ...]
    verdict: Literal["capable", "unproven", "shortfall"]


def capability_indices(mean: float, sigma: float, spec: SpecLimits) -> CapabilityIndices:
    """Cp, Cpk, Cpu, Cpl, k, and Cpm for one mean and one sigma.

    The formulas are the e-Handbook 6.1.6 ones: ``Cp = (USL - LSL) / 6s``,
    ``Cpu = (USL - mean) / 3s``, ``Cpl = (mean - LSL) / 3s``,
    ``Cpk = min(Cpu, Cpl)``, ``k = |m - mean| / ((USL - LSL) / 2)`` with ``m``
    the spec midpoint, and ``Cpm = (USL - LSL) / (6 sqrt(s^2 + (mean - T)^2))``.
    """
    if not sigma > 0:
        raise LssError(f"sigma must be positive, got {sigma}")
    cpu = (spec.usl - mean) / (3.0 * sigma) if spec.usl is not None else None
    cpl = (mean - spec.lsl) / (3.0 * sigma) if spec.lsl is not None else None
    cp = k = cpm = None
    if spec.usl is not None and spec.lsl is not None:
        width = spec.usl - spec.lsl
        cp = width / (6.0 * sigma)
        midpoint = (spec.usl + spec.lsl) / 2.0
        k = abs(midpoint - mean) / (width / 2.0)
        if spec.target is not None:
            cpm = width / (6.0 * math.sqrt(sigma * sigma + (mean - spec.target) ** 2))
    cpk = min(value for value in (cpu, cpl) if value is not None)
    return CapabilityIndices(sigma=sigma, cp=cp, cpk=cpk, cpu=cpu, cpl=cpl, k=k, cpm=cpm)


def dpmo(z_bench: float) -> float:
    """Defects per million opportunities at a benchmark Z: ``(1 - Phi(z)) * 1e6``."""
    return float(norm.sf(z_bench)) * 1e6


def sigma_level(dpmo_value: float, shift: float = 1.5) -> float:
    """The quoted sigma level of a long-term DPMO: ``Phi^-1(1 - dpmo/1e6) + shift``.

    With the conventional 1.5 shift, 3.4 DPMO quotes as six sigma, because a
    long-term Z of 4.5 plus 1.5 is 6. Pass ``shift=0`` for the unshifted Z.
    """
    if not 0.0 < dpmo_value < 1e6:
        raise LssError(f"dpmo must lie strictly between 0 and 1e6, got {dpmo_value}")
    return float(norm.isf(dpmo_value / 1e6)) + shift


def _tails(mean: float, sigma: float, spec: SpecLimits) -> tuple[float, float]:
    below = float(norm.cdf((spec.lsl - mean) / sigma)) if spec.lsl is not None else 0.0
    above = float(norm.sf((spec.usl - mean) / sigma)) if spec.usl is not None else 0.0
    return below, above


def _z_bench(below: float, above: float) -> float:
    total = below + above
    if total <= 0.0:
        return math.inf
    return float(norm.isf(total))


def _bissell(cpk: float, n: int, z: float) -> tuple[float, float]:
    half = z * math.sqrt(1.0 / (9.0 * n) + cpk * cpk / (2.0 * (n - 1)))
    return cpk - half, cpk + half


def _n_required(cpk: float, target: float, z: float, n: int) -> int | None:
    """Smallest n whose Bissell lower bound clears the target at this Cpk, if any."""
    if cpk <= target:
        return None
    for candidate in range(max(n, 2), 1_000_001):
        if _bissell(cpk, candidate, z)[0] >= target:
            return candidate
    return None


def capability(
    sample: Sequence[float] | Sequence[Sequence[float]],
    spec: SpecLimits,
    cfg: CapabilityConfig | None = None,
) -> CapabilityResult:
    """A full capability study of one sample against one spec.

    ``sample`` is a flat sequence when ``cfg.subgroup_size`` is 1 and a
    sequence of subgroups otherwise. Within sigma comes from the moving range
    (n = 1), the average range (n up to 8), or the average standard deviation,
    unless ``cfg.within_estimator`` names one. Overall sigma is the sample
    standard deviation of every value.
    """
    cfg = cfg or CapabilityConfig()
    n_sub = cfg.subgroup_size
    if n_sub == 1:
        values = [float(v) for v in sample]  # type: ignore[arg-type]
        groups = None
    else:
        groups = [[float(v) for v in group] for group in sample]  # type: ignore[union-attr]
        if any(len(group) != n_sub for group in groups):
            raise LssError(f"every subgroup must hold {n_sub} values")
        values = [v for group in groups for v in group]
    if len(values) < 2:
        raise InsufficientDataError("capability needs at least two values")
    overall = summarize(values)
    mean = overall.mean
    sigma_overall = overall.sd or 0.0
    method = cfg.within_estimator
    if groups is None:
        method = method or "mr_d2"
        if method != "mr_d2":
            raise LssError(f"{method} needs subgroups; individual values use mr_d2")
        moving = [abs(values[i] - values[i - 1]) for i in range(1, len(values))]
        sigma_within = summarize(moving).mean / CONSTANTS.d2(2)
    else:
        method = method or ("rbar_d2" if n_sub <= 8 else "sbar_c4")
        if method == "rbar_d2":
            sigma_within = summarize([max(g) - min(g) for g in groups]).mean / CONSTANTS.d2(n_sub)
        elif method == "sbar_c4":
            sds = [summarize(g).sd or 0.0 for g in groups]
            sigma_within = summarize(sds).mean / CONSTANTS.c4(n_sub)
        elif method == "pooled_sd":
            variances = [summarize(g).variance or 0.0 for g in groups]
            sigma_within = math.sqrt(summarize(variances).mean)
        else:
            raise LssError(f"{method} does not apply to subgroups")
    if not (sigma_within > 0 and sigma_overall > 0):
        raise InsufficientDataError("the sample has no variation, so no index is defined")

    within = capability_indices(mean, sigma_within, spec)
    long_term = capability_indices(mean, sigma_overall, spec)
    below_w, above_w = _tails(mean, sigma_within, spec)
    below_o, above_o = _tails(mean, sigma_overall, spec)
    z_within = _z_bench(below_w, above_w)
    z_overall = _z_bench(below_o, above_o)
    n = len(values)
    observed_below = sum(1 for v in values if spec.lsl is not None and v < spec.lsl)
    observed_above = sum(1 for v in values if spec.usl is not None and v > spec.usl)
    ppm = PpmTable(
        observed=PpmRow(
            below_lsl=observed_below / n * 1e6,
            above_usl=observed_above / n * 1e6,
            total=(observed_below + observed_above) / n * 1e6,
        ),
        expected_within=PpmRow(
            below_lsl=below_w * 1e6, above_usl=above_w * 1e6, total=(below_w + above_w) * 1e6
        ),
        expected_overall=PpmRow(
            below_lsl=below_o * 1e6, above_usl=above_o * 1e6, total=(below_o + above_o) * 1e6
        ),
    )
    z_ci = float(norm.isf((1.0 - cfg.confidence) / 2.0))
    lower, upper = _bissell(within.cpk, n, z_ci)
    cpk_ci = CpkInterval(lower=lower, upper=upper, level=cfg.confidence)
    if lower >= cfg.cpk_target:
        verdict: Literal["capable", "unproven", "shortfall"] = "capable"
    elif upper >= cfg.cpk_target:
        verdict = "unproven"
    else:
        verdict = "shortfall"

    normality = None
    if n >= 3:
        check = anderson_darling(values)
        normality = check.model_copy(
            update={"verdict": "accept" if check.p_value > cfg.normality_alpha else "reject"}
        )

    stability: Literal["stable", "unstable", "not_checked"] = "not_checked"
    fired: tuple[str, ...] = ()
    if cfg.require_stability:
        chart_spec = select_chart("continuous", n_sub)
        chart = ControlChart(chart_spec, LimitPolicy(min_subgroups=2, min_points_individuals=2))
        series = values if groups is None else groups
        fit = chart.fit(series)
        violations = chart.evaluate(series, fit)
        fired = tuple(sorted({v.rule_id for v in violations} & set(cfg.stability_rules)))
        stability = "unstable" if fired else "stable"

    return CapabilityResult(
        spec=spec,
        n=n,
        mean=mean,
        sigma_within=sigma_within,
        sigma_within_method=method,
        sigma_overall=sigma_overall,
        cp=within.cp,
        cpk=within.cpk,
        cpu=within.cpu,
        cpl=within.cpl,
        cpm=within.cpm,
        pp=long_term.cp,
        ppk=long_term.cpk,
        ppu=long_term.cpu,
        ppl=long_term.cpl,
        z_bench_within=z_within,
        z_bench_overall=z_overall,
        sigma_level_z_within=z_within,
        sigma_level_z_overall=z_overall,
        sigma_level_shifted=z_overall + cfg.sigma_shift,
        sigma_shift_applied=cfg.sigma_shift,
        sigma_level_convention=(
            "sigma_level_shifted is the long-term benchmark Z plus a "
            f"{cfg.sigma_shift:g} sigma shift, the convention under which a long-term Z of "
            "4.5 is quoted as six sigma; the two z fields are unshifted"
        ),
        ppm=ppm,
        cpk_ci=cpk_ci,
        cpk_target=cfg.cpk_target,
        n_required=_n_required(within.cpk, cfg.cpk_target, z_ci, n)
        if verdict == "unproven"
        else None,
        normality=normality,
        stability=stability,
        stability_rules=cfg.stability_rules,
        stability_violations=fired,
        verdict=verdict,
    )
