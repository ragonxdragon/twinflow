"""Hypothesis testing for improvement validation, with an assumption checker.

Design section 5.7 of docs/design/lss-engine.md. The checker runs in a fixed
order and records every step in ``decision_trace``: pairing, independence,
normality, equal variance, outliers. The test it selects, and the selection
rule that fired, travel on the result, so "why a Mann-Whitney and not a t test"
has an answer with numbers in it.

Gates:

- VAL-GATE-NIST-002 checks ``one_way_anova`` against the NIST StRD analysis of
  variance sets, at 13 or more digits on every set, the hard ones included,
  because the sums of squares are exact (see ``twinflow.lss._exact``).

The e-Handbook two-sample t example (section 1.3.5.3, AUTO83B) is reproduced
in this package's tests to every printed digit through ``compare(...,
test="pooled_t")``. It does not arm VAL-GATE-MTB-003, whose assertion also
requires the checker to select the pooled t on that data; the US sample fails
the Anderson-Darling test, so the checker selects Mann-Whitney, and the test
records that rather than hiding it.

``correlate`` is design section 5.17.6, which names no gate for it. Its tests
work one example by hand, hold the coefficient, the p-value, and the interval
to scipy's, and measure the interval's coverage on seeded samples. The interval
is the Fisher transform with a standard error of ``1 / sqrt(n - 3)`` for both
methods, which is this module's choice for Spearman: the design names the
transform and no variance for the rank coefficient.

``compare_many_multivariate`` is design section 5.18, and check VG-HYP-25
holds it to the two-group identity between Wilks' lambda and Hotelling's
T-squared. Its docstring writes the F approximation out and says where its
assumption checks differ from section 5.7.1.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy import optimize, stats

from twinflow.lss._exact import as_fraction, power_of_ten, scaled_integers, sqrt_fraction
from twinflow.lss.core import summarize
from twinflow.lss.errors import InsufficientDataError, LssError, SingularCovarianceError

__all__ = [
    "AnovaTable",
    "AssumptionReport",
    "CorrelationMethod",
    "EffectSize",
    "HypothesisConfig",
    "IndependenceCheck",
    "Interval",
    "NormalityCheck",
    "TestName",
    "TestResult",
    "VarianceCheck",
    "adjust",
    "anderson_darling",
    "check_assumptions",
    "compare",
    "compare_many",
    "compare_many_multivariate",
    "correlate",
    "equivalence",
    "one_way_anova",
]

TestName = Literal[
    "pooled_t",
    "welch_t",
    "paired_t",
    "mann_whitney",
    "wilcoxon_signed_rank",
    "one_way_anova",
    "welch_anova",
    "kruskal_wallis",
    "manova_wilks",
    "tost",
    "pearson",
    "spearman",
]

CorrelationMethod = Literal["pearson", "spearman"]


class HypothesisConfig(BaseModel):
    """Configuration for the checker and the tests (``hypothesis:`` in facility.yaml)."""

    model_config = ConfigDict(frozen=True)

    alpha: float = 0.05
    alpha_assumption: float = 0.05
    prefer_welch: bool = True
    rho_threshold: float = 0.1
    min_batches: int = 30
    power_target: float = 0.80
    min_meaningful_difference: float | None = None
    normality_test: Literal["anderson_darling", "shapiro_wilk"] = "anderson_darling"


class NormalityCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    test: str
    n: int
    statistic: float
    p_value: float
    verdict: Literal["accept", "reject"]


class VarianceCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    test: str
    statistic: float
    p_value: float
    verdict: Literal["equal", "unequal"]


class IndependenceCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    lag1_autocorrelation: float | None
    threshold: float
    verdict: Literal["independent", "correlated"]
    batched: bool
    n_batches: int | None


class AssumptionReport(BaseModel):
    """Every check the selector ran, in order, and what each concluded."""

    model_config = ConfigDict(frozen=True)

    paired: bool
    pairing_lost: bool
    n_per_group: tuple[int, ...]
    n_effective: tuple[int, ...]
    independence: tuple[IndependenceCheck, ...]
    normality: tuple[NormalityCheck, ...]
    equal_variance: VarianceCheck | None
    outliers: tuple[tuple[int, ...], ...]
    decision_trace: tuple[str, ...]


class Interval(BaseModel):
    model_config = ConfigDict(frozen=True)

    lower: float
    upper: float
    level: float


class EffectSize(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    value: float
    ci: Interval | None = None


class TestResult(BaseModel):
    """One test's outcome, with the reason it was the test that ran."""

    model_config = ConfigDict(frozen=True)

    test: TestName
    family: Literal["parametric", "nonparametric", "equivalence"]
    selection_rule: str
    why_selected: AssumptionReport | None
    statistic: float
    df: tuple[float, ...]
    p_value: float
    p_adjusted: float | None = None
    adjustment_method: Literal["bh", "bonferroni"] | None = None
    family_size: int | None = None
    alpha: float
    critical_value: float | None
    estimate: float | None
    estimate_ci: Interval | None
    effect_size: EffectSize | None
    mde: float | None
    practically_significant: bool | None
    decision: Literal["reject", "fail_to_reject", "equivalent", "inconclusive"]
    verdict_sentence: str
    n_effective: tuple[int, ...]


class AnovaTable(BaseModel):
    """One-way analysis of variance, every figure rounded once from an exact value."""

    model_config = ConfigDict(frozen=True)

    df_between: int
    df_within: int
    ss_between: float
    ss_within: float
    ms_between: float
    ms_within: float
    f: float
    p_value: float
    r_squared: float
    residual_sd: float
    eta_squared: float
    omega_squared: float


# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------


def _floats(sample: Sequence[float], name: str) -> list[float]:
    values = [float(v) for v in sample]
    if any(not math.isfinite(v) for v in values):
        raise LssError(f"{name} holds a non-finite value")
    return values


