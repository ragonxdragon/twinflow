"""Measurement system analysis: the crossed Gage R and R study by ANOVA.

Design section 5.6.1 of docs/design/lss-engine.md. Parts and operators are
random and crossed, the design is balanced, and both F-test error terms are
implemented, because the published conventions disagree: the R SixSigma
documentation records that appendix A of the AIAG MSA manual, Montgomery, and
Minitab test the main effects against the part-by-operator interaction, while
the AIAG manual's own worked example tests them against repeatability.

Gates:

- VAL-GATE-SIM-001 checks that the confidence interval this module reports for
  each variance component covers the injected truth of a seeded generator at
  the binomial acceptance rate.
- VAL-GATE-MSA-001 and VAL-GATE-MSA-002 stay at ``specified``: their reference
  outputs are printed in the AIAG manual, which is sold rather than published,
  and on a Minitab page this project could not retrieve.

Every sum of squares is exact (see ``twinflow.lss._exact``); intervals on the
variance components are the modified large-sample (MLS) intervals of Ting,
Burdick, Graybill, Jeyaratnam, and Lu, "Confidence intervals on linear
combinations of variance components that are unrestricted in sign", Journal of
Statistical Computation and Simulation 35, 1990.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict
from scipy import stats

from twinflow.lss._exact import as_fraction
from twinflow.lss.errors import InsufficientDataError, LssError, UnbalancedDesignError

__all__ = [
    "AnovaRow",
    "GageMeasurement",
    "GageRRResult",
    "GageStudy",
    "MsaConfig",
    "VarianceComponent",
    "VarianceComponents",
    "gage_rr",
]


class GageMeasurement(BaseModel):
    model_config = ConfigDict(frozen=True)

    part: str
    operator: str
    replicate: int
    value: float


class VarianceComponents(BaseModel):
    """Variances, not standard deviations, of the four crossed-design sources."""

    model_config = ConfigDict(frozen=True)

    part: float
    operator: float
    interaction: float
    repeatability: float


class GageStudy(BaseModel):
    """A crossed gage study: every operator measures every part the same number of times."""

    model_config = ConfigDict(frozen=True)

    measurements: tuple[GageMeasurement, ...]
    tolerance: float | None = None
    process_variation: float | None = None
    ground_truth: VarianceComponents | None = None

    @classmethod
    def from_columns(
        cls,
        parts: Sequence[object],
        operators: Sequence[object],
        values: Sequence[float],
        *,
        tolerance: float | None = None,
        process_variation: float | None = None,
        ground_truth: VarianceComponents | None = None,
    ) -> GageStudy:
        """Build a study from three parallel columns; replicates are numbered per cell."""
        if not len(parts) == len(operators) == len(values):
            raise LssError("parts, operators, and values must have the same length")
        seen: dict[tuple[str, str], int] = {}
        rows = []
        for part, operator, value in zip(parts, operators, values, strict=True):
            key = (str(part), str(operator))
            seen[key] = seen.get(key, 0) + 1
            rows.append(
                GageMeasurement(
                    part=key[0], operator=key[1], replicate=seen[key], value=float(value)
                )
            )
        return cls(
            measurements=tuple(rows),
            tolerance=tolerance,
            process_variation=process_variation,
            ground_truth=ground_truth,
        )


class MsaConfig(BaseModel):
    """The ``msa:`` block of facility.yaml."""

    model_config = ConfigDict(frozen=True)

    error_term: Literal["interaction", "repeatability"] = "interaction"
    study_var_multiplier: float = 6.0
    #: Pool the interaction into repeatability when its p-value exceeds this.
    #: Set it to 1.0 to never pool.
    interaction_pool_alpha: float = 0.25
    ci_level: float = 0.95
    grr_pct_acceptable: float = 10.0
    grr_pct_marginal: float = 30.0


class AnovaRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Literal["part", "operator", "part_x_operator", "repeatability", "total"]
    df: int
    ss: float
    ms: float | None
    f: float | None
    p: float | None


class VarianceComponent(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    variance: float
    sd: float
    pct_contribution: float
    study_var: float
    pct_study_var: float
    pct_tolerance: float | None
    ci_lower: float | None
    ci_upper: float | None


class GageRRResult(BaseModel):
    """The ANOVA table, the variance components, and the verdict."""

    model_config = ConfigDict(frozen=True)

    method: Literal["anova"] = "anova"
    design: Literal["balanced"] = "balanced"
    n_parts: int
    n_operators: int
    n_replicates: int
    error_term: Literal["interaction", "repeatability"]
    interaction_p: float
    interaction_pooled: bool
    anova_table: tuple[AnovaRow, ...]
    components: tuple[VarianceComponent, ...]
    ev: float
    av: float
    interaction_sd: float
    grr: float
    pv: float
    tv: float
    pct_study_var: Mapping[str, float]
    pct_tolerance: Mapping[str, float]
    study_var_multiplier: float
    ndc: int
    verdict: Literal["acceptable", "marginal", "unacceptable"]
    negative_components_clamped: tuple[str, ...]
    ci_method: str = "modified_large_sample"
    ci_level: float


def _f_upper(alpha: float, df1: float, df2: float | None) -> float:
    """The F quantile with ``alpha`` above it; ``df2=None`` is the infinite-df limit."""
    if df2 is None:
        return float(stats.chi2.isf(alpha, df1)) / df1
    return float(stats.f.isf(alpha, df1, df2))


def _mls_difference(
    c1: float, ms1: float, df1: int, c2: float, ms2: float, df2: int, level: float
) -> tuple[float, float]:
    """MLS interval on ``c1 * E[MS1] - c2 * E[MS2]``, the Ting et al. (1990) form."""
    alpha = (1.0 - level) / 2.0
    g1 = 1.0 - 1.0 / _f_upper(alpha, df1, None)
    h1 = 1.0 / _f_upper(1.0 - alpha, df1, None) - 1.0
    g2 = 1.0 - 1.0 / _f_upper(alpha, df2, None)
    h2 = 1.0 / _f_upper(1.0 - alpha, df2, None) - 1.0
    f_hi = _f_upper(alpha, df1, df2)
    f_lo = _f_upper(1.0 - alpha, df1, df2)
    g12 = ((f_hi - 1.0) ** 2 - g1 * g1 * f_hi * f_hi - h2 * h2) / f_hi
    h12 = ((1.0 - f_lo) ** 2 - h1 * h1 * f_lo * f_lo - g2 * g2) / f_lo
    a, b = c1 * ms1, c2 * ms2
    estimate = a - b
    v_low = g1 * g1 * a * a + h2 * h2 * b * b + g12 * a * b
    v_high = h1 * h1 * a * a + g2 * g2 * b * b + h12 * a * b
    return estimate - math.sqrt(max(v_low, 0.0)), estimate + math.sqrt(max(v_high, 0.0))


def _chi_square_interval(ms: float, df: int, level: float) -> tuple[float, float]:
    alpha = (1.0 - level) / 2.0
    return ms / _f_upper(alpha, df, None), ms / _f_upper(1.0 - alpha, df, None)


def _cells(study: GageStudy) -> tuple[list[str], list[str], int, dict[tuple[str, str], list]]:
    parts = sorted({m.part for m in study.measurements})
    operators = sorted({m.operator for m in study.measurements})
    cells: dict[tuple[str, str], list[Fraction]] = {(p, o): [] for p in parts for o in operators}
    for m in study.measurements:
        cells[(m.part, m.operator)].append(as_fraction(m.value))
    counts = {len(values) for values in cells.values()}
    if len(counts) != 1:
        raise UnbalancedDesignError(
            f"cells hold {sorted(counts)} replicates; the ANOVA method here needs every "
            "operator to measure every part the same number of times"
        )
    replicates = counts.pop()
    if len(parts) < 2 or len(operators) < 2:
        raise InsufficientDataError("a crossed study needs at least two parts and two operators")
    if replicates < 2:
        raise InsufficientDataError("repeatability needs at least two replicates per cell")
    return parts, operators, replicates, cells


def gage_rr(study: GageStudy, cfg: MsaConfig | None = None) -> GageRRResult:
    """A crossed Gage R and R by the ANOVA method."""
    cfg = cfg or MsaConfig()
    parts, operators, r, cells = _cells(study)
    p, o = len(parts), len(operators)
    n = p * o * r
    cell_sum = {key: sum(values) for key, values in cells.items()}
    part_sum = {i: sum(cell_sum[(i, j)] for j in operators) for i in parts}
    op_sum = {j: sum(cell_sum[(i, j)] for i in parts) for j in operators}
    grand = sum(part_sum.values())
    correction = grand * grand / n
    ss_total = sum(v * v for values in cells.values() for v in values) - correction
    ss_part = sum(s * s for s in part_sum.values()) / (o * r) - correction
    ss_op = sum(s * s for s in op_sum.values()) / (p * r) - correction
    ss_cells = sum(s * s for s in cell_sum.values()) / r - correction
    ss_int = ss_cells - ss_part - ss_op
    ss_err = ss_total - ss_cells
    df_part, df_op = p - 1, o - 1
    df_int, df_err = df_part * df_op, p * o * (r - 1)
    ms_part = float(ss_part / df_part)
    ms_op = float(ss_op / df_op)
    ms_int = float(ss_int / df_int)
    ms_err = float(ss_err / df_err)
    if ms_err <= 0:
        raise InsufficientDataError("every replicate agrees exactly, so repeatability is zero")
    f_int = ms_int / ms_err
    p_int = float(stats.f.sf(f_int, df_int, df_err))
    pooled = p_int > cfg.interaction_pool_alpha
    level = cfg.ci_level

    if pooled:
        df_pool = df_int + df_err
        ms_pool = float((ss_int + ss_err) / df_pool)
        f_part, f_op = ms_part / ms_pool, ms_op / ms_pool
        table = (
            AnovaRow(
                source="part",
                df=df_part,
                ss=float(ss_part),
                ms=ms_part,
                f=f_part,
                p=float(stats.f.sf(f_part, df_part, df_pool)),
            ),
            AnovaRow(
                source="operator",
                df=df_op,
                ss=float(ss_op),
                ms=ms_op,
                f=f_op,
                p=float(stats.f.sf(f_op, df_op, df_pool)),
            ),
            AnovaRow(
                source="repeatability",
                df=df_pool,
                ss=float(ss_int + ss_err),
                ms=ms_pool,
                f=None,
                p=None,
            ),
            AnovaRow(source="total", df=n - 1, ss=float(ss_total), ms=None, f=None, p=None),
        )
        raw = {
            "repeatability": ms_pool,
            "interaction": 0.0,
            "operator": (ms_op - ms_pool) / (p * r),
            "part": (ms_part - ms_pool) / (o * r),
        }
        intervals = {
            "repeatability": _chi_square_interval(ms_pool, df_pool, level),
            "interaction": None,
            "operator": _mls_difference(
                1 / (p * r), ms_op, df_op, 1 / (p * r), ms_pool, df_pool, level
            ),
            "part": _mls_difference(
                1 / (o * r), ms_part, df_part, 1 / (o * r), ms_pool, df_pool, level
            ),
        }
    else:
        denominator, df_den = (
            (ms_int, df_int) if cfg.error_term == "interaction" else (ms_err, df_err)
        )
        f_part, f_op = ms_part / denominator, ms_op / denominator
        table = (
            AnovaRow(
                source="part",
                df=df_part,
                ss=float(ss_part),
                ms=ms_part,
                f=f_part,
                p=float(stats.f.sf(f_part, df_part, df_den)),
            ),
            AnovaRow(
                source="operator",
                df=df_op,
                ss=float(ss_op),
                ms=ms_op,
                f=f_op,
                p=float(stats.f.sf(f_op, df_op, df_den)),
            ),
            AnovaRow(
                source="part_x_operator", df=df_int, ss=float(ss_int), ms=ms_int, f=f_int, p=p_int
            ),
            AnovaRow(
                source="repeatability", df=df_err, ss=float(ss_err), ms=ms_err, f=None, p=None
            ),
            AnovaRow(source="total", df=n - 1, ss=float(ss_total), ms=None, f=None, p=None),
        )
        raw = {
            "repeatability": ms_err,
            "interaction": (ms_int - ms_err) / r,
            "operator": (ms_op - ms_int) / (p * r),
            "part": (ms_part - ms_int) / (o * r),
        }
        intervals = {
            "repeatability": _chi_square_interval(ms_err, df_err, level),
            "interaction": _mls_difference(1 / r, ms_int, df_int, 1 / r, ms_err, df_err, level),
            "operator": _mls_difference(
                1 / (p * r), ms_op, df_op, 1 / (p * r), ms_int, df_int, level
            ),
            "part": _mls_difference(
                1 / (o * r), ms_part, df_part, 1 / (o * r), ms_int, df_int, level
            ),
        }

    clamped = tuple(name for name in ("part", "operator", "interaction") if raw[name] < 0)
    var = {name: max(value, 0.0) for name, value in raw.items()}
    var["reproducibility"] = var["operator"] + var["interaction"]
    var["grr"] = var["repeatability"] + var["reproducibility"]
    var["total"] = var["grr"] + var["part"]
    sd = {name: math.sqrt(value) for name, value in var.items()}
    k = cfg.study_var_multiplier
    tv_basis = sd["total"] if study.process_variation is None else study.process_variation
    order = ("grr", "repeatability", "reproducibility", "operator", "interaction", "part", "total")
    components = []
    pct_sv: dict[str, float] = {}
    pct_tol: dict[str, float] = {}
    for name in order:
        pct_sv[name] = 100.0 * sd[name] / tv_basis
        if study.tolerance is not None:
            pct_tol[name] = 100.0 * k * sd[name] / study.tolerance
        interval = intervals.get(name)
        components.append(
            VarianceComponent(
                source=name,
                variance=var[name],
                sd=sd[name],
                pct_contribution=100.0 * var[name] / var["total"],
                study_var=k * sd[name],
                pct_study_var=pct_sv[name],
                pct_tolerance=pct_tol.get(name),
                ci_lower=None if interval is None else max(interval[0], 0.0),
                ci_upper=None if interval is None else max(interval[1], 0.0),
            )
        )
    grr_pct = pct_sv["grr"]
    if grr_pct < cfg.grr_pct_acceptable:
        verdict: Literal["acceptable", "marginal", "unacceptable"] = "acceptable"
    elif grr_pct <= cfg.grr_pct_marginal:
        verdict = "marginal"
    else:
        verdict = "unacceptable"
    ndc = math.floor(1.41 * sd["part"] / sd["grr"]) if sd["grr"] > 0 else 0
    return GageRRResult(
        n_parts=p,
        n_operators=o,
        n_replicates=r,
        error_term=cfg.error_term,
        interaction_p=p_int,
        interaction_pooled=pooled,
        anova_table=table,
        components=tuple(components),
        ev=sd["repeatability"],
        av=sd["reproducibility"],
        interaction_sd=sd["interaction"],
        grr=sd["grr"],
        pv=sd["part"],
        tv=sd["total"],
        pct_study_var=pct_sv,
        pct_tolerance=pct_tol,
        study_var_multiplier=k,
        ndc=ndc,
        verdict=verdict,
        negative_components_clamped=clamped,
        ci_level=level,
    )
