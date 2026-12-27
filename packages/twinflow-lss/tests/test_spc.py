"""Behavior of chart selection, phase I refusals, and attribute-chart limits."""

from __future__ import annotations

import pytest

from twinflow.lss.errors import InsufficientDataError, LssError, UnsupportedChartError
from twinflow.lss.spc import (
    CONSTANTS,
    ChartSpec,
    ControlChart,
    LimitPolicy,
    select_chart,
)


@pytest.mark.parametrize(
    ("args", "kwargs", "expected"),
    [
        (("continuous", 1), {}, "i_mr"),
        (("continuous", 2), {}, "xbar_r"),
        (("continuous", 8), {}, "xbar_r"),
        (("continuous", 9), {}, "xbar_s"),
        (("continuous", 5), {"xbar_s_min_n": 5}, "xbar_s"),
        (("binary", 50), {}, "np"),
        (("binary", 50), {"constant_size": False}, "p"),
        (("count",), {}, "c"),
        (("count",), {"constant_size": False}, "u"),
    ],
)
def test_select_chart_follows_the_decision_tree(args, kwargs, expected) -> None:
    spec = select_chart(*args, **kwargs)
    assert spec.chart_type == expected
    assert spec.rationale


def test_the_stream_does_not_change_the_tree() -> None:
    observed = select_chart("continuous", 1, stream="observed")
    residual = select_chart("continuous", 1, stream="residual")
    assert observed.chart_type == residual.chart_type
    assert residual.stream == "residual"


def test_an_incompatible_chart_and_data_type_is_rejected() -> None:
    with pytest.raises(ValueError, match="cannot chart continuous"):
        ChartSpec(chart_type="p", data_type="continuous")


def test_phase_one_refuses_a_short_baseline() -> None:
    chart = ControlChart(select_chart("continuous", 1))
    with pytest.raises(InsufficientDataError, match="at least 100 points"):
        chart.fit([1.0, 2.0, 3.0] * 10)


def test_cusum_is_named_but_not_fitted_yet() -> None:
    with pytest.raises(UnsupportedChartError):
        ControlChart(ChartSpec(chart_type="cusum", data_type="continuous"))


def test_c_chart_clamps_and_records_a_negative_lcl() -> None:
    counts = [1, 0, 2, 1, 0, 1, 3, 0, 1, 2] * 3
    chart = ControlChart(select_chart("count"))
    fit = chart.fit(counts)
    assert fit.lcl_clamped
    assert min(fit.lcl) == 0.0
    assert fit.zone_validity is False


def test_low_count_charts_suppress_the_zone_rules() -> None:
    """With c-bar below 5 only rule 1 and the alternation test stay armed (design 5.4)."""
    chart = ControlChart(select_chart("count"))
    fit = chart.fit([1, 0, 2, 1, 0, 1, 3, 0, 1, 2] * 3)
    fired = {v.rule_id for v in chart.evaluate([2] * 12, fit)}
    assert fired == set()


def test_xbar_s_uses_c4_and_the_s_chart() -> None:
    groups = [[float((i * 7 + j * 3) % 11) for j in range(10)] for i in range(25)]
    chart = ControlChart(select_chart("continuous", 10))
    fit = chart.fit(groups)
    assert fit.estimator == "sbar_c4"
    assert fit.dispersion is not None and fit.dispersion.kind == "s"
    s_bar = fit.dispersion.center_line
    assert fit.sigma_hat == pytest.approx(s_bar / CONSTANTS.c4(10))
    assert fit.dispersion.ucl == pytest.approx(CONSTANTS.B4(10) * s_bar)


def test_c4_matches_its_closed_form_and_the_constants_are_consistent() -> None:
    assert CONSTANTS.c4(2) == pytest.approx((2 / 3.141592653589793) ** 0.5, rel=1e-14)
    for n in range(2, 26):
        assert CONSTANTS.A2(n) == pytest.approx(3 / (CONSTANTS.d2(n) * n**0.5), rel=1e-14)
        assert CONSTANTS.d2(n) > CONSTANTS.d2(n - 1) if n > 2 else True


@pytest.mark.parametrize("rule_set", ["western_electric", "nelson"])
def test_an_ewma_point_outside_its_own_limits_fires_rule_one(rule_set) -> None:
    """At L = 2.7, the default of design section 6, the limit is inside three sigma."""
    spec = ChartSpec(
        chart_type="ewma",
        data_type="continuous",
        rule_sets=(rule_set,),
        params={"lambda": 0.2, "L": 2.7},
    )
    chart = ControlChart(spec)
    fit = chart.from_standard(0.0, 1.0)
    series = [0.0] * 30 + [4.75]
    plotted = chart.points(series, fit)

    # The point is between the limit and three sigma.
    assert plotted.ucl[-1] < plotted.statistic[-1] < 3.0 * plotted.point_sigma[-1]
    # Thirty points on the center line also fire Nelson test 7.
    (violation,) = [one for one in chart.evaluate(series, fit) if one.rule_number == 1]
    assert violation.evidence_window.start_index == 30


@pytest.mark.parametrize(
    ("multiplier", "inside", "outside"), [(2.5, 2.5, 2.75), (3.0, 3.0, 3.25), (3.5, 3.5, 3.75)]
)
def test_rule_one_reads_the_limit_the_chart_draws(multiplier, inside, outside) -> None:
    spec = ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=("western_electric",))
    chart = ControlChart(spec, LimitPolicy(sigma_multiplier=multiplier))
    fit = chart.from_standard(0.0, 1.0)

    assert chart.points([outside], fit).ucl == (multiplier,)
    assert chart.evaluate([inside, -inside], fit) == []
    assert [v.direction for v in chart.evaluate([outside, -outside], fit)] == ["above", "below"]


def test_the_fit_id_is_deterministic() -> None:
    values = [float((i * 13) % 17) for i in range(100)]
    chart = ControlChart(select_chart("continuous", 1))
    assert chart.fit(values).fit_id == chart.fit(values).fit_id
    policy = LimitPolicy(min_points_individuals=100)
    other = ControlChart(select_chart("continuous", 1, chart_id="other"), policy)
    assert other.fit(values).fit_id != chart.fit(values).fit_id


def test_two_fits_with_different_limits_have_different_ids() -> None:
    individuals = select_chart("continuous", 1)
    ids = {
        ControlChart(individuals, LimitPolicy(sigma_multiplier=k)).from_standard(0.0, 1.0).fit_id
        for k in (2.5, 3.0, 3.5)
    }
    subgroups = {
        ControlChart(select_chart("continuous", n)).from_standard(0.0, 1.0).fit_id for n in (4, 5)
    }

    assert len(ids) == 3
    assert len(subgroups) == 2


def test_a_fit_at_the_default_limits_keeps_the_id_a_recorded_run_holds() -> None:
    """The recorded answers of the hosted demo are keyed on a prompt that names it."""
    chart = ControlChart(select_chart("continuous", 1, chart_id="recorded"))
    assert chart.from_standard(0.0, 1.0).fit_id == "fit-c0485c135d46c63c"


def test_a_series_in_the_wrong_shape_is_named_as_such() -> None:
    individuals = ControlChart(select_chart("continuous", 1))
    with pytest.raises(LssError, match="found a nested sequence"):
        individuals.fit([[1.0, 2.0]] * 100)
    subgroups = ControlChart(select_chart("continuous", 5))
    with pytest.raises(LssError, match="found a bare number"):
        subgroups.fit([1.0] * 125)
