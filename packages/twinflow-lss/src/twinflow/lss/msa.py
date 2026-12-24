"""Measurement system analysis: Gage R and R, and bias, linearity, and stability studies.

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

``bias_study`` and ``linearity_study`` are design sections 5.6.3 and 5.6.4.
Gate VG-MSA-07 names the gage linearity example of the AIAG manual, which was
not read, so that gate stays open. The tests check the two another way: an
example of each worked by hand, agreement with scipy, the certified values of
the NIST Norris dataset for the line, and measured false alarm and detection
counts on seeded studies. Choices the design leaves open:

- The design gives two signatures with no arguments and no fields.
  ``BiasResult``, ``LinearityPoint``, and ``LinearityResult`` are this
  module's.
- ``%Bias`` is read as ``100 * abs(bias) / process_variation``. The caller
  supplies the process variation, and nothing here derives it.
- The design writes ``%Linearity = abs(slope) * process_variation``. That
  product is in the unit of the measurement, so it is reported as
  ``linearity``. ``pct_linearity`` is ``100 * abs(slope)``, the same quantity
  as a percent of the process variation.
- Every reading is one point of the regression, so the tests of the line are
  on ``n - 2`` degrees of freedom with ``n`` the number of readings.
- The fitted band is the interval for the mean bias at a reference value. It
  is narrower than an interval for one new reading.
- The design says the regression is the core that VG-NUM-03 gates. The line
  has one predictor, so it comes in closed form from exact sums, and the
  tests hold it to ``least_squares`` and to Norris.
- Neither study builds a finding. ``significant`` is the verdict that the
  finding kinds ``MSA_BIAS_SIGNIFICANT`` and ``MSA_LINEARITY_SIGNIFICANT``
  name.

``stability_study`` is design section 5.6.5, which names no gate. It is the
X-bar and R chart of ``twinflow.lss.spc`` fitted on the study's own subgroups
and read against that fit, so the limits and the rules are the chart's and
the chart's gates cover them. Choices the design leaves open:

- The verdict follows the rule ids that decide a capability study's
  stability: ``we.1``, ``we.2``, ``nelson.1``, and ``nelson.2``. A range
  outside the range chart's limits also makes the study unstable. Every
  violation is returned, whichever rules decide.
- The limits come from the subgroups they judge. Of 250 seeded studies of 30
  stable occasions, the study calls 62 unstable, so one unstable verdict is
  weak evidence of a drifting device.
- The chart's limit policy refuses fewer than 25 subgroups unless the caller
  passes another policy.
- The study builds no finding.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict
from scipy import stats

from twinflow.lss._exact import as_fraction, sqrt_fraction
from twinflow.lss.errors import InsufficientDataError, LssError, UnbalancedDesignError
from twinflow.lss.spc import (
    RULE_SETS,
    ChartFit,
    ChartSpec,
    ControlChart,
    LimitPolicy,
    Violation,
)

__all__ = [
    "AnovaRow",
    "BiasResult",
    "GageMeasurement",
    "GageRRResult",
    "GageStudy",
    "LinearityPoint",
    "LinearityResult",
    "MsaConfig",
    "StabilityResult",
    "VarianceComponent",
    "VarianceComponents",
    "bias_study",
    "gage_rr",
    "linearity_study",
    "stability_study",
]

#: The design asks for at least five reference parts across the operating range.
_MIN_LINEARITY_REFERENCES = 5
#: A range needs two readings.
_MIN_SUBGROUP_SIZE = 2
#: The rules that decide a capability study's stability, design section 5.5.
_STABILITY_RULES = ("we.1", "we.2", "nelson.1", "nelson.2")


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


class BiasResult(BaseModel):
    """The bias of repeated readings of one reference part, with its t test."""

    model_config = ConfigDict(frozen=True)

    reference: float
    n: int
    mean: float
    #: The mean of the readings minus the reference value.
    bias: float
    #: The sample standard deviation of the readings, on ``n - 1``.
    sd: float
    standard_error: float
    #: None when every reading is equal, because the standard error is then zero.
    t: float | None
    df: int
    p: float
    ci_lower: float
    ci_upper: float
    ci_level: float
    process_variation: float | None
    #: ``100 * abs(bias) / process_variation``, or None with no process variation.
    pct_bias: float | None
    #: True when the interval on the bias excludes zero.
    significant: bool


class LinearityPoint(BaseModel):
    """One reference value of a linearity study, with the fitted band there."""

    model_config = ConfigDict(frozen=True)

    reference: float
    n: int
    mean_bias: float
    fitted_bias: float
    band_lower: float
    band_upper: float


class LinearityResult(BaseModel):
    """The line of bias against reference value, with its tests and its band."""

    model_config = ConfigDict(frozen=True)

    n: int
    n_references: int
    slope: float
    slope_se: float
    #: None when the line fits every reading exactly.
    slope_t: float | None
    slope_p: float
    intercept: float
    intercept_se: float
    intercept_t: float | None
    intercept_p: float
    residual_sd: float
    df_residual: int
    r_squared: float | None
    ci_level: float
    process_variation: float | None
    #: ``abs(slope) * process_variation``, or None with no process variation.
    linearity: float | None
    #: ``100 * abs(slope)``: the linearity as a percent of any process variation.
    pct_linearity: float
    points: tuple[LinearityPoint, ...]
    #: True when the slope's p-value is below ``1 - ci_level``.
    significant: bool


def _process_variation(value: float | None) -> float | None:
    if value is None:
        return None
    exact = as_fraction(value)
    if exact <= 0:
        raise LssError(f"the process variation must be above zero, got {value!r}")
    return float(exact)


def _t_test(estimate: float, se: float, df: int) -> tuple[float | None, float]:
    """The t value and two-sided p of an estimate, with the zero-error case stated."""
    if se == 0.0:
        return None, (1.0 if estimate == 0.0 else 0.0)
    t = estimate / se
    return t, float(2.0 * stats.t.sf(abs(t), df))


def bias_study(
    readings: Sequence[float],
    reference: float,
    *,
    process_variation: float | None = None,
    cfg: MsaConfig | None = None,
) -> BiasResult:
    """The bias of repeated readings of one part against its reference value.

    The bias is the mean of the readings minus the reference. It is tested as
    ``t = bias / (sd / sqrt(n))`` on ``n - 1`` degrees of freedom, and its
    interval at ``cfg.ci_level`` is ``bias +/- q sd / sqrt(n)`` with ``q`` the
    Student t quantile. When every reading is equal the standard error is zero:
    the interval is the one point, and the p-value is 0 for a bias other than
    zero and 1 for a bias of exactly zero.
    """
    cfg = cfg or MsaConfig()
    values = [as_fraction(value) for value in readings]
    truth = as_fraction(reference)
    spread = _process_variation(process_variation)
    n = len(values)
    if n < 2:
        raise InsufficientDataError(f"a bias study needs two or more readings, got {n}")
    mean = sum(values, Fraction(0)) / n
    bias = mean - truth
    sum_squares = sum(((value - mean) ** 2 for value in values), Fraction(0))
    variance = sum_squares / (n - 1)
    se = sqrt_fraction(variance / n)
    estimate = float(bias)
    t, p = _t_test(estimate, se, n - 1)
    half = float(stats.t.isf((1.0 - cfg.ci_level) / 2.0, n - 1)) * se
    lower, upper = estimate - half, estimate + half
    return BiasResult(
        reference=float(truth),
        n=n,
        mean=float(mean),
        bias=estimate,
        sd=sqrt_fraction(variance),
        standard_error=se,
        t=t,
        df=n - 1,
        p=p,
        ci_lower=lower,
        ci_upper=upper,
        ci_level=cfg.ci_level,
        process_variation=spread,
        pct_bias=None if spread is None else 100.0 * abs(estimate) / spread,
        significant=lower > 0.0 or upper < 0.0,
    )


def linearity_study(
    parts: Sequence[tuple[float, Sequence[float]]],
    *,
    process_variation: float | None = None,
    cfg: MsaConfig | None = None,
) -> LinearityResult:
    """The line of bias against reference value over five or more reference values.

    ``parts`` is one ``(reference, readings)`` pair per reference part. Every
    reading is one point of the regression, at its part's reference value and
    at a height of the reading minus that reference. Two parts with one
    reference value are pooled. The line has one predictor, so the slope, the
    intercept, and the residual sum of squares come in closed form from exact
    sums, and each coefficient is tested as its value over its standard error
    on ``n - 2`` degrees of freedom. The band at a reference value ``x`` is

        fitted  +/-  q s sqrt(1/n + (x - xbar)^2 / Sxx)

    with ``s`` the residual standard deviation and ``q`` the Student t
    quantile at ``cfg.ci_level``: an interval for the mean bias at ``x``. A
    line that fits every reading exactly has standard errors of zero, and each
    p-value is then 0 for a coefficient other than zero and 1 for zero.
    """
    cfg = cfg or MsaConfig()
    spread = _process_variation(process_variation)
    biases: dict[Fraction, list[Fraction]] = {}
    for position, part in enumerate(parts):
        if isinstance(part, (str, bytes)) or len(part) != 2:
            raise LssError(f"part {position} is not a (reference, readings) pair")
        reference, readings = part
        if isinstance(readings, (str, bytes)) or not isinstance(readings, Sequence):
            raise LssError(f"part {position}: the readings are a sequence of numbers")
        if not readings:
            raise InsufficientDataError(f"part {position} has no readings")
        truth = as_fraction(reference)
        biases.setdefault(truth, []).extend(as_fraction(value) - truth for value in readings)
    if len(biases) < _MIN_LINEARITY_REFERENCES:
        raise InsufficientDataError(
            f"a linearity study needs {_MIN_LINEARITY_REFERENCES} or more reference values, "
            f"got {len(biases)}"
        )
    references = sorted(biases)
    xs = [truth for truth in references for _ in biases[truth]]
    ys = [bias for truth in references for bias in biases[truth]]
    n = len(xs)
    df = n - 2
    x_mean = sum(xs, Fraction(0)) / n
    y_mean = sum(ys, Fraction(0)) / n
    sxx = sum(((x - x_mean) ** 2 for x in xs), Fraction(0))
    syy = sum(((y - y_mean) ** 2 for y in ys), Fraction(0))
    sxy = sum(((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys, strict=True)), Fraction(0))
    exact_slope = sxy / sxx
    exact_intercept = y_mean - exact_slope * x_mean
    residual_ss = syy - sxy * sxy / sxx
    residual_variance = residual_ss / df
    slope, intercept = float(exact_slope), float(exact_intercept)
    slope_se = sqrt_fraction(residual_variance / sxx)
    intercept_se = sqrt_fraction(residual_variance * (1 / Fraction(n) + x_mean**2 / sxx))
    residual_sd = sqrt_fraction(residual_variance)
    slope_t, slope_p = _t_test(slope, slope_se, df)
    intercept_t, intercept_p = _t_test(intercept, intercept_se, df)
    q = float(stats.t.isf((1.0 - cfg.ci_level) / 2.0, df))
    points = []
    for truth in references:
        fitted = float(exact_intercept + exact_slope * truth)
        half = q * sqrt_fraction(
            residual_variance * (1 / Fraction(n) + (truth - x_mean) ** 2 / sxx)
        )
        points.append(
            LinearityPoint(
                reference=float(truth),
                n=len(biases[truth]),
                mean_bias=float(sum(biases[truth], Fraction(0)) / len(biases[truth])),
                fitted_bias=fitted,
                band_lower=fitted - half,
                band_upper=fitted + half,
            )
        )
    return LinearityResult(
        n=n,
        n_references=len(references),
        slope=slope,
        slope_se=slope_se,
        slope_t=slope_t,
        slope_p=slope_p,
        intercept=intercept,
        intercept_se=intercept_se,
        intercept_t=intercept_t,
        intercept_p=intercept_p,
        residual_sd=residual_sd,
        df_residual=df,
        r_squared=None if syy == 0 else float(1 - residual_ss / syy),
        ci_level=cfg.ci_level,
        process_variation=spread,
        linearity=None if spread is None else abs(slope) * spread,
        pct_linearity=100.0 * abs(slope),
        points=tuple(points),
        significant=slope_p < 1.0 - cfg.ci_level,
    )


class StabilityResult(BaseModel):
    """An X-bar and R chart of repeated readings of one master part, with a verdict."""

    model_config = ConfigDict(frozen=True)

    n_subgroups: int
    subgroup_size: int
    #: The chart fitted on the study's own subgroups.
    fit: ChartFit
    #: Every rule violation of the subgroup means against that fit.
    violations: tuple[Violation, ...]
    #: The rule ids that decide the verdict.
    stability_rules: tuple[str, ...]
    #: The deciding rules that fired, sorted.
    stability_violations: tuple[str, ...]
    #: The index of each subgroup whose range is outside the range chart's limits.
    range_signals: tuple[int, ...]
    verdict: Literal["stable", "unstable"]
    reference: float | None
    #: The chart's center line minus the reference value, or None with no reference.
    bias: float | None


def stability_study(
    subgroups: Sequence[Sequence[float]],
    *,
    reference: float | None = None,
    sim_times: Sequence[float] | None = None,
    stability_rules: Sequence[str] = _STABILITY_RULES,
    limits: LimitPolicy | None = None,
) -> StabilityResult:
    """Chart repeated readings of one master part over time and say whether they hold still.

    ``subgroups`` is one group of readings per occasion, in time order, every
    group of one size of two or more. The X-bar and R chart is fitted on those
    subgroups and the same subgroups are then read against it. The verdict is
    ``unstable`` when a rule in ``stability_rules`` fires on the subgroup means
    or when a subgroup's range is outside the range chart's limits. Every
    violation is returned, whether or not its rule decides the verdict.
    """
    known = {rule.rule_id for rule_set in RULE_SETS.values() for rule in rule_set.rules}
    deciding = tuple(stability_rules)
    unknown = sorted(set(deciding) - known)
    if unknown:
        raise LssError(f"stability rules {unknown} are not rule ids; the ids are {sorted(known)}")
    if isinstance(subgroups, (str, bytes)) or not isinstance(subgroups, Sequence):
        raise LssError("a stability study takes a sequence of subgroups")
    if not subgroups:
        raise InsufficientDataError("a stability study needs subgroups, got none")
    for position, group in enumerate(subgroups):
        if isinstance(group, (str, bytes)) or not isinstance(group, Sequence):
            raise LssError(f"subgroup {position} is not a sequence of readings")
    size = len(subgroups[0])
    if size < _MIN_SUBGROUP_SIZE:
        raise InsufficientDataError(
            f"a range needs {_MIN_SUBGROUP_SIZE} or more readings in a subgroup, got {size}"
        )
    truth = None if reference is None else float(as_fraction(reference))
    chart = ControlChart(
        ChartSpec(
            chart_id="msa.stability",
            chart_type="xbar_r",
            data_type="continuous",
            subgroup_size=size,
        ),
        limits,
    )
    fit = chart.fit(subgroups)
    violations = tuple(chart.evaluate(subgroups, fit, sim_times=sim_times))
    fired = tuple(sorted({violation.rule_id for violation in violations} & set(deciding)))
    ranges = fit.dispersion
    if ranges is None:
        raise LssError("an X-bar and R fit carries a range chart")
    signals = tuple(
        index
        for index, value in enumerate(ranges.statistic)
        if value > ranges.ucl or value < ranges.lcl
    )
    return StabilityResult(
        n_subgroups=len(subgroups),
        subgroup_size=size,
        fit=fit,
        violations=violations,
        stability_rules=deciding,
        stability_violations=fired,
        range_signals=signals,
        verdict="unstable" if fired or signals else "stable",
        reference=truth,
        bias=None if truth is None else fit.center_line - truth,
    )
