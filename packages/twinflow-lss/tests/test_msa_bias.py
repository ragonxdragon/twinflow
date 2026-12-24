"""Bias and linearity studies: design sections 5.6.3 and 5.6.4.

Gate VG-MSA-07 names the gage linearity example of the AIAG manual, which is
sold and was not read, so that gate stays open. These are the module's own
checks: one bias example and one linearity example worked by hand, agreement
with scipy, the certified values of the NIST Norris dataset, the exact cases,
and measured false alarm and detection counts on seeded studies.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import stats

from twinflow.lss import bias_study as exported_bias_study
from twinflow.lss.core import least_squares, log_relative_error
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.msa import (
    BiasResult,
    LinearityResult,
    MsaConfig,
    bias_study,
    linearity_study,
)
from twinflow.rng import StreamRegistry

NORRIS = Path(__file__).resolve().parent / "fixtures" / "strd" / "regression" / "Norris.dat"
STREAM = "lss.testing.msa_bias"
_NUMBER = r"([-+]?(?:\d[\d.]*|\.\d+)(?:[Ee][-+]?\d+)?)"

#: Gate VAL-GATE-NIST-003 holds the regression core to this many agreeing digits on Norris.
NORRIS_FLOOR = 10.0

STUDIES = 1000
STUDY_REFERENCES = (2, 4, 6, 8, 10)
STUDY_READINGS = 4
STUDY_SIGMA = 0.2
STUDY_SEED = 20261224


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


# A bias example worked by hand. Five readings of a part whose reference value is 10.0:
#
#   readings      10.1  10.3   9.9  10.2  10.0     mean 10.1, bias 0.1
#   deviations     0.0   0.2  -0.2   0.1  -0.1     sum of squares 0.10
#
# variance = 0.10 / 4 = 0.025, sd = 0.158114, standard error = sqrt(0.025 / 5) = 0.070711.
# t = 0.1 / sqrt(0.005) = sqrt(2) on 4 degrees of freedom.
HAND_READINGS = [10.1, 10.3, 9.9, 10.2, 10.0]
HAND_REFERENCE = 10.0


def test_a_bias_study_matches_the_hand_values() -> None:
    result = bias_study(HAND_READINGS, HAND_REFERENCE, process_variation=2.0)

    assert (result.n, result.df, result.reference) == (5, 4, 10.0)
    assert result.mean == 10.1
    assert result.bias == 0.1
    assert result.sd == pytest.approx(math.sqrt(0.025), rel=1e-15)
    assert result.standard_error == pytest.approx(math.sqrt(0.005), rel=1e-15)
    assert result.t == pytest.approx(math.sqrt(2.0), rel=1e-15)
    assert result.pct_bias == 5.0
    assert result.ci_level == 0.95
    assert result.significant is False


def test_the_bias_interval_is_the_t_quantile_times_the_standard_error() -> None:
    result = bias_study(HAND_READINGS, HAND_REFERENCE)
    half = float(stats.t.isf(0.025, 4)) * math.sqrt(0.005)

    assert result.ci_lower == pytest.approx(0.1 - half, rel=1e-13)
    assert result.ci_upper == pytest.approx(0.1 + half, rel=1e-13)
    assert result.ci_lower < 0.0 < result.ci_upper
    assert result.process_variation is None
    assert result.pct_bias is None


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("level", [0.90, 0.95, 0.99])
def test_a_bias_study_agrees_with_the_scipy_one_sample_t_test(seed: int, level: float) -> None:
    readings = _stream(seed).normal(50.0, 0.4, size=12).tolist()
    reference = 49.8

    result = bias_study(readings, reference, cfg=MsaConfig(ci_level=level))
    expected = stats.ttest_1samp(readings, reference)
    interval = expected.confidence_interval(level)

    assert result.t == pytest.approx(float(expected.statistic), rel=1e-10)
    assert result.p == pytest.approx(float(expected.pvalue), rel=1e-10)
    assert result.ci_lower == pytest.approx(float(interval.low) - reference, abs=1e-12)
    assert result.ci_upper == pytest.approx(float(interval.high) - reference, abs=1e-12)


def test_readings_that_all_agree_give_a_point_interval() -> None:
    on_target = bias_study([5, 5, 5], 5)
    off_target = bias_study([5, 5, 5], 4)

    assert (on_target.bias, on_target.t, on_target.p, on_target.significant) == (
        0.0,
        None,
        1.0,
        False,
    )
    assert (on_target.ci_lower, on_target.ci_upper) == (0.0, 0.0)
    assert (off_target.bias, off_target.t, off_target.p, off_target.significant) == (
        1.0,
        None,
        0.0,
        True,
    )
    assert (off_target.ci_lower, off_target.ci_upper) == (1.0, 1.0)


def test_a_bias_is_exact_for_decimals_a_float_cannot_hold() -> None:
    assert 0.1 + 0.2 != 0.3

    result = bias_study([0.1, 0.2, 0.3], 0.2)

    assert result.bias == 0.0
    assert result.mean == 0.2
    assert result.significant is False


@settings(max_examples=200, deadline=None)
@given(
    readings=st.lists(st.integers(-1000, 1000), min_size=2, max_size=12),
    reference=st.integers(-1000, 1000),
    shift=st.integers(-1000, 1000),
)
def test_a_bias_study_holds_its_identities(readings, reference, shift) -> None:
    result = bias_study(readings, reference)
    moved = bias_study([value + shift for value in readings], reference + shift)

    assert moved.bias == result.bias
    assert moved.sd == result.sd
    assert moved.t == result.t
    assert result.significant == (result.ci_lower > 0.0 or result.ci_upper < 0.0)
    assert result.ci_lower <= result.bias <= result.ci_upper
    if result.t is not None:
        assert result.significant == (result.p < 0.05) or result.p == pytest.approx(0.05, rel=1e-9)


@pytest.mark.parametrize(
    ("readings", "reference", "kwargs", "error", "message"),
    [
        ([], 1.0, {}, InsufficientDataError, "two or more readings, got 0"),
        ([1.0], 1.0, {}, InsufficientDataError, "two or more readings, got 1"),
        ([1.0, float("nan")], 1.0, {}, LssError, "not finite"),
        ([1.0, 2.0], float("inf"), {}, LssError, "not finite"),
        ([1.0, True], 1.0, {}, LssError, "bool"),
        ([1.0, "2"], 1.0, {}, LssError, "not a real number"),
        ([1.0, 2.0], 1.0, {"process_variation": 0.0}, LssError, "above zero"),
        ([1.0, 2.0], 1.0, {"process_variation": -1.0}, LssError, "above zero"),
    ],
)
def test_a_bias_study_refuses_what_it_cannot_compute(
    readings: Any, reference: Any, kwargs: Any, error: Any, message: str
) -> None:
    with pytest.raises(error, match=message):
        bias_study(readings, reference, **kwargs)


# A linearity example worked by hand. One reading on each of five reference parts:
#
#   reference x     1     2     3     4     5      mean 3, Sxx = 10
#   reading       1.3   2.2   3.0   3.9   4.6
#   bias y        0.3   0.2   0.0  -0.1  -0.4      mean 0, Syy = 0.30
#   (x - 3) y    -0.6  -0.2   0.0  -0.1  -0.8      Sxy = -1.7
#
# slope = -1.7 / 10 = -0.17, intercept = 0 - (-0.17)(3) = 0.51.
# residual sum of squares = 0.30 - 1.7^2 / 10 = 0.011 on 3 degrees of freedom.
# s = sqrt(0.011 / 3) = 0.060553, slope error = s / sqrt(10) = 0.019149,
# intercept error = s sqrt(1/5 + 9/10) = 0.063509, R-squared = 0.289 / 0.30.
HAND_PARTS = [(1, [1.3]), (2, [2.2]), (3, [3.0]), (4, [3.9]), (5, [4.6])]
HAND_S = math.sqrt(0.011 / 3.0)


def test_a_linearity_study_matches_the_hand_values() -> None:
    result = linearity_study(HAND_PARTS, process_variation=6.0)

    assert (result.n, result.n_references, result.df_residual) == (5, 5, 3)
    assert result.slope == -0.17
    assert result.intercept == 0.51
    assert result.residual_sd == pytest.approx(HAND_S, rel=1e-14)
    assert result.slope_se == pytest.approx(HAND_S / math.sqrt(10.0), rel=1e-14)
    assert result.intercept_se == pytest.approx(HAND_S * math.sqrt(1.1), rel=1e-14)
    assert result.slope_t == pytest.approx(-0.17 / (HAND_S / math.sqrt(10.0)), rel=1e-14)
    assert result.intercept_t == pytest.approx(0.51 / (HAND_S * math.sqrt(1.1)), rel=1e-14)
    assert result.r_squared == pytest.approx(0.289 / 0.30, rel=1e-14)
    assert result.pct_linearity == 17.0
    assert result.linearity == pytest.approx(1.02, rel=1e-15)
    assert result.significant is True


def test_the_band_is_widest_at_the_ends_and_holds_the_hand_width_at_the_middle() -> None:
    result = linearity_study(HAND_PARTS)
    q = float(stats.t.isf(0.025, 3))
    middle, last = result.points[2], result.points[4]

    assert [point.reference for point in result.points] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert [point.mean_bias for point in result.points] == [0.3, 0.2, 0.0, -0.1, -0.4]
    assert middle.fitted_bias == 0.0
    assert middle.band_upper == pytest.approx(q * HAND_S * math.sqrt(0.2), rel=1e-13)
    assert middle.band_lower == -middle.band_upper
    assert last.fitted_bias == pytest.approx(-0.34, rel=1e-14)
    assert last.band_upper - last.fitted_bias == pytest.approx(
        q * HAND_S * math.sqrt(0.2 + 0.4), rel=1e-13
    )
    widths = [point.band_upper - point.band_lower for point in result.points]
    assert widths[0] > widths[1] > widths[2] < widths[3] < widths[4]
    assert result.linearity is None


def _study(rng: np.random.Generator, slope: float, offset: float) -> list[tuple[int, list[float]]]:
    return [
        (x, (x * (1.0 + slope) + offset + rng.normal(0.0, STUDY_SIGMA, STUDY_READINGS)).tolist())
        for x in STUDY_REFERENCES
    ]


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_a_linearity_study_agrees_with_scipy_and_with_the_regression_core(seed: int) -> None:
    study = _study(_stream(seed), 0.03, 0.1)
    xs = [float(x) for x, readings in study for _ in readings]
    ys = [value - x for x, readings in study for value in readings]

    result = linearity_study(study)
    expected = stats.linregress(xs, ys)
    core = least_squares([[x] for x in xs], ys)

    assert result.slope == pytest.approx(float(expected.slope), rel=1e-10)
    assert result.intercept == pytest.approx(float(expected.intercept), rel=1e-10)
    assert result.slope_se == pytest.approx(float(expected.stderr), rel=1e-10)
    assert result.intercept_se == pytest.approx(float(expected.intercept_stderr), rel=1e-10)
    assert result.slope_p == pytest.approx(float(expected.pvalue), rel=1e-9)
    assert result.r_squared == pytest.approx(float(expected.rvalue) ** 2, rel=1e-10)
    assert (result.intercept, result.slope) == pytest.approx(core.coefficients, rel=1e-10)
    assert (result.intercept_se, result.slope_se) == pytest.approx(core.standard_errors, rel=1e-10)
    assert result.residual_sd == pytest.approx(core.residual_sd, rel=1e-10)


def _norris() -> tuple[dict[str, float], list[tuple[float, float]]]:
    """The certified values of Norris and its rows as (x, y)."""
    lines = NORRIS.read_bytes().decode("ascii").replace("\r", "").split("\n")
    certified: dict[str, float] = {}
    for line in lines:
        match = re.match(rf"\s+B(\d)\s+{_NUMBER}\s+{_NUMBER}\s*$", line)
        if match:
            certified[f"B{match.group(1)}"] = float(match.group(2))
            certified[f"B{match.group(1)}_se"] = float(match.group(3))
        match = re.match(rf"\s+Standard Deviation\s+{_NUMBER}\s*$", line)
        if match:
            certified["residual_sd"] = float(match.group(1))
    start = max(i for i, line in enumerate(lines) if line.startswith("Data:"))
    rows = []
    for line in lines[start + 1 :]:
        fields = line.split()
        if len(fields) == 2 and all(re.fullmatch(_NUMBER, field) for field in fields):
            rows.append((float(fields[1]), float(fields[0])))
    assert len(rows) == 36, "Norris declares 36 observations"
    assert len(certified) == 5, sorted(certified)
    return certified, rows


def test_the_line_holds_the_certified_values_of_norris() -> None:
    # Norris certifies y = B0 + B1 x. With x as the reference and y as the reading, the
    # bias is y - x, so its line has the same intercept and errors and a slope of B1 - 1.
    certified, rows = _norris()

    result = linearity_study([(x, [y]) for x, y in rows])
    found = {
        "B0": result.intercept,
        "B1": result.slope + 1.0,
        "B0_se": result.intercept_se,
        "B1_se": result.slope_se,
        "residual_sd": result.residual_sd,
    }

    assert result.n == 36
    for name, value in certified.items():
        assert log_relative_error(found[name], value) >= NORRIS_FLOOR, name


def test_a_line_that_fits_exactly_has_no_t_value() -> None:
    unbiased = linearity_study([(x, [x, x]) for x in range(1, 6)])
    offset = linearity_study([(x, [x + 0.5]) for x in range(1, 6)])
    sloped = linearity_study([(x, [2 * x + 1]) for x in range(1, 6)])

    assert (unbiased.slope, unbiased.slope_t, unbiased.slope_p, unbiased.significant) == (
        0.0,
        None,
        1.0,
        False,
    )
    assert (unbiased.residual_sd, unbiased.r_squared) == (0.0, None)
    assert (offset.slope, offset.slope_p, offset.significant) == (0.0, 1.0, False)
    assert (offset.intercept, offset.intercept_t, offset.intercept_p) == (0.5, None, 0.0)
    assert (sloped.slope, sloped.intercept, sloped.slope_t, sloped.slope_p) == (1.0, 1.0, None, 0.0)
    assert sloped.significant is True
    assert sloped.r_squared == 1.0
    assert all(point.band_lower == point.band_upper for point in sloped.points)


def test_parts_that_share_a_reference_value_are_pooled() -> None:
    split = linearity_study(
        [(1, [1.1]), (1, [0.9, 1.2]), (2, [2.0]), (3, [3.1]), (4, [4.0]), (5, [5.2])]
    )
    joined = linearity_study([(1, [1.1, 0.9, 1.2]), (2, [2.0]), (3, [3.1]), (4, [4.0]), (5, [5.2])])

    assert split == joined
    assert split.n == 7
    assert split.n_references == 5
    assert split.points[0].n == 3


def test_the_order_of_the_parts_does_not_change_the_result() -> None:
    assert linearity_study(HAND_PARTS[::-1]) == linearity_study(HAND_PARTS)


@settings(max_examples=100, deadline=None)
@given(
    biases=st.lists(st.lists(st.integers(-50, 50), min_size=1, max_size=3), min_size=5, max_size=8),
    offset=st.integers(-100, 100),
)
def test_a_linearity_study_holds_its_identities(biases, offset) -> None:
    study = [(x, [x + bias for bias in row]) for x, row in enumerate(biases)]
    shifted = [(x, [x + bias + offset for bias in row]) for x, row in enumerate(biases)]

    result = linearity_study(study)
    moved = linearity_study(shifted)

    assert moved.slope == result.slope
    assert moved.residual_sd == result.residual_sd
    assert moved.intercept == pytest.approx(result.intercept + offset, abs=1e-9)
    assert result.pct_linearity == 100.0 * abs(result.slope)
    assert result.n == sum(len(row) for row in biases)
    total = sum(point.n * point.mean_bias for point in result.points)
    fitted = sum(point.n * point.fitted_bias for point in result.points)
    assert fitted == pytest.approx(total, abs=1e-9)
    for point in result.points:
        assert point.band_lower <= point.fitted_bias <= point.band_upper


@pytest.mark.slow
def test_the_false_alarm_and_detection_counts_are_the_measured_ones() -> None:
    # 1000 seeded studies for each case: five reference values, four readings on each,
    # and normal reading noise of standard deviation 0.2. The bias study reads the four
    # readings of the part whose reference value is 6.
    counts = {}
    for name, slope, offset in (("none", 0.0, 0.0), ("slope", 0.05, 0.0), ("offset", 0.0, 0.3)):
        rng = _stream(STUDY_SEED)
        linear = biased = 0
        for _ in range(STUDIES):
            study = _study(rng, slope, offset)
            linear += linearity_study(study).significant
            biased += bias_study(study[2][1], STUDY_REFERENCES[2]).significant
        counts[name] = (linear, biased)

    assert counts == {"none": (59, 64), "slope": (854, 549), "offset": (59, 549)}


def test_results_are_frozen_and_round_trip_through_json() -> None:
    bias = bias_study(HAND_READINGS, HAND_REFERENCE, process_variation=2.0)
    line = linearity_study(HAND_PARTS, process_variation=6.0)

    assert BiasResult.model_validate_json(bias.model_dump_json()) == bias
    assert LinearityResult.model_validate_json(line.model_dump_json()) == line
    field = "bias"
    with pytest.raises(Exception, match="frozen"):
        setattr(bias, field, 0.0)
    assert exported_bias_study is bias_study


def test_the_level_of_the_config_sets_the_interval_and_the_verdict() -> None:
    study = [(1, [1.0]), (2, [2.1]), (3, [3.0]), (4, [4.2]), (5, [5.2])]
    loose = linearity_study(study, cfg=MsaConfig(ci_level=0.80))
    tight = linearity_study(study, cfg=MsaConfig(ci_level=0.99))

    assert loose.slope_p == tight.slope_p
    assert 0.01 < loose.slope_p < 0.20
    assert (loose.significant, tight.significant) == (True, False)
    assert loose.points[0].band_upper < tight.points[0].band_upper


@pytest.mark.parametrize(
    ("parts", "kwargs", "error", "message"),
    [
        ([], {}, InsufficientDataError, "5 or more reference values, got 0"),
        ([(x, [x]) for x in range(4)], {}, InsufficientDataError, "got 4"),
        ([(1, [1]), (1, [1]), (2, [2]), (3, [3]), (4, [4])], {}, InsufficientDataError, "got 4"),
        ([(x, []) for x in range(5)], {}, InsufficientDataError, "part 0 has no readings"),
        ([(x, 1.0) for x in range(5)], {}, LssError, "part 0: the readings are a sequence"),
        ([(x, "12") for x in range(5)], {}, LssError, "part 0: the readings are a sequence"),
        ([(1, [1], 2)] * 5, {}, LssError, r"part 0 is not a \(reference, readings\) pair"),
        (["ab"] * 5, {}, LssError, "part 0 is not a"),
        ([(x, [float("nan")]) for x in range(5)], {}, LssError, "not finite"),
        ([(float("inf"), [1.0])] * 5, {}, LssError, "not finite"),
        ([(x, [x]) for x in range(5)], {"process_variation": 0}, LssError, "above zero"),
    ],
)
def test_a_linearity_study_refuses_what_it_cannot_compute(
    parts: Any, kwargs: Any, error: Any, message: str
) -> None:
    with pytest.raises(error, match=message):
        linearity_study(parts, **kwargs)


def test_the_readme_example_prints_what_the_readme_shows() -> None:
    bias = bias_study([10.1, 10.3, 9.9, 10.2, 10.0], 10.0, process_variation=2.0)
    line = linearity_study(
        [(1, [1.3]), (2, [2.2]), (3, [3.0]), (4, [3.9]), (5, [4.6])],
        process_variation=6.0,
    )

    assert (bias.bias, bias.pct_bias, bias.significant) == (0.1, 5.0, False)
    assert (line.slope, line.intercept, round(line.slope_p, 4), line.significant) == (
        -0.17,
        0.51,
        0.003,
        True,
    )
    assert (line.pct_linearity, line.linearity) == (17.0, 1.02)