def anderson_darling(sample: Sequence[float]) -> NormalityCheck:
    """Anderson-Darling normality test with estimated mean and variance.

    The statistic is adjusted by ``1 + 0.75/n + 2.25/n^2`` and the p-value is
    the piecewise approximation of D'Agostino and Stephens, Goodness-of-Fit
    Techniques, 1986, table 4.9, the case where both parameters are estimated.
    """
    values = sorted(_floats(sample, "sample"))
    n = len(values)
    if n < 3:
        raise InsufficientDataError(f"Anderson-Darling needs at least 3 values, got {n}")
    summary = summarize(values)
    if not summary.sd:
        raise InsufficientDataError("Anderson-Darling is undefined for a constant sample")
    z = (np.array(values) - summary.mean) / summary.sd
    log_cdf = stats.norm.logcdf(z)
    log_sf = stats.norm.logsf(z)
    i = np.arange(1, n + 1)
    a2 = -n - float(np.sum((2 * i - 1) * (log_cdf + log_sf[::-1]))) / n
    a = a2 * (1.0 + 0.75 / n + 2.25 / n**2)
    if a >= 0.6:
        p = math.exp(1.2937 - 5.709 * a + 0.0186 * a * a)
    elif a >= 0.34:
        p = math.exp(0.9177 - 4.279 * a - 1.38 * a * a)
    elif a >= 0.2:
        p = 1.0 - math.exp(-8.318 + 42.796 * a - 59.938 * a * a)
    else:
        p = 1.0 - math.exp(-13.436 + 101.14 * a - 223.73 * a * a)
    p = min(max(p, 0.0), 1.0)
    return NormalityCheck(
        test="anderson_darling",
        n=n,
        statistic=a,
        p_value=p,
        verdict="accept" if p > 0.05 else "reject",
    )


def _normality(sample: Sequence[float], cfg: HypothesisConfig) -> NormalityCheck:
    if cfg.normality_test == "shapiro_wilk":
        result = stats.shapiro(sample)
        check = NormalityCheck(
            test="shapiro_wilk",
            n=len(sample),
            statistic=float(result.statistic),
            p_value=float(result.pvalue),
            verdict="accept",
        )
    else:
        check = anderson_darling(sample)
    verdict: Literal["accept", "reject"] = (
        "accept" if check.p_value > cfg.alpha_assumption else "reject"
    )
    return check.model_copy(update={"verdict": verdict})


def _independence(
    sample: list[float], cfg: HypothesisConfig
) -> tuple[IndependenceCheck, list[float]]:
    rho = summarize(sample).lag1_autocorrelation if len(sample) > 2 else None
    correlated = rho is not None and abs(rho) > cfg.rho_threshold
    if not correlated:
        check = IndependenceCheck(
            lag1_autocorrelation=rho,
            threshold=cfg.rho_threshold,
            verdict="independent",
            batched=False,
            n_batches=None,
        )
        return check, sample
    batches = cfg.min_batches
    size = len(sample) // batches
    if size < 2:
        check = IndependenceCheck(
            lag1_autocorrelation=rho,
            threshold=cfg.rho_threshold,
            verdict="correlated",
            batched=False,
            n_batches=None,
        )
        return check, sample
    means = [summarize(sample[k * size : (k + 1) * size]).mean for k in range(batches)]
    check = IndependenceCheck(
        lag1_autocorrelation=rho,
        threshold=cfg.rho_threshold,
        verdict="correlated",
        batched=True,
        n_batches=batches,
    )
    return check, means


def _outliers(sample: Sequence[float]) -> tuple[int, ...]:
    values = np.array(sample, dtype=float)
    median = float(np.median(values))
    mad = float(np.median(np.abs(values - median)))
    if mad == 0:
        return ()
    return tuple(int(i) for i in np.flatnonzero(np.abs(values - median) > 3.0 * mad))


def check_assumptions(
    samples: Sequence[Sequence[float]],
    cfg: HypothesisConfig | None = None,
    crn_integrity: Mapping[str, tuple[int, int]] | None = None,
    *,
    paired: bool = False,
) -> AssumptionReport:
    """Run the design 5.7.1 checks over two or more samples, in order.

    ``crn_integrity`` maps each random stream shared by two scenario arms to
    its draw count in each arm. When it is given it decides pairing: the
    samples are paired only when every shared stream drew the same count in
    both arms. When it is absent, ``paired`` decides.
    """
    cfg = cfg or HypothesisConfig()
    groups = [_floats(sample, f"sample {i}") for i, sample in enumerate(samples)]
    if len(groups) < 2:
        raise InsufficientDataError("a comparison needs at least two samples")
    trace: list[str] = []
    pairing_lost = False
    if crn_integrity is not None:
        mismatched = sorted(s for s, (a, b) in crn_integrity.items() if a != b)
        if mismatched:
            paired = False
            pairing_lost = True
            trace.append(f"pairing: lost, draw counts differ on streams {mismatched}")
        else:
            paired = True
            trace.append("pairing: every shared stream drew the same count in both arms")
    else:
        trace.append(f"pairing: {'paired' if paired else 'independent'} as declared")
    if paired:
        if len(groups) != 2 or len(groups[0]) != len(groups[1]):
            raise LssError("a paired comparison needs two samples of equal length")
        groups_to_check = [[a - b for a, b in zip(groups[0], groups[1], strict=True)]]
    else:
        groups_to_check = groups
    independence = []
    effective = []
    for index, group in enumerate(groups_to_check):
        check, used = _independence(group, cfg)
        independence.append(check)
        effective.append(used)
        trace.append(
            f"independence[{index}]: lag-1 r = {check.lag1_autocorrelation}, {check.verdict}"
            + (f", batched into {check.n_batches} means" if check.batched else "")
        )
    normality = []
    for index, group in enumerate(effective):
        check = _normality(group, cfg)
        normality.append(check)
        trace.append(
            f"normality[{index}]: {check.test} statistic {check.statistic:.6g}, "
            f"p {check.p_value:.4g}, {check.verdict}"
        )
    equal_variance = None
    if not paired:
        result = stats.levene(*effective, center="median")
        equal_variance = VarianceCheck(
            test="brown_forsythe_levene",
            statistic=float(result.statistic),
            p_value=float(result.pvalue),
            verdict="equal" if result.pvalue > cfg.alpha_assumption else "unequal",
        )
        trace.append(
            f"equal variance: Brown-Forsythe statistic {equal_variance.statistic:.6g}, "
            f"p {equal_variance.p_value:.4g}, {equal_variance.verdict}"
        )
    outliers = tuple(_outliers(group) for group in groups)
    trace.append(f"outliers by median +/- 3 MAD, reported and kept: {[len(o) for o in outliers]}")
    return AssumptionReport(
        paired=paired,
        pairing_lost=pairing_lost,
        n_per_group=tuple(len(group) for group in groups),
        n_effective=tuple(len(group) for group in effective),
        independence=tuple(independence),
        normality=tuple(normality),
        equal_variance=equal_variance,
        outliers=outliers,
        decision_trace=tuple(trace),
    )


