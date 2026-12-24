"""Chart statistics: checks VG-CHT-01 to VG-CHT-05.

docs/design/lss-engine.md sections 7.5.6 and 7.5.9 state the five checks. Each
expected value here is worked by hand in the test that uses it, or comes from
counting every arrangement, or from numpy's histogram estimators.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from itertools import combinations, groupby

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import stats

from twinflow.lss import charts
from twinflow.lss.capability import SpecLimits
from twinflow.lss.charts import (
    box_plot,
    concentration,
    histogram,
    hoddow,
    pareto,
    pie,
    run_chart,
)
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.rng import StreamRegistry

STREAM = "lss.testing.charts"

names = st.text(alphabet="abcdefgh", min_size=1, max_size=4)
count_maps = st.dictionaries(names, st.integers(min_value=0, max_value=10_000), max_size=8)


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


# VG-CHT-01


def test_vg_cht_01_a_pareto_sorts_by_count_then_name_and_ends_on_one() -> None:
    result = pareto({"damaged": 12, "late": 30, "wrong_item": 12, "other": 6})

    assert result.total == 60
    assert [row.category for row in result.rows] == ["late", "damaged", "wrong_item", "other"]
    assert [row.count for row in result.rows] == [30, 12, 12, 6]
    assert [row.share for row in result.rows] == [0.5, 0.2, 0.2, 0.1]
    assert [row.cumulative_share for row in result.rows] == [0.5, 0.7, 0.9, 1.0]


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(counts=count_maps)
def test_vg_cht_01_holds_for_any_counts(counts: dict[str, int]) -> None:
    result = pareto(counts)

    keys = [(-row.count, row.category) for row in result.rows]
    assert keys == sorted(keys)
    assert {row.category: row.count for row in result.rows} == counts
    assert result.total == sum(counts.values())
    cumulative = [row.cumulative_share for row in result.rows]
    assert cumulative == sorted(cumulative)
    if result.total:
        assert cumulative[-1] == 1.0
        assert math.fsum(row.share for row in result.rows) == pytest.approx(1.0, rel=1e-12)


def test_a_pareto_of_nothing_has_no_rows_and_a_total_of_zero_has_no_shares() -> None:
    assert pareto({}).rows == () and pareto({}).total == 0

    empty = pareto({"late": 0, "damaged": 0})

    assert [row.category for row in empty.rows] == ["damaged", "late"]
    assert [(row.share, row.cumulative_share) for row in empty.rows] == [(0.0, 0.0), (0.0, 0.0)]


@pytest.mark.parametrize(
    "counts",
    [{"late": -1}, {"late": 1.5}, {"late": True}, {3: 1}, [("late", 1)]],
    ids=["negative", "fraction", "bool", "name not text", "not a mapping"],
)
def test_a_pareto_and_a_pie_refuse_what_is_not_a_count(counts) -> None:
    with pytest.raises(LssError):
        pareto(counts)
    with pytest.raises(LssError):
        pie(counts)


# VG-CHT-02


def test_vg_cht_02_sturges_is_the_ceiling_of_log2_n_plus_one() -> None:
    result = histogram(list(range(1, 17)), rule="sturges")

    # log2(16) is 4, so 5 bins over a range of 15: width 3.
    assert (result.bin_count, result.bin_width, result.rule_width) == (5, 3.0, None)
    assert result.edges == (1.0, 4.0, 7.0, 10.0, 13.0, 16.0)
    # A value on an edge goes to the bin on its right, and 16 stays in the last bin.
    assert result.counts == (3, 3, 3, 3, 4)
    assert result.quantile_method is None
    # log2(17) is past 4, so its ceiling is 5.
    assert histogram(list(range(1, 18))).bin_count == 6
    assert histogram([1.0, 2.0]).bin_count == 2


def test_vg_cht_02_scott_is_its_constant_times_s_over_the_cube_root_of_n() -> None:
    result = histogram(list(range(1, 17)), rule="scott")

    # The sum of squares of 1..16 about 8.5 is 16 * 255 / 12 = 340, on 15 degrees of freedom.
    expected = (24.0 * math.sqrt(math.pi)) ** (1.0 / 3.0) * math.sqrt(340.0 / 15.0) / 16 ** (1 / 3)
    assert result.rule_width == pytest.approx(expected, rel=1e-12)
    assert expected == pytest.approx(6.5955, abs=5e-5)
    # 15 / 6.5955 is 2.27, so 3 bins of width 5.
    assert (result.bin_count, result.bin_width) == (3, 5.0)
    assert result.counts == (5, 5, 6)


def test_vg_cht_02_freedman_diaconis_is_twice_the_iqr_over_the_cube_root_of_n() -> None:
    hinges = histogram(list(range(1, 17)), rule="freedman_diaconis")
    linear = histogram(list(range(1, 17)), rule="freedman_diaconis", quantile_method="linear")

    # Hinges of 1..16 are 4.5 and 12.5, an IQR of 8.
    assert hinges.rule_width == pytest.approx(2.0 * 8.0 / 16 ** (1 / 3), rel=1e-12)
    assert hinges.quantile_method == "tukey_hinges"
    # Linear quartiles of 1..16 are 4.75 and 12.25, an IQR of 7.5.
    assert linear.rule_width == pytest.approx(2.0 * 7.5 / 16 ** (1 / 3), rel=1e-12)
    assert linear.quantile_method == "linear"
    assert (hinges.bin_count, linear.bin_count) == (3, 3)


def test_vg_cht_02_the_rules_keep_their_relation_on_a_normal_sample() -> None:
    # 1,001 evenly spaced normal quantiles: a sample shaped as the distribution is.
    sample = stats.norm.ppf((np.arange(1001) + 0.5) / 1001).tolist()

    scott = histogram(sample, rule="scott").rule_width
    diaconis = histogram(sample, rule="freedman_diaconis", quantile_method="linear").rule_width

    assert scott is not None and diaconis is not None
    # On a normal the IQR is 1.349 sigma, so the two widths stand as 2 * 1.349 to 3.4908.
    relation = 2.0 * (stats.norm.ppf(0.75) - stats.norm.ppf(0.25)) / charts._SCOTT
    assert relation == pytest.approx(0.7729, abs=5e-5)
    assert diaconis / scott == pytest.approx(relation, rel=5e-3)


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_the_bins_agree_with_the_numpy_estimators(seed: int) -> None:
    sample = _stream(seed).normal(50.0, 4.0, 137)

    for rule, numpy_name in (("sturges", "sturges"), ("freedman_diaconis", "fd")):
        result = histogram(sample.tolist(), rule=rule, quantile_method="linear")
        edges = np.histogram_bin_edges(sample, bins=numpy_name)
        assert result.edges == pytest.approx(edges.tolist(), rel=1e-12)
        assert list(result.counts) == np.histogram(sample, bins=edges)[0].tolist()

    # numpy takes the standard deviation on n, and this module on n - 1.
    scott = histogram(sample.tolist(), rule="scott").rule_width
    numpy_width = (24.0 * math.sqrt(math.pi) / sample.size) ** (1.0 / 3.0) * float(np.std(sample))
    assert scott == pytest.approx(numpy_width * math.sqrt(137 / 136), rel=1e-12)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(
    sample=st.lists(st.integers(min_value=-500, max_value=500), min_size=2, max_size=60),
    rule=st.sampled_from(["sturges", "scott"]),
)
def test_every_value_lands_in_one_bin(sample: list[int], rule: charts.HistogramRule) -> None:
    if rule == "scott" and len(set(sample)) == 1:
        return
    result = histogram([value / 4 for value in sample], rule=rule)

    assert sum(result.counts) == result.n == len(sample)
    assert len(result.edges) == result.bin_count + 1 == len(result.counts) + 1
    assert list(result.edges) == sorted(result.edges)
    if len(set(sample)) > 1:
        assert (result.edges[0], result.edges[-1]) == (min(sample) / 4, max(sample) / 4)


def test_a_ratio_that_is_a_whole_number_gives_that_many_bins() -> None:
    # Hinges 1.5 and 2.5, so the IQR is 1, and 8 ** (-1/3) is one half: the width is 1.
    result = histogram([0, 1.4, 1.6, 2, 2, 2.4, 2.6, 4], rule="freedman_diaconis")

    assert result.rule_width == pytest.approx(1.0, rel=1e-12)
    assert result.bin_count == 4
    assert result.edges == (0.0, 1.0, 2.0, 3.0, 4.0)
    assert result.counts == (1, 2, 4, 1)


def test_a_sample_of_one_distinct_value_gets_one_bin_of_width_one() -> None:
    for rule in ("sturges", "freedman_diaconis", "scott"):
        result = histogram([7.0, 7.0, 7.0], rule=rule)
        assert (result.bin_count, result.edges, result.counts) == (1, (6.5, 7.5), (3,))
    assert histogram([7.0]).counts == (1,)


def test_a_histogram_counts_what_falls_outside_the_spec() -> None:
    sample = [9.2, 9.4, 9.9, 10.0, 10.3, 10.6, 10.7, 11.0]
    spec = SpecLimits(lsl=9.4, usl=10.6)

    both = histogram(sample, spec)
    upper_only = histogram(sample, SpecLimits(usl=10.6))

    # A value on a limit is inside it.
    assert (both.below_lsl, both.above_usl, both.spec) == (1, 2, spec)
    assert (upper_only.below_lsl, upper_only.above_usl) == (None, 2)
    assert histogram(sample).spec is None and histogram(sample).below_lsl is None


def test_a_histogram_refuses_what_it_cannot_bin() -> None:
    with pytest.raises(InsufficientDataError, match="at least 1 value"):
        histogram([])

    with pytest.raises(LssError, match="interquartile range is zero"):
        histogram([1, 5, 5, 5, 5, 5, 5, 9], rule="freedman_diaconis")
    with pytest.raises(LssError, match="not one of sturges"):
        histogram([1.0, 2.0], rule="doane")  # ty: ignore[invalid-argument-type]
    with pytest.raises(LssError, match="not one of tukey_hinges"):
        histogram([1.0, 2.0], quantile_method="median")  # ty: ignore[invalid-argument-type]
    bad_samples: list[list] = [[1.0, "2"], [1.0, True], [1.0, math.nan], [1.0, math.inf]]
    for bad in bad_samples:
        with pytest.raises(LssError, match="numbers"):
            histogram(bad)


# VG-CHT-03


def _every_arrangement(n1: int, n2: int):
    """Each arrangement of n1 highs and n2 lows, as its run count and its longest run."""
    for highs in combinations(range(n1 + n2), n1):
        sides = [index in highs for index in range(n1 + n2)]
        lengths = [len(list(run)) for _, run in groupby(sides)]
        yield len(lengths), max(lengths)


def _series(sides: str) -> list[float]:
    """A series whose median is 0: `H` above it, `L` below it, `M` on it.

    Enough points on the median follow the sides to hold the median at 0 when
    the two sides differ in count.
    """
    padding = "M" * (abs(sides.count("H") - sides.count("L")) + 2)
    return [{"H": 1.0, "L": -1.0, "M": 0.0}[side] for side in sides + padding]


def test_vg_cht_03_a_shifted_series_has_two_runs_where_six_are_expected() -> None:
    result = run_chart([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])

    assert (result.median, result.n1, result.n2, result.on_median) == (5.5, 5, 5, 0)
    # Five below, then five above. Expected runs: 1 + 2 * 5 * 5 / 10.
    assert (result.runs_about_median, result.expected_runs, result.longest_run) == (2, 6.0, 5)
    # Of the 252 arrangements of five and five, 2 have two runs.
    assert result.runs_p_few == pytest.approx(2 / 252, rel=1e-12)
    assert result.runs_p_many == 1.0
    # A block of five can sit in 6 places among the other five, for either side, and
    # the two arrangements of two runs are counted in both: 6 + 6 - 2.
    assert result.longest_run_p == pytest.approx(10 / 252, rel=1e-12)
    assert result.patterns == {"runs_about_median": "too_few", "longest_run": "long"}


def test_vg_cht_03_an_alternating_series_has_ten_runs_where_six_are_expected() -> None:
    result = run_chart([1, 10, 2, 9, 3, 8, 4, 7, 5, 6])

    assert (result.runs_about_median, result.expected_runs, result.longest_run) == (10, 6.0, 1)
    assert result.runs_p_many == pytest.approx(2 / 252, rel=1e-12)
    assert (result.runs_p_few, result.longest_run_p) == (1.0, 1.0)
    assert result.patterns == {"runs_about_median": "too_many", "longest_run": "none"}


def test_vg_cht_03_a_point_on_the_median_is_in_no_run_and_ends_none() -> None:
    result = run_chart([3, 5, 5, 7, 1, 5, 9, 2, 8])

    # Sorted: 1 2 3 5 5 5 7 8 9. Off the median: low high low high low high.
    assert (result.n, result.median, result.on_median) == (9, 5.0, 3)
    assert (result.n1, result.n2) == (3, 3)
    # Expected runs: 1 + 2 * 3 * 3 / 6.
    assert (result.runs_about_median, result.expected_runs, result.longest_run) == (6, 4.0, 1)
    # A point on the median between two highs leaves them in one run.
    joined = run_chart(_series("HMHLL"))
    assert (joined.runs_about_median, joined.longest_run) == (2, 2)
    assert result.patterns == {"runs_about_median": "none", "longest_run": "none"}


@pytest.mark.parametrize(("n1", "n2"), [(1, 1), (2, 5), (4, 4), (5, 3), (6, 6), (1, 7), (7, 2)])
def test_the_counts_of_arrangements_are_what_counting_every_one_gives(n1: int, n2: int) -> None:
    seen = list(_every_arrangement(n1, n2))

    assert len(seen) == math.comb(n1 + n2, n1)
    for runs in range(1, n1 + n2 + 1):
        assert charts._with_runs(n1, n2, runs) == sum(found == runs for found, _ in seen)
    for longest in range(1, n1 + n2 + 1):
        assert charts._arrangements(n1, n2, longest) == sum(run <= longest for _, run in seen)
    # The Wald-Wolfowitz expected count is the mean over every arrangement.
    mean = Fraction(sum(found for found, _ in seen), len(seen))
    assert mean == 1 + Fraction(2 * n1 * n2, n1 + n2)


@pytest.mark.parametrize("sides", ["HHLHLLLHHL", "LLLLHHLHHHH", "HLHLHLHL", "HHHHHHL", "LHHLL"])
def test_the_three_probabilities_are_tail_shares_of_every_arrangement(sides: str) -> None:
    result = run_chart(_series(sides))
    seen = list(_every_arrangement(sides.count("H"), sides.count("L")))

    few = sum(runs <= result.runs_about_median for runs, _ in seen) / len(seen)
    many = sum(runs >= result.runs_about_median for runs, _ in seen) / len(seen)
    long = sum(longest >= result.longest_run for _, longest in seen) / len(seen)
    assert result.runs_p_few == pytest.approx(few, rel=1e-12)
    assert result.runs_p_many == pytest.approx(many, rel=1e-12)
    assert result.longest_run_p == pytest.approx(long, rel=1e-12)


def test_a_verdict_follows_alpha() -> None:
    series = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]

    # P(runs <= 2) is 2 / 252, about 0.0079, and P(longest >= 5) is 10 / 252, about 0.0397.
    assert run_chart(series, alpha=0.01).patterns == {
        "runs_about_median": "none",
        "longest_run": "none",
    }
    assert run_chart(series, alpha=0.02).patterns["runs_about_median"] == "too_few"
    assert run_chart(series, alpha=0.04).patterns["longest_run"] == "long"
    assert run_chart(series, alpha=0.03).patterns["longest_run"] == "none"


def test_a_series_with_one_side_empty_has_one_run_and_no_verdict() -> None:
    result = run_chart([4, 4, 4, 1])

    assert (result.median, result.n1, result.n2, result.on_median) == (4.0, 0, 1, 3)
    assert (result.runs_about_median, result.expected_runs, result.longest_run) == (1, 1.0, 1)
    assert (result.runs_p_few, result.runs_p_many, result.longest_run_p) == (1.0, 1.0, 1.0)
    assert result.patterns == {"runs_about_median": "none", "longest_run": "none"}


def test_a_long_series_is_judged_without_listing_its_arrangements() -> None:
    noise = _stream(11).standard_normal(400)
    drift = [float(value) + (1.5 if index >= 200 else 0.0) for index, value in enumerate(noise)]

    steady = run_chart(noise.tolist())
    shifted = run_chart(drift)

    assert steady.n1 == steady.n2 == 200
    assert 0.0 < steady.runs_p_few < 1.0 and 0.0 < steady.longest_run_p <= 1.0
    assert shifted.patterns["runs_about_median"] == "too_few"
    assert shifted.runs_about_median < steady.runs_about_median


def test_a_run_chart_refuses_what_has_no_run() -> None:
    with pytest.raises(InsufficientDataError, match="at least 1 point"):
        run_chart([])
    with pytest.raises(LssError, match="every point sits on the median"):
        run_chart([2.0, 2.0, 2.0])
    with pytest.raises(LssError, match="numbers"):
        run_chart([1.0, None, 3.0])  # ty: ignore[invalid-argument-type]
    for alpha in (0.0, 1.0, -0.1):
        with pytest.raises(LssError, match="alpha"):
            run_chart([1.0, 2.0, 3.0], alpha=alpha)


# VG-CHT-04


TEN = {f"p{index}": value for index, value in enumerate([2, 3, 4, 5, 6, 7, 8, 9, 10, 30])}


def test_vg_cht_04_tukey_hinges_and_fences_by_hand() -> None:
    result = box_plot({"line-1": TEN})

    (group,) = result.groups
    assert result.quantile_method == "tukey_hinges" and result.fence_multiplier == 1.5
    # Ten values: the hinges sit at depth 3 from each end, 4 and 9. Median (6 + 7) / 2.
    assert (group.min, group.q1, group.median, group.q3, group.max) == (2.0, 4.0, 6.5, 9.0, 30.0)
    # IQR 5, so the fences are 4 - 7.5 and 9 + 7.5.
    assert group.fences == (-3.5, 16.5)
    assert group.whiskers == (2.0, 10.0)
    assert group.outlier_ids == ("p9",)
    assert (group.group, group.n) == ("line-1", 10)


def test_vg_cht_04_linear_quartiles_by_hand() -> None:
    result = box_plot({"line-1": TEN}, quantile_method="linear")

    (group,) = result.groups
    assert result.quantile_method == "linear"
    # Positions 2.25 and 6.75 of the sorted values, counted from 0: 4.25 and 8.75.
    assert (group.q1, group.median, group.q3) == (4.25, 6.5, 8.75)
    # IQR 4.5, so the fences are 4.25 - 6.75 and 8.75 + 6.75.
    assert group.fences == (-2.5, 15.5)
    assert group.outlier_ids == ("p9",)


def test_vg_cht_04_an_odd_sample_keeps_its_middle_value_in_both_halves() -> None:
    # 1..9: the halves are 1..5 and 5..9, with medians 3 and 7.
    (group,) = box_plot({"a": list(range(1, 10))}).groups

    assert (group.q1, group.median, group.q3) == (3.0, 5.0, 7.0)
    assert group.fences == (-3.0, 13.0) and group.outlier_ids == ()
    (single,) = box_plot({"a": [4.0]}).groups
    assert (single.min, single.q1, single.median, single.q3, single.max) == (4.0,) * 5


def test_outliers_are_listed_by_value_then_id_and_groups_keep_their_order() -> None:
    result = box_plot(
        {
            # Sorted: -40 10 11 11 12 12 13 13 14 50 50. Hinges 11 and 13.5, fences 7.25, 17.25.
            "night": {
                "z": 50,
                "a": 50,
                "b": 10,
                "c": 11,
                "d": 12,
                "e": 13,
                "f": 14,
                "h": 12,
                "i": 11,
                "j": 13,
                "g": -40,
            },
            "day": [10, 11, 12, 13, 14, 99],
        }
    )

    night, day = result.groups
    assert (night.group, day.group) == ("night", "day")
    assert night.outlier_ids == ("g", "a", "z")
    assert night.whiskers == (10.0, 14.0)
    # A sequence is listed by position.
    assert day.outlier_ids == ("5",)


def test_a_value_on_a_fence_is_inside_it() -> None:
    # Eleven values with hinges 2.5 and 7.5: the fences are -5 and 15.
    (on,) = box_plot({"a": [-5, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15]}).groups
    (past,) = box_plot({"a": [-5.5, 1, 2, 3, 4, 5, 6, 7, 8, 9, 15.5]}).groups

    assert (on.q1, on.q3, on.fences) == (2.5, 7.5, (-5.0, 15.0))
    assert on.outlier_ids == () and on.whiskers == (-5.0, 15.0)
    assert past.fences == (-5.0, 15.0)
    assert past.outlier_ids == ("0", "10") and past.whiskers == (1.0, 9.0)


def test_a_box_plot_refuses_what_it_cannot_summarize() -> None:
    with pytest.raises(InsufficientDataError, match="holds no value"):
        box_plot({"a": []})
    with pytest.raises(LssError, match="mapping of group"):
        box_plot([1.0, 2.0])  # ty: ignore[invalid-argument-type]
    with pytest.raises(LssError, match="numbers"):
        box_plot({"a": [1.0, "2"]})  # ty: ignore[invalid-argument-type]
    with pytest.raises(LssError, match="not one of tukey_hinges"):
        box_plot({"a": [1.0]}, quantile_method="r7")  # ty: ignore[invalid-argument-type]
    for multiplier in (0.0, -1.5, math.inf, True):
        with pytest.raises(LssError, match="fence_multiplier"):
            box_plot({"a": [1.0, 2.0]}, fence_multiplier=multiplier)


def test_a_narrow_fence_that_holds_no_value_leaves_the_whiskers_on_the_box() -> None:
    (group,) = box_plot({"a": [0.0, 10.0]}, quantile_method="linear", fence_multiplier=0.01).groups

    assert (group.q1, group.q3) == (2.5, 7.5)
    assert group.whiskers == (2.5, 7.5)
    assert group.outlier_ids == ("0", "1")


# VG-CHT-05


def test_vg_cht_05_a_pie_keeps_each_count_and_its_shares_sum_to_one() -> None:
    result = pie({"late": 3, "damaged": 1, "wrong_item": 4})

    assert result.labels == ("late", "damaged", "wrong_item")
    assert result.counts == (3, 1, 4) and result.total == 8
    assert result.shares == (0.375, 0.125, 0.5)
    assert math.fsum(result.shares) == pytest.approx(1.0, rel=1e-12)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(counts=count_maps.filter(lambda counts: len(counts) <= 6))
def test_vg_cht_05_holds_for_any_counts(counts: dict[str, int]) -> None:
    result = pie(counts)

    assert dict(zip(result.labels, result.counts, strict=True)) == counts
    assert list(result.labels) == list(counts)
    if result.total:
        assert math.fsum(result.shares) == pytest.approx(1.0, rel=1e-12)
    else:
        assert all(share == 0.0 for share in result.shares)


def test_vg_cht_05_an_empty_producer_gives_zero_counts_and_not_an_absent_chart() -> None:
    nothing = pie({})
    zeros = pie({"late": 0, "damaged": 0})

    assert (nothing.labels, nothing.counts, nothing.shares, nothing.total) == ((), (), (), 0)
    assert (zeros.labels, zeros.counts) == (("late", "damaged"), (0, 0))
    assert (zeros.shares, zeros.total) == ((0.0, 0.0), 0)


def test_a_pie_past_its_slice_limit_is_refused() -> None:
    seven = {f"reason-{index}": 1 for index in range(7)}

    with pytest.raises(LssError, match="7 slices is past the limit of 6"):
        pie(seven)
    assert pie(seven, max_slices=7).total == 7
    assert pie({f"reason-{index}": 1 for index in range(6)}).total == 6
    for limit in (0, -1, True, 2.5):
        with pytest.raises(LssError, match="max_slices"):
            pie({"late": 1}, max_slices=limit)  # ty: ignore[invalid-argument-type]


def test_a_result_is_the_same_on_a_second_run() -> None:
    sample = _stream(3).normal(10.0, 1.0, 50).tolist()

    assert histogram(sample, rule="scott") == histogram(sample, rule="scott")
    assert run_chart(sample) == run_chart(sample)
    assert box_plot({"a": sample}) == box_plot({"a": sample})


# VG-CHT-07

# 5 January 2026 is a Monday, so the 6th is a Tuesday, the 10th a Saturday, the
# 11th a Sunday, and the 12th a Monday again.
#
#   when                  value   cell
#   Mon 5 Jan   08:15     10      mon, 08
#   Mon 5 Jan   08:45     14      mon, 08
#   Mon 12 Jan  08:00     12      mon, 08
#   Tue 6 Jan   08:30     7       tue, 08
#   Sat 10 Jan  23:59:59  1       sat, 23
#   Sun 11 Jan  00:00     5       sun, 00
#   Sun 11 Jan  00:30     9       sun, 00
#
# mon, 08: three values, mean (10 + 14 + 12) / 3 = 12, deviations -2, 2, 0,
#   variance (4 + 4 + 0) / 2 = 4, standard deviation 2.
# tue, 08 and sat, 23: one value each, so a mean and no standard deviation.
# sun, 00: two values, mean 7, variance (4 + 4) / 1 = 8, standard deviation sqrt(8).
HOURLY = [
    (datetime(2026, 1, 5, 8, 15), 10),
    (datetime(2026, 1, 5, 8, 45), 14),
    (datetime(2026, 1, 12, 8, 0), 12),
    (datetime(2026, 1, 6, 8, 30), 7),
    (datetime(2026, 1, 10, 23, 59, 59), 1),
    (datetime(2026, 1, 11, 0, 0), 5),
    (datetime(2026, 1, 11, 0, 30), 9),
]

#   when          value   season    week of the month, (day - 1) // 7 + 1
#   1 Dec 2025    4       dec_feb   1
#   7 Dec 2025    6       dec_feb   1
#   8 Dec 2025    3       dec_feb   2
#   28 Feb 2026   2       dec_feb   4
#   29 Jan 2026   10      dec_feb   5
#   29 Feb 2028   20      dec_feb   5
#   1 Mar 2026    1       mar_may   1
#   31 Mar 2026   8       mar_may   5
#   15 Jun 2026   5       jun_aug   3
#   31 Aug 2026   7       jun_aug   5
#   1 Sep 2026    9       sep_nov   1
#   28 Nov 2026   11      sep_nov   4
#   30 Nov 2026   13      sep_nov   5
#
# dec_feb, week 1: mean 5, variance (1 + 1) / 1 = 2, standard deviation sqrt(2).
# dec_feb, week 5: mean 15, variance (25 + 25) / 1 = 50, standard deviation sqrt(50).
# Every other filled cell holds one value.
SEASONAL = [
    (datetime(2025, 12, 1, 9), 4),
    (datetime(2025, 12, 7, 9), 6),
    (datetime(2025, 12, 8, 9), 3),
    (datetime(2026, 2, 28, 9), 2),
    (datetime(2026, 1, 29, 9), 10),
    (datetime(2028, 2, 29, 9), 20),
    (datetime(2026, 3, 1, 9), 1),
    (datetime(2026, 3, 31, 9), 8),
    (datetime(2026, 6, 15, 9), 5),
    (datetime(2026, 8, 31, 9), 7),
    (datetime(2026, 9, 1, 9), 9),
    (datetime(2026, 11, 28, 9), 11),
    (datetime(2026, 11, 30, 9), 13),
]


def _filled(grid: tuple[tuple, ...]) -> dict[tuple[int, int], object]:
    """The cells of a grid that are not zero and not None, by (row, column)."""
    return {
        (row, column): value
        for row, values in enumerate(grid)
        for column, value in enumerate(values)
        if value not in (0, None)
    }


def test_vg_cht_07_the_hoddow_grid_matches_the_hand_values() -> None:
    assert datetime(2026, 1, 5).isoweekday() == 1

    result = hoddow(HOURLY)

    assert result.kind == "hoddow"
    assert result.n == 7
    assert result.row_labels == ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    assert result.column_labels == tuple(f"{hour:02d}" for hour in range(24))
    assert _filled(result.counts) == {(0, 8): 3, (1, 8): 1, (5, 23): 1, (6, 0): 2}
    assert _filled(result.means) == {(0, 8): 12.0, (1, 8): 7.0, (5, 23): 1.0, (6, 0): 7.0}
    assert _filled(result.dispersion) == {(0, 8): 2.0, (6, 0): math.sqrt(8.0)}


def test_vg_cht_07_the_womsoy_grid_matches_the_hand_values() -> None:
    result = hoddow(SEASONAL, kind="womsoy")

    assert result.kind == "womsoy"
    assert result.n == 13
    assert result.row_labels == ("dec_feb", "mar_may", "jun_aug", "sep_nov")
    assert result.column_labels == ("1", "2", "3", "4", "5")
    assert result.counts == (
        (2, 1, 0, 1, 2),
        (1, 0, 0, 0, 1),
        (0, 0, 1, 0, 1),
        (1, 0, 0, 1, 1),
    )
    assert result.means == (
        (5.0, 3.0, None, 2.0, 15.0),
        (1.0, None, None, None, 8.0),
        (None, None, 5.0, None, 7.0),
        (9.0, None, None, 11.0, 13.0),
    )
    assert _filled(result.dispersion) == {(0, 0): math.sqrt(2.0), (0, 4): math.sqrt(50.0)}


def test_a_grid_of_nothing_has_every_cell_and_no_values() -> None:
    hourly, seasonal = hoddow([]), hoddow([], kind="womsoy")

    assert hourly.n == 0
    assert hourly.counts == ((0,) * 24,) * 7
    assert hourly.means == ((None,) * 24,) * 7
    assert hourly.dispersion == ((None,) * 24,) * 7
    assert seasonal.counts == ((0,) * 5,) * 4


def test_a_grid_reads_a_timestamp_by_its_own_calendar_fields() -> None:
    ahead = timezone(timedelta(hours=5))
    # 08:30 at five hours ahead of UTC is 03:30 UTC. The grid files it under 08.
    result = hoddow([(datetime(2026, 1, 5, 8, 30, tzinfo=ahead), 1.0)])

    assert _filled(result.counts) == {(0, 8): 1}


def test_a_grid_mean_is_exact_for_decimal_values() -> None:
    result = hoddow([(datetime(2026, 1, 5, 8), value) for value in (0.1, 0.2, 0.3)])

    assert result.means[0][8] == 0.2
    assert result.dispersion[0][8] == 0.1


stamps = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2099, 12, 31))
stamped = st.lists(st.tuples(stamps, st.integers(min_value=-1000, max_value=1000)), max_size=40)

_SEASON_OF_MONTH = {12: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 1, 6: 2, 7: 2, 8: 2, 9: 3, 10: 3, 11: 3}


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(series=stamped, kind=st.sampled_from(["hoddow", "womsoy"]))
def test_vg_cht_07_every_cell_matches_a_second_sorting(
    series: list[tuple[datetime, int]], kind: charts.GridKind
) -> None:
    result = hoddow(series, kind=kind)
    cells: dict[tuple[int, int], list[int]] = {}
    for when, value in series:
        if kind == "hoddow":
            key = (when.isoweekday() - 1, int(when.strftime("%H")))
        else:
            key = (_SEASON_OF_MONTH[when.month], math.ceil(when.day / 7) - 1)
        cells.setdefault(key, []).append(value)

    assert result.n == len(series) == sum(sum(row) for row in result.counts)
    assert _filled(result.counts) == {key: len(values) for key, values in cells.items()}
    for row, row_means in enumerate(result.means):
        for column, mean in enumerate(row_means):
            values = cells.get((row, column), [])
            spread = result.dispersion[row][column]
            if not values:
                assert mean is None
                assert spread is None
                continue
            assert mean == float(Fraction(sum(values), len(values)))
            if len(values) < 2:
                assert spread is None
            else:
                assert spread == pytest.approx(statistics.stdev(values), rel=1e-12, abs=1e-12)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(series=stamped, data=st.data())
def test_a_grid_does_not_depend_on_the_order_of_the_series(
    series: list[tuple[datetime, int]], data: st.DataObject
) -> None:
    shuffled = data.draw(st.permutations(series))

    assert hoddow(shuffled) == hoddow(series)
    assert hoddow(shuffled, kind="womsoy") == hoddow(series, kind="womsoy")


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(series=stamped, weeks=st.integers(min_value=-52, max_value=52))
def test_a_whole_number_of_weeks_later_is_the_same_hoddow_grid(
    series: list[tuple[datetime, int]], weeks: int
) -> None:
    later = [(when + timedelta(weeks=weeks), value) for when, value in series]

    assert hoddow(later) == hoddow(series)


@pytest.mark.parametrize(
    ("series", "kwargs", "message"),
    [
        ([(datetime(2026, 1, 5), 1.0)], {"kind": "weekly"}, "not one of hoddow, womsoy"),
        ("2026-01-05", {}, "sequence of"),
        ({datetime(2026, 1, 5): 1.0}, {}, "sequence of"),
        ([datetime(2026, 1, 5)], {}, "entry 0 of the series is not a"),
        ([(datetime(2026, 1, 5), 1.0, 2.0)], {}, "entry 0 of the series is not a"),
        ([(datetime(2026, 1, 5), 1.0), "ab"], {}, "entry 1 of the series is not a"),
        ([("2026-01-05T08:00", 1.0)], {}, "where a datetime is needed"),
        ([(date(2026, 1, 5), 1.0)], {}, "where a datetime is needed"),
        ([(datetime(2026, 1, 5), float("nan"))], {}, "finite"),
        ([(datetime(2026, 1, 5), True)], {}, "must hold numbers"),
        ([(datetime(2026, 1, 5), "3")], {}, "must hold numbers"),
    ],
)
def test_a_grid_refuses_what_is_not_a_timestamped_series(series, kwargs, message: str) -> None:
    with pytest.raises(LssError, match=message):
        hoddow(series, **kwargs)


def test_the_readme_grid_example_prints_what_the_readme_shows() -> None:
    picks = [
        (datetime(2026, 1, 5, 8, 15), 10),
        (datetime(2026, 1, 5, 8, 45), 14),
        (datetime(2026, 1, 12, 8, 0), 12),
        (datetime(2026, 1, 6, 8, 30), 7),
    ]

    grid = hoddow(picks)
    monday, eight = grid.row_labels.index("mon"), grid.column_labels.index("08")

    assert (
        grid.counts[monday][eight],
        grid.means[monday][eight],
        grid.dispersion[monday][eight],
    ) == (3, 12.0, 2.0)


# VG-CHT-06

LAYOUT = ["receive", "putaway", "pick", "pack", "ship"]


def test_a_concentration_counts_each_station_and_kind_in_layout_order() -> None:
    # Six defects: two torn at pack, one torn at ship, two wrong_item at pick,
    # one mislabel at pack. Shares are each count over six.
    events = [
        ("pack", "torn"),
        ("pick", "wrong_item"),
        ("ship", "torn"),
        ("pack", "mislabel"),
        ("pack", "torn"),
        ("pick", "wrong_item"),
    ]

    result = concentration(events, LAYOUT)

    assert result.stations == tuple(LAYOUT)
    assert result.kinds == ("mislabel", "torn", "wrong_item")
    assert result.total == 6
    assert result.counts == ((0, 0, 0), (0, 0, 0), (0, 0, 2), (1, 2, 0), (0, 1, 0))
    assert result.shares[2] == (0.0, 0.0, float(Fraction(1, 3)))
    assert result.shares[3] == (float(Fraction(1, 6)), float(Fraction(1, 3)), 0.0)
    assert result.shares[4] == (0.0, float(Fraction(1, 6)), 0.0)


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_vg_cht_06_every_cell_equals_the_injected_count(seed: int) -> None:
    rng = _stream(seed)
    kinds = ["dent", "mislabel", "torn", "wrong_item"]
    injected = rng.integers(0, 40, size=(len(LAYOUT), len(kinds)))
    injected[1, :] = 0
    injected[:, 2] = 0
    events = [
        (station, kind)
        for row, station in enumerate(LAYOUT)
        for column, kind in enumerate(kinds)
        for _ in range(int(injected[row, column]))
    ]
    order = rng.permutation(len(events))

    result = concentration([events[int(i)] for i in order], LAYOUT, kinds=kinds)

    assert result.kinds == tuple(kinds)
    assert result.counts == tuple(tuple(int(count) for count in row) for row in injected)
    assert result.total == int(injected.sum()) > 0
    assert result.counts[1] == (0, 0, 0, 0)
    assert [row[2] for row in result.counts] == [0] * len(LAYOUT)
    assert math.fsum(share for row in result.shares for share in row) == pytest.approx(
        1.0, rel=1e-12
    )


def test_vg_cht_06_no_events_give_the_layout_with_zero_counts() -> None:
    bare = concentration([], LAYOUT)
    declared = concentration([], LAYOUT, kinds=["torn", "dent"])

    assert bare.stations == tuple(LAYOUT)
    assert bare.kinds == ()
    assert bare.counts == ((),) * 5
    assert bare.total == 0
    assert declared.kinds == ("torn", "dent")
    assert declared.counts == ((0, 0),) * 5
    assert declared.shares == ((0.0, 0.0),) * 5


station_names = st.sampled_from(LAYOUT)
kind_names = st.sampled_from(["dent", "mislabel", "torn"])


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(events=st.lists(st.tuples(station_names, kind_names), max_size=60))
def test_a_concentration_matches_a_count_of_the_pairs(events: list[tuple[str, str]]) -> None:
    result = concentration(events, LAYOUT)
    tally = Counter(events)

    assert result.total == len(events) == sum(sum(row) for row in result.counts)
    assert result.kinds == tuple(sorted({kind for _, kind in events}))
    for row, station in enumerate(result.stations):
        for column, kind in enumerate(result.kinds):
            assert result.counts[row][column] == tally[(station, kind)]
            assert result.shares[row][column] == float(
                Fraction(tally[(station, kind)], len(events))
            )
    assert concentration(events[::-1], LAYOUT) == result


@pytest.mark.parametrize(
    ("events", "layout", "kwargs", "message"),
    [
        ([("dock", "torn")], LAYOUT, {}, "station 'dock', which the layout lacks"),
        ([("pack", "torn")], LAYOUT, {"kinds": ["dent"]}, "kind 'torn', which kinds does not"),
        ([("pack", "torn")], [], {}, "at least one station"),
        ([("pack", "torn")], ["pack", "pack"], {}, "names 'pack' more than once"),
        ([("pack", "torn")], "pack", {}, "the layout is a list of names"),
        ([("pack", "torn")], ["pack", ""], {}, "not a non-empty name"),
        ([("pack", "torn")], LAYOUT, {"kinds": ["torn", "torn"]}, "names 'torn' more than once"),
        ([("pack", "torn")], LAYOUT, {"kinds": "torn"}, "kinds is a list of names"),
        ([("pack",)], LAYOUT, {}, "event 0 is not a"),
        (["pack"], LAYOUT, {}, "event 0 is not a"),
        ([("pack", 3)], LAYOUT, {}, "pair of names"),
        ([("pack", "")], LAYOUT, {}, "pair of names"),
        ("pack", LAYOUT, {}, "takes a sequence"),
    ],
)
def test_a_concentration_refuses_what_it_cannot_place(events, layout, kwargs, message) -> None:
    with pytest.raises(LssError, match=message):
        concentration(events, layout, **kwargs)


def test_the_readme_concentration_example_gives_what_the_readme_shows() -> None:
    result = concentration([("pack", "torn"), ("pick", "wrong_item")], ["receive", "pick", "pack"])

    assert result.kinds == ("torn", "wrong_item")
    assert result.counts == ((0, 0), (0, 1), (1, 0))
