"""Behavior of the assumption checker, the test selector, and the tests.

The two-sample t example of the NIST/SEMATECH e-Handbook, section 1.3.5.3, on
AUTO83B is reproduced here to every printed digit. It does not arm gate
VAL-GATE-MTB-003, whose assertion also needs the assumption checker to select
the test the page ran. The page states "We assume that the variances for the
two samples are equal" and runs the pooled t; it does not test normality. On
this data the US sample fails the Anderson-Darling test by a wide margin, so
the checker selects Mann-Whitney, and ``test_the_checker_does_not_select_the_
pages_test_on_auto83b`` records that outcome rather than tuning the checker
to agree. The Minitab Mann-Whitney example the gate also names could not be
retrieved. Both reasons are recorded on the gate in gates.yaml.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from twinflow.lss.hypothesis import (
    HypothesisConfig,
    adjust,
    anderson_darling,
    check_assumptions,
    compare,
    compare_many,
    equivalence,
    one_way_anova,
)

AUTO83B = Path(__file__).resolve().parent / "fixtures" / "handbook" / "AUTO83B.DAT"


def _auto83b() -> tuple[list[float], list[float]]:
    lines = AUTO83B.read_text(encoding="ascii").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("-----")) + 1
    us, japan = [], []
    for line in lines[start:]:
        fields = line.split()
        if len(fields) != 2:
            continue
        us.append(float(fields[0]))
        if float(fields[1]) >= 0:  # the file's -999 marks a missing Japanese car
            japan.append(float(fields[1]))
    return us, japan


def test_the_handbook_two_sample_t_example_reproduces_every_printed_digit() -> None:
    """e-Handbook 1.3.5.3: T = -12.62059, nu = 326, critical value 1.9673.

    The page also prints the summary statistics: n 249 and 79, means 20.14458
    and 30.48101, standard deviations 6.41470 and 6.10771, pooled sd 6.34260.
    """
    us, japan = _auto83b()
    assert (len(us), len(japan)) == (249, 79)
    # The page treats the observations as independent. The file lists the cars
    # in an order that leaves lag-1 autocorrelation above the default 0.1, which
    # would switch the checker to batch means, so the reproduction states the
    # page's assumption explicitly instead.
    independent = HypothesisConfig(rho_threshold=1.0)
    result = compare(us, japan, independent, test="pooled_t")
    assert result.selection_rule == "R-CALLER-OVERRIDE"
    assert result.statistic is not None and result.critical_value is not None
    assert result.estimate is not None
    assert abs(result.statistic - -12.62059) <= 0.5e-5
    assert result.df == (326.0,)
    assert abs(result.critical_value - 1.9673) <= 0.5e-4
    pooled_sd = result.estimate / result.statistic / math.sqrt(1 / 249 + 1 / 79)
    assert abs(pooled_sd - 6.34260) <= 0.5e-5
    assert result.decision == "reject"


def test_the_checker_does_not_select_the_pages_test_on_auto83b() -> None:
    us, japan = _auto83b()
    result = compare(us, japan, HypothesisConfig(prefer_welch=False))
    report = result.why_selected
    assert report is not None
    assert report.independence[0].verdict == "correlated"
    assert report.normality[0].verdict == "reject"
    # Without batching the raw US sample fails harder still.
    raw = compare(us, japan, HypothesisConfig(prefer_welch=False, rho_threshold=1.0))
    assert raw.why_selected is not None
    assert raw.why_selected.normality[0].statistic > 4.0
    assert raw.test == "mann_whitney"
    assert report.equal_variance is not None and report.equal_variance.verdict == "equal"
    assert result.test == "mann_whitney"
    assert result.selection_rule == "R-MANN-WHITNEY"


def test_anderson_darling_matches_scipy_statistic() -> None:
    us, _ = _auto83b()
    from scipy import stats

    raw = float(stats.anderson(us, dist="norm", method="interpolate").statistic)
    n = len(us)
    assert anderson_darling(us).statistic == pytest.approx(
        raw * (1 + 0.75 / n + 2.25 / n**2), rel=1e-10
    )


def test_welch_is_the_default_for_normal_independent_samples() -> None:
    a = [10.1, 9.8, 10.3, 10.0, 9.9, 10.2, 10.4, 9.7, 10.0, 10.1]
    b = [10.9, 11.2, 10.8, 11.1, 11.0, 10.7, 11.3, 11.0, 10.9, 11.1]
    result = compare(a, b)
    assert result.test == "welch_t"
    assert result.decision == "reject"
    assert result.estimate == pytest.approx(sum(a) / 10 - sum(b) / 10)
    assert result.effect_size is not None and result.effect_size.ci is not None
    assert result.effect_size.ci.lower < result.effect_size.value < result.effect_size.ci.upper


def test_pairing_is_decided_by_the_crn_record_and_its_loss_is_reported() -> None:
    a = [5.0, 6.1, 7.2, 8.0, 9.1, 10.2, 11.0, 12.1]
    b = [5.2, 6.0, 7.5, 8.3, 9.0, 10.6, 11.4, 12.2]
    kept = check_assumptions([a, b], crn_integrity={"arrivals": (40, 40), "service": (8, 8)})
    assert kept.paired and not kept.pairing_lost
    lost = check_assumptions([a, b], crn_integrity={"arrivals": (40, 41), "service": (8, 8)})
    assert not lost.paired and lost.pairing_lost
    assert "arrivals" in lost.decision_trace[0]


def test_serial_correlation_switches_to_batch_means() -> None:
    walk = [math.sin(i / 15.0) + i * 0.001 for i in range(600)]
    report = check_assumptions([walk, [w + 0.5 for w in walk]])
    assert report.independence[0].verdict == "correlated"
    assert report.independence[0].batched
    assert report.n_effective == (30, 30)


def test_practical_significance_renders_all_four_quadrants() -> None:
    base = [100.0 + 0.1 * ((i * 7) % 11 - 5) for i in range(40)]
    cfg = HypothesisConfig(min_meaningful_difference=1.0)
    big = compare([v + 3.0 for v in base], base, cfg, test="welch_t")
    assert big.decision == "reject" and big.practically_significant is True
    small = compare([v + 0.2 for v in base], base, cfg, test="welch_t")
    assert small.decision == "reject" and small.practically_significant is False
    same = compare([v + 0.001 for v in base], base, cfg, test="welch_t")
    assert same.decision == "equivalent"
    noisy = [100.0 + 3.0 * ((i * 7) % 11 - 5) for i in range(6)]
    unclear = compare([v + 0.5 for v in noisy], noisy, cfg, test="welch_t")
    assert unclear.decision == "inconclusive"
    sentences = {big.verdict_sentence, small.verdict_sentence, same.verdict_sentence,
                 unclear.verdict_sentence}  # fmt: skip
    assert len(sentences) == 4


def test_tost_declares_equivalence_inside_the_margin() -> None:
    a = [10.0 + 0.01 * ((i * 5) % 7 - 3) for i in range(50)]
    b = [v + 0.002 for v in a]
    assert equivalence(a, b, margin=0.05).decision == "equivalent"
    assert equivalence(a, [v + 0.2 for v in a], margin=0.05).decision == "inconclusive"


def test_one_way_anova_agrees_with_scipy() -> None:
    from scipy import stats

    groups = [[6.9, 5.4, 5.8, 4.6, 4.0], [8.3, 6.8, 7.8, 9.2, 6.5], [8.0, 10.5, 8.1, 6.9, 9.3]]
    table = one_way_anova(groups)
    reference = stats.f_oneway(*groups)
    assert table.f == pytest.approx(float(reference.statistic), rel=1e-12)
    assert table.p_value == pytest.approx(float(reference.pvalue), rel=1e-9)
    assert compare_many(groups).test == "one_way_anova"


def test_benjamini_hochberg_and_bonferroni() -> None:
    a = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    results = [compare(a, [v + shift for v in a], test="welch_t") for shift in (0.0, 0.5, 4.0, 6.0)]
    p = [r.p_value for r in results]
    bonferroni = adjust(results, "bonferroni")
    assert [r.p_adjusted for r in bonferroni] == [min(1.0, 4 * v) for v in p]
    bh = adjust(results, "bh")
    order = sorted(range(4), key=lambda i: p[i])
    expected = [0.0] * 4
    running = 1.0
    for rank in range(4, 0, -1):
        running = min(running, p[order[rank - 1]] * 4 / rank)
        expected[order[rank - 1]] = running
    assert [r.p_adjusted for r in bh] == pytest.approx(expected)
    assert all(r.family_size == 4 and r.adjustment_method == "bh" for r in bh)