# --------------------------------------------------------------------------
# Effect sizes and verdicts
# --------------------------------------------------------------------------


def _hedges_j(m: float) -> float:
    """Exact small-sample correction Gamma(m/2) / (sqrt(m/2) Gamma((m-1)/2))."""
    return math.exp(math.lgamma(m / 2) - math.lgamma((m - 1) / 2)) / math.sqrt(m / 2)


def _ncp_interval(t_obs: float, df: float, level: float) -> tuple[float, float]:
    """Noncentrality parameters whose distributions put t_obs at the tail quantiles."""
    tail = (1.0 - level) / 2.0

    def solve(target: float) -> float:
        def f(ncp: float) -> float:
            return float(stats.nct.cdf(t_obs, df, ncp)) - target

        low, high = t_obs - 10.0, t_obs + 10.0
        while f(low) < 0:
            low -= 10.0
        while f(high) > 0:
            high += 10.0
        return float(optimize.brentq(f, low, high, xtol=1e-12))

    return solve(1.0 - tail), solve(tail)


def _practical(
    ci: Interval | None, significant: bool, cfg: HypothesisConfig
) -> tuple[bool | None, Literal["reject", "fail_to_reject", "equivalent", "inconclusive"]]:
    threshold = cfg.min_meaningful_difference
    if threshold is None or ci is None:
        return None, "reject" if significant else "fail_to_reject"
    beyond = ci.lower > threshold or ci.upper < -threshold
    inside = -threshold < ci.lower and ci.upper < threshold
    if significant:
        return beyond, "reject"
    if inside:
        return False, "equivalent"
    return False, "inconclusive"


def _sentence(
    test: str,
    estimate: float | None,
    ci: Interval | None,
    p: float,
    decision: str,
    practical: bool | None,
    cfg: HypothesisConfig,
) -> str:
    where = ""
    if estimate is not None and ci is not None:
        where = (
            f" The estimated difference is {estimate:.6g} "
            f"({ci.level:.0%} CI {ci.lower:.6g} to {ci.upper:.6g})."
        )
    threshold = cfg.min_meaningful_difference
    if decision == "reject" and practical:
        return (
            f"{test}: the difference is statistically significant (p = {p:.3g}) and "
            f"beyond the {threshold:g} threshold that matters.{where}"
        )
    if decision == "reject" and practical is False:
        return (
            f"{test}: the difference is statistically significant (p = {p:.3g}) but not "
            f"shown to exceed the {threshold:g} threshold that matters.{where}"
        )
    if decision == "reject":
        return f"{test}: the difference is statistically significant (p = {p:.3g}).{where}"
    if decision == "equivalent":
        return (
            f"{test}: no significant difference (p = {p:.3g}), and the interval lies inside "
            f"the {threshold:g} margin, so the change is equivalent to no change.{where}"
        )
    if decision == "inconclusive":
        return (
            f"{test}: no significant difference (p = {p:.3g}), but the interval spans the "
            f"{threshold:g} threshold, so the data cannot tell a meaningful change from "
            f"none.{where}"
        )
    return f"{test}: no significant difference at alpha {cfg.alpha:g} (p = {p:.3g}).{where}"


# --------------------------------------------------------------------------
# Two groups
# --------------------------------------------------------------------------


def _t_test(
    a: list[float],
    b: list[float],
    test: Literal["pooled_t", "welch_t", "paired_t"],
    cfg: HypothesisConfig,
    report: AssumptionReport | None,
    rule: str,
) -> TestResult:
    level = 1.0 - cfg.alpha
    if test == "paired_t":
        diffs = [x - y for x, y in zip(a, b, strict=True)]
        s = summarize(diffs)
        n = s.n
        if n < 2 or not s.sd:
            raise InsufficientDataError("a paired t test needs two or more varying differences")
        se = s.sd / math.sqrt(n)
        df = float(n - 1)
        estimate = s.mean
        d_value = s.mean / s.sd
        d_scale = 1.0 / math.sqrt(n)
        n_eff: tuple[int, ...] = (n,)
    else:
        sa, sb = summarize(a), summarize(b)
        if sa.n < 2 or sb.n < 2 or sa.variance is None or sb.variance is None:
            raise InsufficientDataError("a two-sample t test needs two or more values per group")
        estimate = sa.mean - sb.mean
        pooled_var = ((sa.n - 1) * sa.variance + (sb.n - 1) * sb.variance) / (sa.n + sb.n - 2)
        if test == "pooled_t":
            se = math.sqrt(pooled_var * (1.0 / sa.n + 1.0 / sb.n))
            df = float(sa.n + sb.n - 2)
            d_value = estimate / math.sqrt(pooled_var)
        else:
            va, vb = sa.variance / sa.n, sb.variance / sb.n
            se = math.sqrt(va + vb)
            df = (va + vb) ** 2 / (va * va / (sa.n - 1) + vb * vb / (sb.n - 1))
            d_value = estimate / math.sqrt((sa.variance + sb.variance) / 2.0)
        d_scale = math.sqrt(1.0 / sa.n + 1.0 / sb.n)
        n_eff = (sa.n, sb.n)
    if se == 0:
        raise InsufficientDataError("both samples are constant, so the t statistic is undefined")
    t_value = estimate / se
    p = float(2.0 * stats.t.sf(abs(t_value), df))
    critical = float(stats.t.isf(cfg.alpha / 2.0, df))
    ci = Interval(lower=estimate - critical * se, upper=estimate + critical * se, level=level)
    j = _hedges_j(df)
    low_ncp, high_ncp = _ncp_interval(t_value, df, level)
    effect = EffectSize(
        name="hedges_g",
        value=j * d_value,
        ci=Interval(lower=j * low_ncp * d_scale, upper=j * high_ncp * d_scale, level=level),
    )
    mde = (critical + float(stats.t.ppf(cfg.power_target, df))) * se
    significant = p < cfg.alpha
    practical, decision = _practical(ci, significant, cfg)
    return TestResult(
        test=test,
        family="parametric",
        selection_rule=rule,
        why_selected=report,
        statistic=t_value,
        df=(df,),
        p_value=p,
        alpha=cfg.alpha,
        critical_value=critical,
        estimate=estimate,
        estimate_ci=ci,
        effect_size=effect,
        mde=mde,
        practically_significant=practical,
        decision=decision,
        verdict_sentence=_sentence(test, estimate, ci, p, decision, practical, cfg),
        n_effective=n_eff,
    )


