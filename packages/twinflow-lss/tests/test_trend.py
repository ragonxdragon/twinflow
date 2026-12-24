"""Trend fits and time to threshold: checks VG-TRD-01, VG-TRD-02, and VG-TRD-03.

docs/design/lss-engine.md section 7.5.6 states the three checks.

VG-TRD-01 holds the straight-line fits to Norris, the one NIST StRD linear
dataset that is a straight line with an intercept. The file is vendored under
fixtures/strd, and fixtures/README.md records its source and sha256. Agreement
is the log relative error of `twinflow.lss.core.log_relative_error`.

VG-TRD-02 draws 200 Weibull samples from seeded streams and counts how often
each profile likelihood interval holds the generating parameter.

VG-TRD-03 measures the coverage of the time to threshold over 20,000 seeded
samples. One fit through the public function costs about a millisecond, so the
20,000 samples run through `_vector_interval`, the same algebra on arrays, and
`test_the_vector_form_is_the_public_function` holds that form to the public
function on the first 200 of the same samples.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np
import pytest
from scipy import optimize, stats

from twinflow.lss.core import log_relative_error
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.trend import ThresholdTime, TrendFit, fit_trend, time_to_threshold
from twinflow.rng import StreamRegistry

NORRIS = Path(__file__).resolve().parent / "fixtures" / "strd" / "regression" / "Norris.dat"
STREAM = "lss.testing.trend"
_NUMBER = r"([-+]?(?:\d[\d.]*|\.\d+)(?:[Ee][-+]?\d+)?)"

#: Gate VAL-GATE-NIST-003 holds Norris to this many agreeing digits.
NORRIS_FLOOR = 10.0

#: The exponential check fits the logarithm of exp(y / 1000), so the certified line
#: divided by 1000 is the answer. The measured agreement is 14.1 digits or better. The
#: floor is the Norris floor, since exp and log come from the platform's math library.
EXPONENTIAL_FLOOR = 10.0
EXPONENTIAL_SCALE = 1000.0

WEIBULL_SHAPE = 2.1
WEIBULL_SCALE = 26000.0
WEIBULL_N = 60
WEIBULL_REPLICATES = 200

COVERAGE_SAMPLES = 20_000
COVERAGE_LEVEL = 0.90
COVERAGE_BAND = (0.885, 0.915)
LINE_N = 12
LINE_INTERCEPT = 2.0
LINE_SLOPE = 0.5
LINE_SIGMA = 0.4
#: The time of the new observation, past the last fitted time of 11.
NEW_TIME = 18.0


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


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
        match = re.match(rf"\s+R-Squared\s+{_NUMBER}\s*$", line)
        if match:
            certified["r_squared"] = float(match.group(1))
    start = max(i for i, line in enumerate(lines) if line.startswith("Data:"))
    rows = []
    for line in lines[start + 1 :]:
        fields = line.split()
        if len(fields) == 2 and all(re.fullmatch(_NUMBER, field) for field in fields):
            rows.append((float(fields[1]), float(fields[0])))
    assert len(rows) == 36, "Norris declares 36 observations"
    assert len(certified) == 6, sorted(certified)
    return certified, rows


def _line_fields(fit: TrendFit) -> dict[str, float]:
    values = {
        "B0": fit.intercept,
        "B1": fit.slope,
        "B0_se": fit.intercept_se,
        "B1_se": fit.slope_se,
        "residual_sd": fit.residual_sd,
        "r_squared": fit.r_squared,
    }
    assert all(value is not None for value in values.values())
    return {name: float(value) for name, value in values.items() if value is not None}


# VG-TRD-01


def test_vg_trd_01_a_linear_fit_reproduces_the_certified_norris_values() -> None:
    certified, rows = _norris()

    fit = fit_trend(rows, "linear")

    assert fit.model == "linear" and fit.n == 36 and fit.df_residual == 34
    lre = {
        name: log_relative_error(value, certified[name])
        for name, value in _line_fields(fit).items()
    }
    assert min(lre.values()) >= NORRIS_FLOOR, lre


def test_vg_trd_01_an_exponential_fit_recovers_the_same_line_on_the_log_scale() -> None:
    certified, rows = _norris()
    series = [(x, math.exp(y / EXPONENTIAL_SCALE)) for x, y in rows]

    fit = fit_trend(series, "exponential")

    measured = _line_fields(fit)
    lre = {
        name: log_relative_error(measured[name], certified[name] / EXPONENTIAL_SCALE)
        for name in ("B0", "B1", "B0_se", "B1_se", "residual_sd")
    }
    lre["r_squared"] = log_relative_error(measured["r_squared"], certified["r_squared"])
    assert min(lre.values()) >= EXPONENTIAL_FLOOR, lre
    assert fit.level(100.0) == pytest.approx(
        math.exp((certified["B0"] + 100.0 * certified["B1"]) / EXPONENTIAL_SCALE), rel=1e-12
    )


# VG-TRD-02


def _weibull_sample(seed: int) -> list[float]:
    return [WEIBULL_SCALE * float(value) for value in _stream(seed).weibull(WEIBULL_SHAPE, 60)]


def _weibull_log_likelihood(times: np.ndarray, shape: float, scale: float) -> float:
    ratio = times / scale
    return float(
        times.size * math.log(shape / scale)
        + (shape - 1.0) * np.sum(np.log(ratio))
        - np.sum(ratio**shape)
    )


@pytest.mark.slow
def test_vg_trd_02_profile_intervals_cover_the_generating_weibull() -> None:
    fits = [fit_trend(_weibull_sample(seed), "weibull_hazard") for seed in range(200)]

    shapes = np.array([fit.shape for fit in fits], dtype=float)
    scales = np.array([fit.scale for fit in fits], dtype=float)
    shape_hits = sum(
        fit.shape_interval is not None
        and fit.shape_interval.lower <= WEIBULL_SHAPE <= fit.shape_interval.upper
        for fit in fits
    )
    scale_hits = sum(
        fit.scale_interval is not None
        and fit.scale_interval.lower <= WEIBULL_SCALE <= fit.scale_interval.upper
        for fit in fits
    )
    nominal = 0.95
    noise = math.sqrt(nominal * (1.0 - nominal) / WEIBULL_REPLICATES)
    print(
        f"VG-TRD-02 shape: mean {shapes.mean():.4f}, standard error {shapes.std(ddof=1):.4f}, "
        f"coverage {shape_hits / WEIBULL_REPLICATES:.3f}; "
        f"scale: mean {scales.mean():.1f}, standard error {scales.std(ddof=1):.1f}, "
        f"coverage {scale_hits / WEIBULL_REPLICATES:.3f}; "
        f"standard error of a coverage at {nominal}: {noise:.4f}"
    )
    assert all(fit.confidence == nominal and fit.n == WEIBULL_N for fit in fits)
    # Materially below nominal is more than three standard errors of the proportion.
    floor = nominal - 3.0 * noise
    assert shape_hits / WEIBULL_REPLICATES >= floor
    assert scale_hits / WEIBULL_REPLICATES >= floor
    # The package README prints these two counts as coverages of 0.950 and 0.930. The
    # generating value is no nearer than 0.02 percent to an end of any interval.
    assert (shape_hits, scale_hits) == (190, 186)
    # The mean of the estimates is within one standard error of one estimate of the truth.
    assert abs(shapes.mean() - WEIBULL_SHAPE) < shapes.std(ddof=1)
    assert abs(scales.mean() - WEIBULL_SCALE) < scales.std(ddof=1)


def test_a_weibull_fit_solves_both_likelihood_equations() -> None:
    times = np.array(_weibull_sample(7))

    fit = fit_trend(list(times), "weibull_hazard")

    assert fit.shape is not None and fit.scale is not None and fit.log_likelihood is not None
    ratio = times / fit.scale
    # The scale equation: the mean of (t / s)^k is one.
    assert float(np.mean(ratio**fit.shape)) == pytest.approx(1.0, abs=1e-12)
    # The shape equation: n / k + sum ln(t / s) - sum (t / s)^k ln(t / s) is zero.
    score = (
        times.size / fit.shape + np.sum(np.log(ratio)) - np.sum(ratio**fit.shape * np.log(ratio))
    )
    assert float(score) == pytest.approx(0.0, abs=1e-9)
    assert fit.log_likelihood == pytest.approx(
        _weibull_log_likelihood(times, fit.shape, fit.scale), rel=1e-12
    )


def test_a_weibull_fit_agrees_with_the_scipy_fit() -> None:
    times = np.array(_weibull_sample(7))

    fit = fit_trend(list(times), "weibull_hazard")
    shape, _, scale = stats.weibull_min.fit(times, floc=0)

    assert fit.shape == pytest.approx(shape, rel=1e-6)
    assert fit.scale == pytest.approx(scale, rel=1e-6)


def test_each_end_of_a_weibull_interval_sits_on_the_likelihood_drop() -> None:
    times = np.array(_weibull_sample(7))
    fit = fit_trend(list(times), "weibull_hazard", confidence=0.90)
    assert fit.shape_interval is not None and fit.scale_interval is not None
    assert fit.log_likelihood is not None and fit.shape is not None and fit.scale is not None
    target = fit.log_likelihood - stats.chi2.ppf(0.90, 1) / 2.0

    def best_scale(shape: float) -> float:
        return float(np.mean(times**shape)) ** (1.0 / shape)

    def best_over_shape(scale: float) -> float:
        found = optimize.minimize_scalar(
            lambda shape: -_weibull_log_likelihood(times, shape, scale),
            bounds=(0.2, 20.0),
            method="bounded",
            options={"xatol": 1e-12},
        )
        return -float(found.fun)

    for shape in (fit.shape_interval.lower, fit.shape_interval.upper):
        assert _weibull_log_likelihood(times, shape, best_scale(shape)) == pytest.approx(
            target, abs=1e-8
        )
    for scale in (fit.scale_interval.lower, fit.scale_interval.upper):
        assert best_over_shape(scale) == pytest.approx(target, abs=1e-8)
    assert fit.shape_interval.lower < fit.shape < fit.shape_interval.upper
    assert fit.scale_interval.lower < fit.scale < fit.scale_interval.upper
    assert fit.shape_interval.level == fit.scale_interval.level == 0.90


def test_a_weibull_hazard_is_the_rate_of_the_fitted_distribution() -> None:
    fit = fit_trend(_weibull_sample(7), "weibull_hazard")
    assert fit.shape is not None and fit.scale is not None
    frozen = stats.weibull_min(fit.shape, scale=fit.scale)

    for t in (500.0, 20000.0, 60000.0):
        assert fit.hazard(t) == pytest.approx(frozen.pdf(t) / frozen.sf(t), rel=1e-10)


# VG-TRD-03


def _coverage_samples() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The fitted times, 20,000 rows of fitted levels, and one new level per row."""
    stream = _stream(20261224)
    times = np.arange(LINE_N, dtype=float)
    levels = (
        LINE_INTERCEPT
        + LINE_SLOPE * times
        + LINE_SIGMA * stream.standard_normal((COVERAGE_SAMPLES, LINE_N))
    )
    new = (
        LINE_INTERCEPT
        + LINE_SLOPE * NEW_TIME
        + LINE_SIGMA * stream.standard_normal(COVERAGE_SAMPLES)
    )
    return times, levels, new