def _rank_test(
    a: list[float],
    b: list[float],
    test: Literal["mann_whitney", "wilcoxon_signed_rank"],
    cfg: HypothesisConfig,
    report: AssumptionReport | None,
    rule: str,
) -> TestResult:
    if test == "mann_whitney":
        result = stats.mannwhitneyu(a, b, alternative="two-sided", method="auto")
        u = float(result.statistic)
        effect = EffectSize(name="rank_biserial", value=2.0 * u / (len(a) * len(b)) - 1.0)
        estimate = float(np.median(np.subtract.outer(np.array(a), np.array(b))))
        n_eff: tuple[int, ...] = (len(a), len(b))
    else:
        diffs = [x - y for x, y in zip(a, b, strict=True)]
        result = stats.wilcoxon(diffs)
        u = float(result.statistic)
        effect = None
        estimate = float(np.median(diffs))
        n_eff = (len(diffs),)
    p = float(result.pvalue)
    significant = p < cfg.alpha
    decision: Literal["reject", "fail_to_reject"] = "reject" if significant else "fail_to_reject"
    return TestResult(
        test=test,
        family="nonparametric",
        selection_rule=rule,
        why_selected=report,
        statistic=u,
        df=(),
        p_value=p,
        alpha=cfg.alpha,
        critical_value=None,
        estimate=estimate,
        estimate_ci=None,
        effect_size=effect,
        mde=None,
        practically_significant=None,
        decision=decision,
        verdict_sentence=_sentence(test, None, None, p, decision, None, cfg),
        n_effective=n_eff,
    )


def _select_two(report: AssumptionReport, cfg: HypothesisConfig) -> tuple[TestName, str]:
    normal = all(check.verdict == "accept" for check in report.normality)
    if report.paired:
        return ("paired_t", "R-PAIRED-T") if normal else ("wilcoxon_signed_rank", "R-PAIRED-W")
    if not normal:
        return "mann_whitney", "R-MANN-WHITNEY"
    equal = report.equal_variance is not None and report.equal_variance.verdict == "equal"
    if equal and not cfg.prefer_welch:
        return "pooled_t", "R-POOLED-T"
    return "welch_t", "R-WELCH-T"


def compare(
    a: Sequence[float],
    b: Sequence[float],
    cfg: HypothesisConfig | None = None,
    *,
    paired: bool = False,
    crn_integrity: Mapping[str, tuple[int, int]] | None = None,
    test: TestName | None = None,
) -> TestResult:
    """Compare two groups with the test the assumption checker selects.

    ``test`` overrides the selection; the result then records
    ``selection_rule="R-CALLER-OVERRIDE"`` and still carries the checker's
    report, so an override is visible rather than silent. The estimate is
    ``a - b``.
    """
    cfg = cfg or HypothesisConfig()
    xa, xb = _floats(a, "a"), _floats(b, "b")
    report = check_assumptions([xa, xb], cfg, crn_integrity, paired=paired)
    selected, rule = _select_two(report, cfg)
    if test is not None:
        selected, rule = test, "R-CALLER-OVERRIDE"
    batched = any(check.batched for check in report.independence)
    if batched and selected not in ("paired_t", "wilcoxon_signed_rank"):
        size_a = len(xa) // cfg.min_batches
        size_b = len(xb) // cfg.min_batches
        if size_a >= 2 and size_b >= 2:
            xa = [summarize(xa[k * size_a : (k + 1) * size_a]).mean for k in range(cfg.min_batches)]
            xb = [summarize(xb[k * size_b : (k + 1) * size_b]).mean for k in range(cfg.min_batches)]
    if selected == "pooled_t" or selected == "welch_t" or selected == "paired_t":
        return _t_test(xa, xb, selected, cfg, report, rule)
    if selected == "mann_whitney" or selected == "wilcoxon_signed_rank":
        return _rank_test(xa, xb, selected, cfg, report, rule)
    raise LssError(f"{selected!r} is not a two-group test")


def equivalence(
    a: Sequence[float], b: Sequence[float], margin: float, cfg: HypothesisConfig | None = None
) -> TestResult:
    """Two one-sided Welch tests (TOST) that ``|mean(a) - mean(b)| < margin``."""
    cfg = cfg or HypothesisConfig()
    if margin <= 0:
        raise LssError(f"the equivalence margin must be positive, got {margin}")
    sa, sb = summarize(_floats(a, "a")), summarize(_floats(b, "b"))
    if sa.variance is None or sb.variance is None:
        raise InsufficientDataError("TOST needs two or more values per group")
    va, vb = sa.variance / sa.n, sb.variance / sb.n
    se = math.sqrt(va + vb)
    if se == 0:
        raise InsufficientDataError("both samples are constant")
    df = (va + vb) ** 2 / (va * va / (sa.n - 1) + vb * vb / (sb.n - 1))
    estimate = sa.mean - sb.mean
    t_low = (estimate + margin) / se
    t_high = (estimate - margin) / se
    p = max(float(stats.t.sf(t_low, df)), float(stats.t.cdf(t_high, df)))
    critical = float(stats.t.isf(cfg.alpha, df))
    ci = Interval(
        lower=estimate - critical * se, upper=estimate + critical * se, level=1.0 - 2.0 * cfg.alpha
    )
    equivalent = p < cfg.alpha
    decision: Literal["equivalent", "inconclusive"] = "equivalent" if equivalent else "inconclusive"
    sentence = (
        f"tost: the difference {estimate:.6g} is within the {margin:g} margin (p = {p:.3g})."
        if equivalent
        else f"tost: equivalence within the {margin:g} margin is not shown (p = {p:.3g})."
    )
    return TestResult(
        test="tost",
        family="equivalence",
        selection_rule="R-TOST",
        why_selected=None,
        statistic=min(t_low, -t_high),
        df=(df,),
        p_value=p,
        alpha=cfg.alpha,
        critical_value=critical,
        estimate=estimate,
        estimate_ci=ci,
        effect_size=None,
        mde=None,
        practically_significant=None,
        decision=decision,
        verdict_sentence=sentence,
        n_effective=(sa.n, sb.n),
    )


# --------------------------------------------------------------------------
# k groups
# --------------------------------------------------------------------------


def one_way_anova(groups: Sequence[Sequence[float]]) -> AnovaTable:
    """One-way analysis of variance with exact sums of squares.

    Every value is read as its decimal and every sum of squares is an exact
    rational, so the only rounding is the final conversion of each figure.
    """
    if len(groups) < 2:
        raise InsufficientDataError("analysis of variance needs at least two groups")
    sizes = [len(group) for group in groups]
    if any(size == 0 for size in sizes):
        raise InsufficientDataError("every group needs at least one value")
    flat = [value for group in groups for value in group]
    integers, exponent = scaled_integers(flat)
    scale = power_of_ten(exponent)
    k = len(groups)
    total_n = len(integers)
    if total_n <= k:
        raise InsufficientDataError("analysis of variance needs more values than groups")
    sums = []
    start = 0
    for size in sizes:
        sums.append(sum(integers[start : start + size]))
        start += size
    grand = sum(sums)
    between_part = sum(Fraction(s * s, size) for s, size in zip(sums, sizes, strict=True))
    squares = sum(value * value for value in integers)
    ss_between = (between_part - Fraction(grand * grand, total_n)) * scale * scale
    ss_within = (squares - between_part) * scale * scale
    df_between = k - 1
    df_within = total_n - k
    ms_between = ss_between / df_between
    ms_within = ss_within / df_within
    if ms_within == 0:
        raise InsufficientDataError("every group is constant, so F is undefined")
    f_value = ms_between / ms_within
    ss_total = ss_between + ss_within
    omega = (ss_between - df_between * ms_within) / (ss_total + ms_within)
    return AnovaTable(
        df_between=df_between,
        df_within=df_within,
        ss_between=float(ss_between),
        ss_within=float(ss_within),
        ms_between=float(ms_between),
        ms_within=float(ms_within),
        f=float(f_value),
        p_value=float(stats.f.sf(float(f_value), df_between, df_within)),
        r_squared=float(ss_between / ss_total) if ss_total else 0.0,
        residual_sd=sqrt_fraction(ms_within),
        eta_squared=float(ss_between / ss_total) if ss_total else 0.0,
        omega_squared=float(omega),
    )


def _welch_anova(groups: list[list[float]]) -> tuple[float, float, float, float]:
    summaries = [summarize(group) for group in groups]
    weights = [s.n / s.variance for s in summaries if s.variance]
    if len(weights) != len(groups):
        raise InsufficientDataError("Welch's ANOVA needs every group to vary")
    k = len(groups)
    total_weight = sum(weights)
    weighted_mean = sum(w * s.mean for w, s in zip(weights, summaries, strict=True)) / total_weight
    numerator = sum(
        w * (s.mean - weighted_mean) ** 2 for w, s in zip(weights, summaries, strict=True)
    ) / (k - 1)
    lam = sum(
        (1 - w / total_weight) ** 2 / (s.n - 1) for w, s in zip(weights, summaries, strict=True)
    )
    denominator = 1 + 2 * (k - 2) * lam / (k * k - 1)
    f_value = numerator / denominator
    df2 = (k * k - 1) / (3 * lam)
    return f_value, float(k - 1), df2, float(stats.f.sf(f_value, k - 1, df2))


def compare_many(
    groups: Sequence[Sequence[float]], cfg: HypothesisConfig | None = None
) -> TestResult:
    """Compare k groups: one-way ANOVA, Welch's ANOVA, or Kruskal-Wallis by the checker."""
    cfg = cfg or HypothesisConfig()
    data = [_floats(group, f"group {i}") for i, group in enumerate(groups)]
    report = check_assumptions(data, cfg)
    normal = all(check.verdict == "accept" for check in report.normality)
    equal = report.equal_variance is not None and report.equal_variance.verdict == "equal"
    effect = None
    if normal and equal:
        table = one_way_anova(data)
        test: TestName = "one_way_anova"
        rule = "R-ANOVA"
        statistic, df, p = table.f, (float(table.df_between), float(table.df_within)), table.p_value
        effect = EffectSize(name="omega_squared", value=table.omega_squared)
    elif normal:
        f_value, df1, df2, p = _welch_anova(data)
        test, rule, statistic, df = "welch_anova", "R-WELCH-ANOVA", f_value, (df1, df2)
    else:
        result = stats.kruskal(*data)
        test, rule = "kruskal_wallis", "R-KRUSKAL-WALLIS"
        statistic, df, p = float(result.statistic), (float(len(data) - 1),), float(result.pvalue)
    decision: Literal["reject", "fail_to_reject"] = "reject" if p < cfg.alpha else "fail_to_reject"
    return TestResult(
        test=test,
        family="parametric" if normal else "nonparametric",
        selection_rule=rule,
        why_selected=report,
        statistic=statistic,
        df=df,
        p_value=p,
        alpha=cfg.alpha,
        critical_value=None,
        estimate=None,
        estimate_ci=None,
        effect_size=effect,
        mde=None,
        practically_significant=None,
        decision=decision,
        verdict_sentence=_sentence(test, None, None, p, decision, None, cfg),
        n_effective=report.n_effective,
    )