def _vector_interval(
    times: np.ndarray, levels: np.ndarray, thresholds: np.ndarray, level: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The time-to-threshold interval of every row: lower end, upper end, and bounded."""
    n = times.size
    mean = times.mean()
    sxx = float(np.sum((times - mean) ** 2))
    slope = (levels @ (times - mean)) / sxx
    center = levels.mean(axis=1)
    residuals = levels - center[:, None] - slope[:, None] * (times - mean)[None, :]
    variance = np.sum(residuals**2, axis=1) / (n - 2)
    spread = stats.t.ppf((1.0 + level) / 2.0, n - 2) ** 2 * variance
    offset = thresholds - center
    lead = slope**2 - spread / sxx
    constant = offset**2 - spread * (1.0 + 1.0 / n)
    bounded = lead > 0
    safe = np.where(bounded, lead, 1.0)
    root = np.sqrt(np.maximum(slope**2 * offset**2 - safe * constant, 0.0))
    first = (slope * offset - root) / safe
    second = (slope * offset + root) / safe
    return mean + np.minimum(first, second), mean + np.maximum(first, second), bounded


@pytest.mark.slow
def test_vg_trd_03_time_to_threshold_coverage_is_nominal() -> None:
    times, levels, new = _coverage_samples()

    lower, upper, bounded = _vector_interval(times, levels, new, COVERAGE_LEVEL)

    # With this slope and noise every interval is bounded, so none is counted by default.
    assert bool(bounded.all())
    coverage = float(np.mean((lower <= NEW_TIME) & (upper >= NEW_TIME)))
    noise = math.sqrt(COVERAGE_LEVEL * (1.0 - COVERAGE_LEVEL) / COVERAGE_SAMPLES)
    print(
        f"VG-TRD-03 coverage {coverage:.4f} at nominal {COVERAGE_LEVEL} over "
        f"{COVERAGE_SAMPLES} samples; standard error of the proportion {noise:.4f}"
    )
    assert COVERAGE_BAND[0] <= coverage <= COVERAGE_BAND[1]
    # The package README prints this figure: 18,050 of the 20,000 intervals.
    assert coverage == 0.9025


def test_the_vector_form_is_the_public_function() -> None:
    times, levels, new = _coverage_samples()
    lower, upper, bounded = _vector_interval(times, levels, new, COVERAGE_LEVEL)

    for row in range(200):
        fit = fit_trend(list(zip(times.tolist(), levels[row].tolist(), strict=True)))
        found = time_to_threshold(fit, float(new[row]), level=COVERAGE_LEVEL)
        assert found.status == "bounded" and bool(bounded[row])
        assert found.lower == pytest.approx(float(lower[row]), rel=1e-9)
        assert found.upper == pytest.approx(float(upper[row]), rel=1e-9)


# The interval against the algebra it comes from


def _noisy_line(seed: int, *, n: int = 15, slope: float = 0.5, sigma: float = 0.3):
    noise = _stream(seed).standard_normal(n)
    return [(float(t), 2.0 + slope * t + sigma * float(e)) for t, e in enumerate(noise)]


def _prediction_half_width(fit: TrendFit, t: float, level: float) -> float:
    assert fit.residual_sd is not None and fit.df_residual is not None
    assert fit.t_mean is not None and fit.t_sum_squares is not None
    quantile = float(stats.t.ppf((1.0 + level) / 2.0, fit.df_residual))
    return (
        quantile
        * fit.residual_sd
        * math.sqrt(1.0 + 1.0 / fit.n + (t - fit.t_mean) ** 2 / fit.t_sum_squares)
    )


def test_each_end_is_a_time_whose_prediction_interval_ends_on_the_threshold() -> None:
    fit = fit_trend(_noisy_line(3))
    threshold = 14.0

    found = time_to_threshold(fit, threshold, level=0.90)

    assert found.status == "bounded"
    assert found.lower is not None and found.upper is not None and found.point is not None
    assert found.lower < found.point < found.upper
    assert fit.level(found.point) == pytest.approx(threshold, rel=1e-12)
    # A rising trend reaches the threshold earliest along the top of the band.
    assert fit.level(found.lower) + _prediction_half_width(fit, found.lower, 0.90) == (
        pytest.approx(threshold, rel=1e-9)
    )
    assert fit.level(found.upper) - _prediction_half_width(fit, found.upper, 0.90) == (
        pytest.approx(threshold, rel=1e-9)
    )
    # Inside the interval the band holds the threshold, and outside it does not.
    for t, inside in (
        (found.lower + 0.01, True),
        (found.upper - 0.01, True),
        (found.lower - 0.01, False),
        (found.upper + 0.01, False),
    ):
        assert (abs(fit.level(t) - threshold) <= _prediction_half_width(fit, t, 0.90)) is inside


def test_a_falling_trend_reaches_a_lower_threshold() -> None:
    fit = fit_trend(_noisy_line(4, slope=-0.5))

    found = time_to_threshold(fit, -6.0, level=0.90)

    assert found.status == "bounded"
    assert found.lower is not None and found.upper is not None and found.point is not None
    assert found.lower < found.point < found.upper
    assert fit.level(found.lower) - _prediction_half_width(fit, found.lower, 0.90) == (
        pytest.approx(-6.0, rel=1e-9)
    )
    assert fit.level(found.upper) + _prediction_half_width(fit, found.upper, 0.90) == (
        pytest.approx(-6.0, rel=1e-9)
    )


def test_a_higher_level_gives_a_wider_interval_and_the_fit_supplies_the_default() -> None:
    fit = fit_trend(_noisy_line(3), confidence=0.80)

    default = time_to_threshold(fit, 14.0)
    wide = time_to_threshold(fit, 14.0, level=0.99)

    assert default.level == 0.80 and wide.level == 0.99
    assert default == time_to_threshold(fit, 14.0, level=0.80)
    assert wide.lower is not None and default.lower is not None
    assert wide.upper is not None and default.upper is not None
    assert wide.lower < default.lower < default.upper < wide.upper
    assert wide.point == default.point


def test_a_line_with_no_scatter_gives_an_interval_of_no_width() -> None:
    fit = fit_trend([(float(t), 1.0 + 2.0 * t) for t in range(6)])

    found = time_to_threshold(fit, 41.0)

    assert found.status == "bounded"
    assert found.point == pytest.approx(20.0, rel=1e-12)
    assert found.lower == pytest.approx(20.0, abs=1e-6)
    assert found.upper == pytest.approx(20.0, abs=1e-6)


def test_a_slope_no_different_from_zero_gives_an_unbounded_result() -> None:
    fit = fit_trend(_noisy_line(5, slope=0.005, sigma=1.0))

    found = time_to_threshold(fit, 30.0, level=0.95)

    assert found == ThresholdTime(
        threshold=30.0, point=found.point, lower=None, upper=None, level=0.95, status="unbounded"
    )
    assert fit.slope is not None and fit.slope_se is not None
    # Unbounded is the slope's own interval reaching zero at the same level.
    assert abs(fit.slope) <= float(stats.t.ppf(0.975, 13)) * fit.slope_se


def test_the_bounded_rule_is_the_slope_test_at_the_same_level() -> None:
    fit = fit_trend(_noisy_line(6, slope=0.06, sigma=0.5))
    assert fit.slope is not None and fit.slope_se is not None and fit.df_residual is not None

    for level in (0.50, 0.80, 0.90, 0.95, 0.99, 0.999):
        differs = abs(fit.slope) > float(stats.t.ppf((1.0 + level) / 2.0, 13)) * fit.slope_se
        status = time_to_threshold(fit, 9.0, level=level).status
        assert (status == "bounded") is differs, level
    # The series is chosen so both outcomes appear across the levels.
    assert time_to_threshold(fit, 9.0, level=0.50).status == "bounded"
    assert time_to_threshold(fit, 9.0, level=0.999).status == "unbounded"


def test_a_level_slope_of_zero_has_no_point() -> None:
    fit = fit_trend([(0.0, 1.0), (1.0, 2.0), (2.0, 1.0)])

    found = time_to_threshold(fit, 5.0)

    assert fit.slope == 0.0
    assert found.point is None and found.status == "unbounded"


def test_an_exponential_time_to_threshold_is_the_line_on_the_log_scale() -> None:
    noise = _stream(8).standard_normal(15)
    series = [(float(t), math.exp(0.2 + 0.1 * t + 0.05 * float(e))) for t, e in enumerate(noise)]
    exponential = fit_trend(series, "exponential", confidence=0.90)
    line = fit_trend([(t, math.log(level)) for t, level in series], "linear", confidence=0.90)

    found = time_to_threshold(exponential, 20.0)
    on_log_scale = time_to_threshold(line, math.log(20.0))

    assert found.threshold == 20.0
    assert found.point == pytest.approx(on_log_scale.point, rel=1e-12)
    assert found.lower == pytest.approx(on_log_scale.lower, rel=1e-12)
    assert found.upper == pytest.approx(on_log_scale.upper, rel=1e-12)
    assert found.point is not None
    assert exponential.level(found.point) == pytest.approx(20.0, rel=1e-10)


# The figures the package README prints


def test_the_readme_bearing_example() -> None:
    readings = [
        (0, 61.2),
        (1, 61.9),
        (2, 62.1),
        (3, 63.0),
        (4, 63.2),
        (5, 64.1),
        (6, 64.3),
        (7, 65.2),
    ]

    fit = fit_trend(readings)
    due = time_to_threshold(fit, 75.0, level=0.90)

    assert fit.slope is not None and due.point is not None
    assert due.lower is not None and due.upper is not None
    assert (round(fit.slope, 2), due.status) == (0.55, "bounded")
    assert (round(due.point, 1), round(due.lower, 1), round(due.upper, 1)) == (25.1, 23.0, 27.7)


def test_the_readme_wear_out_example() -> None:
    lives = [9800, 14200, 17500, 19900, 22400, 24100, 26800, 29500, 33000, 38700]

    wear = fit_trend(lives, "weibull_hazard")

    assert wear.shape is not None and wear.scale is not None
    assert wear.shape_interval is not None
    assert (round(wear.shape, 2), round(wear.scale)) == (3.14, 26418)
    assert (round(wear.shape_interval.lower, 2), round(wear.shape_interval.upper, 2)) == (
        1.80,
        4.87,
    )


# Refusals


@pytest.mark.parametrize("model", ["linear", "exponential"])
def test_a_line_needs_three_points(model: str) -> None:
    with pytest.raises(InsufficientDataError, match="at least 3 points, got 2"):
        fit_trend([(0.0, 1.0), (1.0, 2.0)], model)  # ty: ignore[invalid-argument-type]


def test_a_line_needs_more_than_one_time() -> None:
    with pytest.raises(LssError, match="same time"):
        fit_trend([(4.0, 1.0), (4.0, 2.0), (4.0, 3.0)])


@pytest.mark.parametrize(
    ("series", "message"),
    [
        ([(0.0, 1.0), (1.0, 2.0), 3.0], "pairs"),
        ([(0.0, 1.0), (1.0, 2.0), (2.0, 3.0, 4.0)], "pairs"),
        ([(0.0, 1.0), (1.0, "2"), (2.0, 3.0)], "a level must be a number"),
        ([(0.0, 1.0), (True, 2.0), (2.0, 3.0)], "a time must be a number"),
        ([(0.0, 1.0), (1.0, math.nan), (2.0, 3.0)], "finite"),
        ([(0.0, 1.0), (math.inf, 2.0), (2.0, 3.0)], "finite"),
    ],
)
def test_a_line_refuses_a_malformed_series(series: list, message: str) -> None:
    with pytest.raises(LssError, match=message):
        fit_trend(series)


def test_an_exponential_trend_refuses_a_level_at_or_below_zero() -> None:
    with pytest.raises(LssError, match="every level above zero"):
        fit_trend([(0.0, 1.0), (1.0, 0.0), (2.0, 3.0)], "exponential")


def test_an_exponential_trend_never_reaches_a_threshold_at_or_below_zero() -> None:
    fit = fit_trend([(0.0, 1.0), (1.0, 2.1), (2.0, 3.9), (3.0, 8.2)], "exponential")

    with pytest.raises(LssError, match="never reaches"):
        time_to_threshold(fit, 0.0)


@pytest.mark.parametrize(
    ("times", "error", "message"),
    [
        ([100.0, 200.0], InsufficientDataError, "at least 3 failure times, got 2"),
        ([100.0, 0.0, 300.0], LssError, "above zero"),
        ([100.0, -5.0, 300.0], LssError, "above zero"),
        ([100.0, math.inf, 300.0], LssError, "finite"),
        ([100.0, 100.0, 100.0], LssError, "the same"),
        ([100.0, "200", 300.0], LssError, "a failure time must be a number"),
        ([(1.0, 2.0), (2.0, 3.0), (3.0, 4.0)], LssError, "a failure time must be a number"),
    ],
)
def test_a_weibull_fit_refuses_a_malformed_series(
    times: list, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        fit_trend(times, "weibull_hazard")


def test_a_weibull_fit_has_no_time_to_threshold_and_no_level() -> None:
    fit = fit_trend(_weibull_sample(7), "weibull_hazard")

    with pytest.raises(LssError, match="no time to threshold"):
        time_to_threshold(fit, 0.001)
    with pytest.raises(LssError, match="no level"):
        fit.level(100.0)
    with pytest.raises(LssError, match="above zero"):
        fit.hazard(0.0)


def test_a_line_fit_has_no_hazard_and_carries_no_weibull_fields() -> None:
    fit = fit_trend(_noisy_line(3))

    with pytest.raises(LssError, match="no hazard"):
        fit.hazard(1.0)
    assert fit.shape is None and fit.scale is None and fit.log_likelihood is None
    assert fit.shape_interval is None and fit.scale_interval is None


@pytest.mark.parametrize("value", [0.0, 1.0, -0.1, 1.5])
def test_a_level_outside_zero_to_one_is_refused(value: float) -> None:
    fit = fit_trend(_noisy_line(3))

    with pytest.raises(LssError, match="strictly between 0 and 1"):
        fit_trend(_noisy_line(3), confidence=value)
    with pytest.raises(LssError, match="strictly between 0 and 1"):
        time_to_threshold(fit, 14.0, level=value)


def test_an_unknown_model_and_a_threshold_that_is_not_finite_are_refused() -> None:
    with pytest.raises(LssError, match="not one of"):
        fit_trend(_noisy_line(3), "quadratic")  # ty: ignore[invalid-argument-type]
    with pytest.raises(LssError, match="finite"):
        time_to_threshold(fit_trend(_noisy_line(3)), math.inf)


def test_a_fit_is_the_same_on_a_second_run() -> None:
    assert fit_trend(_noisy_line(3)) == fit_trend(_noisy_line(3))
    assert fit_trend(_weibull_sample(7), "weibull_hazard") == fit_trend(
        _weibull_sample(7), "weibull_hazard"
    )