def _joint_batches(
    rows: np.ndarray, cfg: HypothesisConfig
) -> tuple[IndependenceCheck, np.ndarray, int | None]:
    """Check each variable of one group for serial correlation, and batch the rows together.

    The check reports the variable whose lag-1 autocorrelation is largest in
    size. When any variable is past the threshold the rows are cut into the
    same batches for every variable, so a batch mean is still one row.
    """
    count, variables = rows.shape
    rhos = [
        summarize(rows[:, j].tolist()).lag1_autocorrelation if count > 2 else None
        for j in range(variables)
    ]
    known = [(abs(rho), j) for j, rho in enumerate(rhos) if rho is not None]
    worst = max(known)[1] if known else None
    rho = rhos[worst] if worst is not None else None
    correlated = rho is not None and abs(rho) > cfg.rho_threshold
    size = count // cfg.min_batches
    batched = correlated and size >= 2
    check = IndependenceCheck(
        lag1_autocorrelation=rho,
        threshold=cfg.rho_threshold,
        verdict="correlated" if correlated else "independent",
        batched=batched,
        n_batches=cfg.min_batches if batched else None,
    )
    if not batched:
        return check, rows, worst
    means = rows[: cfg.min_batches * size].reshape(cfg.min_batches, size, variables).mean(axis=1)
    return check, means, worst


def _multivariate_groups(groups: object) -> list[np.ndarray]:
    if isinstance(groups, (str, bytes)) or not isinstance(groups, Sequence | np.ndarray):
        raise LssError("groups must be a sequence of groups, each rows of several variables")
    data = []
    for index, group in enumerate(groups):
        try:
            rows = np.asarray(group, dtype=float)
        except (TypeError, ValueError) as error:
            raise LssError(f"group {index} must be rows of numbers of one length") from error
        if rows.ndim != 2 or rows.shape[1] < 1:
            raise LssError(f"group {index} must be rows of numbers of one length")
        if not np.all(np.isfinite(rows)):
            raise LssError(f"group {index} holds a non-finite value")
        data.append(rows)
    if len(data) < 2:
        raise InsufficientDataError("a comparison needs at least two groups")
    widths = sorted({rows.shape[1] for rows in data})
    if len(widths) > 1:
        raise LssError(f"every group must carry the same variables, got row lengths {widths}")
    return data


def _log_determinant(centered: np.ndarray, scale: np.ndarray) -> float:
    """The log of `det(C' C)` for centered rows `C`, from the diagonal of a QR factor."""
    diagonal = np.abs(np.diag(np.linalg.qr(centered / scale, mode="r")))
    if diagonal.min() <= diagonal.max() * centered.shape[1] * np.finfo(float).eps:
        raise SingularCovarianceError(
            "the variables are linearly dependent within the groups to working precision, so "
            "Wilks' lambda is undefined; drop or combine the dependent variables"
        )
    return 2.0 * float(np.sum(np.log(diagonal)))


def compare_many_multivariate(
    groups: Sequence[Sequence[Sequence[float]]] | Sequence[np.ndarray],
    cfg: HypothesisConfig | None = None,
) -> TestResult:
    """Compare the mean vectors of k groups on several variables: Wilks' lambda.

    `groups[g][r][j]` is variable `j` of row `r` in group `g`. Design section
    5.18. With `E` the sums of squares and cross products within the groups
    and `H` those between them, the statistic is

        lambda = det(E) / det(E + H)

    and both determinants come from QR factors of the centered rows, so
    neither matrix is formed. With `p` variables, `h = k - 1`, and `e` the
    within degrees of freedom, the F approximation is

        t   = sqrt((p^2 h^2 - 4) / (p^2 + h^2 - 5)), or 1 when that is 0 / 0
        df1 = p h
        df2 = (e + h - (p + h + 1) / 2) t - (p h - 2) / 2
        F   = ((1 - lambda^(1/t)) / lambda^(1/t)) (df2 / df1)

    The F distribution is exact when `p` is 1 or 2 or `h` is 1 or 2, and an
    approximation otherwise. The result's `statistic` is lambda, its `df` is
    `(df1, df2)`, and the sentence carries F. The effect size is
    `1 - lambda^(1/t)`.

    The assumption checks follow section 5.7.1 with three differences, each
    recorded in the trace. A group is batched when any one of its variables
    is serially correlated, and every variable is cut into the same batches.
    Normality is checked one variable at a time in each group, which joint
    normality requires and does not guarantee. Equal variance is checked one
    variable at a time, and the report carries the variable with the smallest
    p-value; the covariances between variables are not compared. The test is
    Wilks' lambda whatever the checks say, because the design names no other
    test for several variables. The sentence says when a check failed: a
    variable that is not normal, a spread that differs, or a group that is
    serially correlated and too short to batch.

    The more variables a group carries, the more often one of them passes the
    correlation threshold by chance. Batching then costs rows and not
    validity.
    """
    cfg = cfg or HypothesisConfig()
    data = _multivariate_groups(groups)
    variables = data[0].shape[1]
    trace = ["pairing: independent, a multivariate comparison takes no pairing"]
    independence, effective = [], []
    for index, rows in enumerate(data):
        check, used, worst = _joint_batches(rows, cfg)
        independence.append(check)
        effective.append(used)
        trace.append(
            f"independence[{index}]: largest lag-1 r = {check.lag1_autocorrelation}"
            f" on variable {worst}, {check.verdict}"
            + (f", rows batched into {check.n_batches} means" if check.batched else "")
        )
    count = sum(len(rows) for rows in effective)
    error_df = count - len(effective)
    if min(len(rows) for rows in effective) < 3 or error_df < variables:
        raise InsufficientDataError(
            f"{variables} variables in {len(effective)} groups need at least 3 rows in each "
            f"group and {variables} within degrees of freedom, got groups of "
            f"{[len(rows) for rows in effective]}"
        )
    normality = []
    for index, rows in enumerate(effective):
        for j in range(variables):
            check = _normality(rows[:, j].tolist(), cfg)
            normality.append(check)
            trace.append(
                f"normality[{index}] variable {j}: {check.test} statistic "
                f"{check.statistic:.6g}, p {check.p_value:.4g}, {check.verdict}"
            )
    spreads = []
    for j in range(variables):
        result = stats.levene(*[rows[:, j] for rows in effective], center="median")
        spreads.append((float(result.pvalue), j, float(result.statistic)))
    p_spread, j_spread, statistic_spread = min(spreads)
    equal_variance = VarianceCheck(
        test="brown_forsythe_levene",
        statistic=statistic_spread,
        p_value=p_spread,
        verdict="equal" if p_spread > cfg.alpha_assumption else "unequal",
    )
    trace.append(
        f"equal variance: Brown-Forsythe on each variable, smallest p {p_spread:.4g} on "
        f"variable {j_spread}, {equal_variance.verdict}; covariances are not compared"
    )
    outliers = tuple(
        tuple(sorted({i for j in range(variables) for i in _outliers(rows[:, j].tolist())}))
        for rows in data
    )
    trace.append(
        "outliers by median +/- 3 MAD on any variable, reported and kept: "
        f"{[len(found) for found in outliers]}"
    )
    report = AssumptionReport(
        paired=False,
        pairing_lost=False,
        n_per_group=tuple(len(rows) for rows in data),
        n_effective=tuple(len(rows) for rows in effective),
        independence=tuple(independence),
        normality=tuple(normality),
        equal_variance=equal_variance,
        outliers=outliers,
        decision_trace=tuple(trace),
    )

    stacked = np.vstack(effective)
    total = stacked - stacked.mean(axis=0)
    within = np.vstack([rows - rows.mean(axis=0) for rows in effective])
    peaks = np.max(np.abs(within), axis=0)
    if np.any(peaks == 0):
        raise SingularCovarianceError(
            "a variable is constant within every group, so Wilks' lambda is undefined; "
            "drop that variable"
        )
    scale = np.array([2.0 ** math.ceil(math.log2(peak)) for peak in peaks])
    wilks = math.exp(_log_determinant(within, scale) - _log_determinant(total, scale))
    hypothesis_df = len(effective) - 1
    spread = variables**2 + hypothesis_df**2 - 5
    root_order = math.sqrt((variables**2 * hypothesis_df**2 - 4) / spread) if spread > 0 else 1.0
    df1 = float(variables * hypothesis_df)
    df2 = (error_df + hypothesis_df - (variables + hypothesis_df + 1) / 2.0) * root_order - (
        variables * hypothesis_df - 2
    ) / 2.0
    root = wilks ** (1.0 / root_order)
    f_value = (1.0 - root) / root * df2 / df1
    p = float(stats.f.sf(f_value, df1, df2))
    decision: Literal["reject", "fail_to_reject"] = "reject" if p < cfg.alpha else "fail_to_reject"
    normal = all(check.verdict == "accept" for check in normality)
    unbatched = any(check.verdict == "correlated" and not check.batched for check in independence)
    figures = f"Wilks' lambda {wilks:.4g}, F({df1:g}, {df2:g}) = {f_value:.4g}, p = {p:.3g}"
    sentence = (
        f"manova_wilks: the group mean vectors differ ({figures})."
        if decision == "reject"
        else f"manova_wilks: no significant difference at alpha {cfg.alpha:g} ({figures})."
    )
    if not normal or unbatched or equal_variance.verdict == "unequal":
        sentence += " An assumption check failed, and no other test is offered here."
    return TestResult(
        test="manova_wilks",
        family="parametric",
        selection_rule="R-MANOVA",
        why_selected=report,
        statistic=wilks,
        df=(df1, df2),
        p_value=p,
        alpha=cfg.alpha,
        critical_value=None,
        estimate=None,
        estimate_ci=None,
        effect_size=EffectSize(name="wilks_eta_squared", value=1.0 - root),
        mde=None,
        practically_significant=None,
        decision=decision,
        verdict_sentence=sentence,
        n_effective=report.n_effective,
    )


def adjust(results: Sequence[TestResult], method: Literal["bh", "bonferroni"]) -> list[TestResult]:
    """Adjust a family of p-values: Benjamini-Hochberg FDR or Bonferroni.

    Returns new results in the input order, each carrying ``p_adjusted``,
    ``adjustment_method``, ``family_size``, and a decision on the adjusted p.
    """
    m = len(results)
    if m == 0:
        return []
    p_values = [result.p_value for result in results]
    if method == "bonferroni":
        adjusted = [min(1.0, p * m) for p in p_values]
    elif method == "bh":
        order = sorted(range(m), key=lambda i: (p_values[i], i))
        adjusted = [0.0] * m
        running = 1.0
        for rank in range(m, 0, -1):
            index = order[rank - 1]
            running = min(running, p_values[index] * m / rank)
            adjusted[index] = min(running, 1.0)
    else:
        raise LssError(f"unknown adjustment {method!r}; use 'bh' or 'bonferroni'")
    out = []
    for result, p_adj in zip(results, adjusted, strict=True):
        decision = result.decision
        if result.family != "equivalence":
            decision = "reject" if p_adj < result.alpha else "fail_to_reject"
        out.append(
            result.model_copy(
                update={
                    "p_adjusted": p_adj,
                    "adjustment_method": method,
                    "family_size": m,
                    "decision": decision,
                }
            )
        )
    return out


# --------------------------------------------------------------------------
# Correlation
# --------------------------------------------------------------------------


def _coefficient(x: Sequence[float], y: Sequence[float]) -> float:
    """The product-moment correlation of two varying series, from exact sums.

    The sums are exact rationals, so a perfectly linear pair gives exactly 1.0
    or -1.0 and the coefficient never leaves that range.
    """
    fx, fy = [as_fraction(v) for v in x], [as_fraction(v) for v in y]
    n = len(fx)
    mean_x, mean_y = sum(fx, Fraction(0)) / n, sum(fy, Fraction(0)) / n
    sxx = sum(((v - mean_x) ** 2 for v in fx), Fraction(0))
    syy = sum(((v - mean_y) ** 2 for v in fy), Fraction(0))
    sxy = sum(((a - mean_x) * (b - mean_y) for a, b in zip(fx, fy, strict=True)), Fraction(0))
    squared = sxy * sxy / (sxx * syy)
    if squared == 1:
        return 1.0 if sxy > 0 else -1.0
    size = min(math.sqrt(float(squared)), math.nextafter(1.0, 0.0))
    return size if sxy > 0 else -size


def correlate(
    x: Sequence[float],
    y: Sequence[float],
    cfg: HypothesisConfig | None = None,
    *,
    method: CorrelationMethod | None = None,
) -> TestResult:
    """Correlate two series paired by position: Pearson or Spearman, with a Fisher interval.

    The checker picks Pearson when both series pass the normality test and
    Spearman otherwise. ``method`` overrides the choice, and the result then
    records ``selection_rule="R-CALLER-OVERRIDE"`` with the checker's report.

    ``statistic`` and ``estimate`` are the coefficient ``r``. It is tested as
    ``t = r sqrt((n - 2) / (1 - r^2))`` on ``n - 2`` degrees of freedom, and its
    interval is ``tanh(atanh(r) +/- z / sqrt(n - 3))``. Spearman is the same
    arithmetic on the ranks, with ties given their average rank. A coefficient
    of exactly 1 or -1 has a p-value of 0 and an interval of that one point.

    The p-value and the interval treat the pairs as independent draws. The
    lag-1 autocorrelation of each series is reported in the trace and nothing
    is adjusted for it.
    """
    cfg = cfg or HypothesisConfig()
    xs, ys = _floats(x, "x"), _floats(y, "y")
    if len(xs) != len(ys):
        raise LssError(f"x and y must have the same length, got {len(xs)} and {len(ys)}")
    n = len(xs)
    if n < 4:
        raise InsufficientDataError("a correlation needs four or more pairs")
    for name, series in (("x", xs), ("y", ys)):
        if min(series) == max(series):
            raise InsufficientDataError(f"{name} is constant, so its correlation is undefined")

    trace = ["pairing: paired by position"]
    independence = []
    normality = []
    for name, series in (("x", xs), ("y", ys)):
        rho = summarize(series).lag1_autocorrelation
        correlated = rho is not None and abs(rho) > cfg.rho_threshold
        independence.append(
            IndependenceCheck(
                lag1_autocorrelation=rho,
                threshold=cfg.rho_threshold,
                verdict="correlated" if correlated else "independent",
                batched=False,
                n_batches=None,
            )
        )
        trace.append(
            f"independence[{name}]: lag-1 r = {rho}, "
            f"{'correlated, reported and not adjusted for' if correlated else 'independent'}"
        )
    for name, series in (("x", xs), ("y", ys)):
        check = _normality(series, cfg)
        normality.append(check)
        trace.append(
            f"normality[{name}]: {check.test} statistic {check.statistic:.6g}, "
            f"p {check.p_value:.4g}, {check.verdict}"
        )
    outliers = (_outliers(xs), _outliers(ys))
    trace.append(f"outliers by median +/- 3 MAD, reported and kept: {[len(o) for o in outliers]}")
    report = AssumptionReport(
        paired=True,
        pairing_lost=False,
        n_per_group=(n, n),
        n_effective=(n, n),
        independence=tuple(independence),
        normality=tuple(normality),
        equal_variance=None,
        outliers=outliers,
        decision_trace=tuple(trace),
    )
    selected: CorrelationMethod
    if all(check.verdict == "accept" for check in normality):
        selected, rule = "pearson", "R-PEARSON"
    else:
        selected, rule = "spearman", "R-SPEARMAN"
    if method is not None:
        if method not in ("pearson", "spearman"):
            raise LssError(f"correlation method {method!r} is not one of pearson, spearman")
        selected, rule = method, "R-CALLER-OVERRIDE"

    if selected == "pearson":
        r = _coefficient(xs, ys)
    else:
        rank_x = [float(v) for v in stats.rankdata(xs, method="average")]
        rank_y = [float(v) for v in stats.rankdata(ys, method="average")]
        r = _coefficient(rank_x, rank_y)
    level = 1.0 - cfg.alpha
    df = float(n - 2)
    if abs(r) == 1.0:
        p = 0.0
        ci = Interval(lower=r, upper=r, level=level)
    else:
        t_value = r * math.sqrt(df / (1.0 - r * r))
        p = float(2.0 * stats.t.sf(abs(t_value), df))
        half = float(stats.norm.isf(cfg.alpha / 2.0)) / math.sqrt(n - 3)
        z = math.atanh(r)
        ci = Interval(lower=math.tanh(z - half), upper=math.tanh(z + half), level=level)
    decision: Literal["reject", "fail_to_reject"] = "reject" if p < cfg.alpha else "fail_to_reject"
    found = (
        f"a statistically significant correlation (p = {p:.3g})"
        if decision == "reject"
        else f"no significant correlation at alpha {cfg.alpha:g} (p = {p:.3g})"
    )
    return TestResult(
        test=selected,
        family="parametric" if selected == "pearson" else "nonparametric",
        selection_rule=rule,
        why_selected=report,
        statistic=r,
        df=(df,),
        p_value=p,
        alpha=cfg.alpha,
        critical_value=None,
        estimate=r,
        estimate_ci=ci,
        effect_size=EffectSize(
            name="pearson_r" if selected == "pearson" else "spearman_rho", value=r, ci=ci
        ),
        mde=None,
        practically_significant=None,
        decision=decision,
        verdict_sentence=(
            f"{selected}: r = {r:.6g} ({level:.0%} CI {ci.lower:.6g} to {ci.upper:.6g}), {found}."
        ),
        n_effective=(n,),
    )
