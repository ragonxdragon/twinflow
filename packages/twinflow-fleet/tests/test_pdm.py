"""Predictive maintenance: the trend statistics and the invariants of gate VAL-GATE-PDM-001.

INV-PDM-1 to INV-PDM-3 of docs/design/iot-fleet.md 7.2 are the three
properties at the top. The rest hold each statistic to a value worked by
hand, so a change to a formula fails on a number and not on a shape.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from twinflow.fleet import (
    BearingGeometry,
    DutyCycleRegression,
    EwmaResidual,
    FeatureWindow,
    Incident,
    InsufficientSamplesError,
    IsolationForestDetector,
    MannKendall,
    OrdinaryLeastSquares,
    PdmConfig,
    PdmError,
    PowerRamp,
    TheilSen,
    TimeToThreshold,
    assess,
    assess_ramp,
    bakeoff,
    band_energies,
    extract_features,
    harmonic_bands,
    predict,
    predict_ramp,
)
from twinflow.rng import generator_for

finite = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)
positive = st.floats(min_value=1e-6, max_value=1e6, allow_nan=False, allow_infinity=False)


# INV-PDM-1.


@pytest.mark.property
@given(level=finite, limit=finite, slope=finite, below=positive, above=positive)
def test_inv_pdm_1_the_interval_holds_its_point_and_is_unbounded_exactly_on_a_straddle(
    level, limit, slope, below, above
):
    slope_lower, slope_upper = slope - below, slope + above
    assume(level != limit)
    interval = TimeToThreshold.estimate(level, slope, slope_lower, slope_upper, limit)

    straddles = slope_lower <= 0 <= slope_upper
    assert interval.unbounded == straddles
    if interval.status == "bounded":
        assert interval.lower_s is not None
        assert interval.point_s is not None
        assert interval.upper_s is not None
        assert interval.lower_s <= interval.point_s <= interval.upper_s
        assert interval.contains(interval.point_s)
        assert math.isfinite(interval.upper_s)
    if interval.unbounded:
        assert interval.point_s is None
        assert interval.upper_s is None


@pytest.mark.property
@given(
    level=finite,
    limit=finite,
    slope=finite,
    below=positive,
    above=positive,
    level_at_lower=finite,
    level_at_upper=finite,
)
def test_inv_pdm_1_holds_whatever_level_each_slope_bound_stands_at(
    level, limit, slope, below, above, level_at_lower, level_at_upper
):
    slope_lower, slope_upper = slope - below, slope + above
    assume(level != limit)
    interval = TimeToThreshold.estimate(
        level,
        slope,
        slope_lower,
        slope_upper,
        limit,
        level_at_lower=level_at_lower,
        level_at_upper=level_at_upper,
    )

    assert interval.unbounded == (slope_lower <= 0 <= slope_upper)
    if interval.status == "bounded":
        assert interval.lower_s is not None
        assert interval.point_s is not None
        assert interval.upper_s is not None
        assert 0 <= interval.lower_s <= interval.point_s <= interval.upper_s


def test_each_end_of_the_interval_is_taken_on_the_line_of_its_own_slope():
    # Three lines through (0, 0): slopes 0.25, 0.5, and 1.0, read at t = 4.
    interval = TimeToThreshold.estimate(
        2.0, 0.5, 0.25, 1.0, 6.0, level_at_lower=1.0, level_at_upper=4.0
    )

    # They reach 6.0 at t = 24, 12, and 6, which is 20, 8, and 2 from now.
    assert (interval.lower_s, interval.point_s, interval.upper_s) == (2.0, 8.0, 20.0)


def test_a_bound_whose_line_is_already_past_the_limit_is_crossing_now():
    interval = TimeToThreshold.estimate(
        2.0, 0.5, 0.25, 1.0, 6.0, level_at_lower=1.0, level_at_upper=7.0
    )

    assert interval.lower_s == 0.0


def test_a_level_at_the_limit_has_already_crossed():
    interval = TimeToThreshold.estimate(5.0, 0.1, 0.05, 0.2, 5.0)

    assert interval.status == "crossed"
    assert (interval.lower_s, interval.point_s, interval.upper_s) == (0.0, 0.0, 0.0)


def test_a_rising_trend_reaches_an_upper_limit_inside_the_interval_of_its_slope():
    interval = TimeToThreshold.estimate(2.0, 0.5, 0.25, 1.0, 6.0)

    assert interval.status == "bounded"
    assert (interval.lower_s, interval.point_s, interval.upper_s) == (4.0, 8.0, 16.0)


def test_a_falling_trend_reaches_a_lower_limit_the_same_way():
    interval = TimeToThreshold.estimate(6.0, -0.5, -1.0, -0.25, 2.0)

    assert interval.status == "bounded"
    assert (interval.lower_s, interval.point_s, interval.upper_s) == (4.0, 8.0, 16.0)


def test_a_slope_interval_that_holds_zero_has_no_upper_bound_and_no_point():
    interval = TimeToThreshold.estimate(2.0, 0.5, -0.1, 1.0, 6.0)

    assert interval.status == "unbounded"
    assert interval.lower_s == 4.0
    assert interval.contains(1e12)
    assert not interval.contains(3.0)


def test_a_trend_moving_away_from_the_limit_is_receding_and_gives_no_time():
    interval = TimeToThreshold.estimate(2.0, -0.5, -1.0, -0.25, 6.0)

    assert interval.status == "receding"
    assert not interval.contains(0.0)


def test_a_slope_outside_its_own_interval_is_refused():
    with pytest.raises(PdmError, match="outside its own interval"):
        TimeToThreshold.estimate(2.0, 2.0, 0.1, 1.0, 6.0)


# INV-PDM-2.


@pytest.mark.property
@settings(max_examples=40, deadline=None)
@given(
    seed=st.integers(min_value=0, max_value=2**31),
    n=st.integers(min_value=40, max_value=200),
    running_share=st.floats(min_value=0.2, max_value=0.8),
    idle_level=st.floats(min_value=0.1, max_value=50.0),
    running_gain=st.floats(min_value=0.5, max_value=80.0),
)
def test_inv_pdm_2_the_residual_of_a_fault_free_series_has_a_mean_of_zero(
    seed, n, running_share, idle_level, running_gain
):
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=seed)
    running = rng.random(n) < running_share
    assume(4 < int(running.sum()) < n - 4)
    loaded = rng.random(n) < 0.5
    assume(len({(bool(r), bool(h)) for r, h in zip(running, loaded, strict=True)}) == 4)
    values = idle_level + running_gain * running + 0.3 * loaded + rng.normal(0.0, 0.05, n)
    factors = {
        "motor": ["running" if flag else "idle" for flag in running],
        "load_band": ["high" if flag else "low" for flag in loaded],
    }

    fit = DutyCycleRegression.fit(values, factors)
    residual = fit.residuals(values, factors)

    scale = float(np.mean(np.abs(values)))
    assert abs(math.fsum(residual) / n) <= 1e-9 * scale


def test_the_correction_recovers_the_level_each_twin_state_explains():
    factors = {"motor": ["idle", "running", "idle", "running", "idle", "running"]}
    values = [1.0, 5.0, 1.0, 5.0, 1.0, 5.0]

    fit = DutyCycleRegression.fit(values, factors)

    assert fit.levels == {"motor": ("idle", "running")}
    assert fit.expected({"motor": "idle"}) == pytest.approx(1.0, abs=1e-12)
    assert fit.expected({"motor": "running"}) == pytest.approx(5.0, abs=1e-12)
    assert fit.residuals([6.5], {"motor": ["running"]}) == pytest.approx((1.5,), abs=1e-12)


def test_a_twin_state_the_reference_span_never_saw_is_refused():
    fit = DutyCycleRegression.fit([1.0, 5.0, 1.0, 5.0], {"motor": ["idle", "running"] * 2})

    with pytest.raises(PdmError, match="was not in the reference span"):
        fit.expected({"motor": "faulted"})


def test_collinear_twin_state_factors_are_refused():
    labels = ["idle", "running", "idle", "running", "idle", "running"]
    with pytest.raises(PdmError, match="collinear"):
        DutyCycleRegression.fit(
            [1.0, 5.0, 1.1, 5.1, 0.9, 4.9], {"motor": labels, "speed_band": labels}
        )


def test_a_single_twin_state_reduces_to_the_mean():
    fit = DutyCycleRegression.fit([2.0, 4.0, 6.0], {"motor": ["running"] * 3})

    assert fit.coefficients == (4.0,)
    assert fit.residual_sd == pytest.approx(2.0)


# INV-PDM-3.


@pytest.mark.property
@given(
    ball_count=st.integers(min_value=3, max_value=40),
    ball_diameter=st.floats(min_value=1.0, max_value=50.0),
    clearance=st.floats(min_value=1.05, max_value=20.0),
    contact_angle=st.floats(min_value=0.0, max_value=math.radians(60)),
    shaft_rate=st.floats(min_value=0.5, max_value=400.0),
)
def test_inv_pdm_3_the_defect_frequencies_of_a_physical_bearing(
    ball_count, ball_diameter, clearance, contact_angle, shaft_rate
):
    bearing = BearingGeometry(
        ball_count=ball_count,
        ball_diameter=ball_diameter,
        pitch_diameter=ball_diameter * clearance,
        contact_angle_rad=contact_angle,
    )

    found = bearing.frequencies(shaft_rate)

    assert min(found.ftf, found.bpfo, found.bpfi, found.bsf) > 0
    assert found.bpfi > found.bpfo
    assert found.ftf < shaft_rate / 2
    assert found.bpfo == ball_count * found.ftf


def test_the_defect_frequencies_of_one_worked_geometry():
    # Nine balls of diameter 8 on a pitch circle of 40, no contact angle, at
    # 25 Hz. The ratio Bd/Pd is 0.2.
    found = BearingGeometry(ball_count=9, ball_diameter=8.0, pitch_diameter=40.0).frequencies(25.0)

    assert found.ftf == pytest.approx(10.0)
    assert found.bpfo == pytest.approx(90.0)
    assert found.bpfi == pytest.approx(135.0)
    assert found.bsf == pytest.approx(60.0)


@pytest.mark.parametrize(
    ("geometry", "message"),
    [
        ({"ball_diameter": 40.0, "pitch_diameter": 40.0}, "below the pitch diameter"),
        ({"ball_diameter": 8.0, "pitch_diameter": 40.0, "contact_angle_rad": 1.6}, "quarter turn"),
    ],
)
def test_a_geometry_that_is_not_a_bearing_is_refused(geometry, message):
    with pytest.raises(PdmError, match=message):
        BearingGeometry(ball_count=9, **geometry).frequencies(25.0)


# Features.


def _tone(frequency_hz: float, amplitude: float, *, rate: float = 1000.0, n: int = 1000):
    t = np.arange(n) / rate
    return amplitude * np.sin(2 * math.pi * frequency_hz * t)


def test_the_features_of_a_sine_are_the_ones_a_sine_has():
    window = FeatureWindow(samples=tuple(_tone(50.0, 2.0)), sample_rate_hz=1000.0)

    features = extract_features(window)

    assert features.mean == pytest.approx(0.0, abs=1e-12)
    assert features.rms == pytest.approx(2.0 / math.sqrt(2))
    assert features.kurtosis == pytest.approx(1.5)
    assert features.crest_factor == pytest.approx(math.sqrt(2), rel=1e-3)


def test_a_window_below_the_minimum_emits_no_features():
    window = FeatureWindow(samples=(1.0, 2.0, 3.0), sample_rate_hz=10.0)

    with pytest.raises(InsufficientSamplesError, match="below the minimum of 120"):
        extract_features(window, min_samples=120)


def test_a_tone_puts_its_mean_square_in_the_band_that_holds_it():
    bearing = BearingGeometry(ball_count=9, ball_diameter=8.0, pitch_diameter=40.0)
    bands = harmonic_bands(25.0, bearing)
    signal = _tone(25.0, 1.0) + _tone(90.0, 0.4)
    window = FeatureWindow(samples=tuple(signal), sample_rate_hz=1000.0)

    energy = band_energies(window, bands, half_width_hz=2.0)

    assert sorted(energy) == ["1x", "2x", "3x", "bpfi", "bpfo", "bsf", "ftf"]
    assert energy["1x"] == pytest.approx(0.5)
    assert energy["bpfo"] == pytest.approx(0.08)
    assert energy["bpfi"] == pytest.approx(0.0, abs=1e-12)
    assert energy["2x"] == pytest.approx(0.0, abs=1e-12)


def test_a_band_past_the_nyquist_frequency_is_refused():
    window = FeatureWindow(samples=tuple(_tone(25.0, 1.0)), sample_rate_hz=1000.0)

    with pytest.raises(PdmError, match="Nyquist"):
        band_energies(window, {"far": 499.5}, half_width_hz=2.0)


# Mann-Kendall.


def test_a_strictly_rising_short_series_has_the_exact_p_value_of_two_orderings():
    result = MannKendall().test([1.0, 2.0, 3.0, 4.0, 5.0])

    # Of the 120 orderings of five values, one rises all the way and one falls.
    assert (result.s, result.tau, result.method) == (10, 1.0, "exact")
    assert result.p_value == pytest.approx(2 / 120)
    assert result.trend == "increasing"


def test_the_exact_null_counts_every_ordering_of_four_values():
    # S over the 24 orderings of four values: 6 once, 4 three times, 2 five
    # times, 0 six times, and the mirror below zero.
    result = MannKendall().test([1.0, 2.0, 4.0, 3.0])

    assert result.s == 4
    assert result.p_value == pytest.approx(8 / 24)
    assert result.trend == "none"


def test_a_long_series_uses_the_normal_approximation_with_the_continuity_correction():
    values = [float(v) for v in range(1, 21)]
    values[9], values[10] = values[10], values[9]

    result = MannKendall().test(values)

    # 190 pairs, one discordant: S = 188. Variance 20 * 19 * 45 / 18 = 950.
    assert (result.s, result.method) == (188, "normal_approximation")
    assert result.variance == pytest.approx(950.0)
    z = 187 / math.sqrt(950)
    assert result.p_value == pytest.approx(math.erfc(z / math.sqrt(2)))
    assert result.trend == "increasing"


def test_ties_shrink_the_variance_and_force_the_normal_approximation():
    result = MannKendall().test([1.0, 1.0, 2.0, 3.0, 3.0, 3.0])

    # n = 6: 6 * 5 * 17 = 510. Ties of 2 and 3: 2 * 1 * 9 + 3 * 2 * 11 = 84.
    assert result.method == "normal_approximation"
    assert result.variance == pytest.approx((510 - 84) / 18)
    assert result.s == 11


def test_a_falling_series_is_a_decreasing_trend_and_a_flat_one_is_none():
    assert MannKendall().test([float(v) for v in range(30, 0, -1)]).trend == "decreasing"
    assert MannKendall().test([2.0] * 30).trend == "none"


def test_a_trend_test_needs_three_values():
    with pytest.raises(InsufficientSamplesError, match="at least 3"):
        MannKendall().test([1.0, 2.0])


# Theil-Sen and least squares.


def test_an_exact_line_gives_its_own_slope_and_an_interval_of_no_width():
    times = [float(t) for t in range(12)]
    values = [3.0 + 0.25 * t for t in times]

    line = TheilSen().fit(times, values)
    ols = OrdinaryLeastSquares.fit(times, values)

    assert (line.slope, line.slope_lower, line.slope_upper) == (0.25, 0.25, 0.25)
    assert line.level(11.0) == pytest.approx(5.75)
    assert not line.straddles_zero
    assert ols.slope == pytest.approx(0.25)
    assert ols.intercept == pytest.approx(3.0)
    assert ols.residual_sd == pytest.approx(0.0, abs=1e-12)


def test_one_wild_value_moves_least_squares_and_not_theil_sen():
    times = [float(t) for t in range(15)]
    values = [1.0 + 0.5 * t for t in times]
    values[-1] += 100.0

    line = TheilSen().fit(times, values)
    ols = OrdinaryLeastSquares.fit(times, values)

    assert line.slope == pytest.approx(0.5)
    assert ols.slope > 2.0


def test_the_slope_interval_ranks_are_set_by_the_mann_kendall_variance():
    # Twelve points give 66 pairwise slopes. The variance is 12 * 11 * 29 / 18,
    # so the reach is 1.959964 * sqrt(212.667) = 28.582, the lower rank is
    # (66 - 28.582) / 2 = 18.709, and the upper rank is 48.291.
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=7)
    times = [float(t) for t in range(12)]
    values = [0.3 * t + float(rng.normal(0.0, 1.0)) for t in times]
    slopes = sorted(
        (values[j] - values[i]) / (times[j] - times[i]) for i in range(12) for j in range(i + 1, 12)
    )

    line = TheilSen().fit(times, values)

    reach = 1.959963984540054 * math.sqrt(12 * 11 * 29 / 18)
    lower_rank, upper_rank = (66 - reach) / 2, (66 + reach) / 2 + 1
    expected_lower = slopes[17] + (lower_rank - 18) * (slopes[18] - slopes[17])
    expected_upper = slopes[47] + (upper_rank - 48) * (slopes[48] - slopes[47])
    assert math.floor(lower_rank) == 18
    assert math.floor(upper_rank) == 48
    assert line.slope_lower == pytest.approx(expected_lower)
    assert line.slope_upper == pytest.approx(expected_upper)
    assert line.slope_lower <= line.slope <= line.slope_upper


def test_a_slope_interval_needs_ten_points_in_time_order():
    with pytest.raises(InsufficientSamplesError, match="at least 10 points"):
        TheilSen().fit([0.0, 1.0, 2.0], [1.0, 2.0, 3.0])
    with pytest.raises(PdmError, match="strictly increasing"):
        TheilSen().fit([0.0, 0.0, *range(1, 10)], [float(v) for v in range(11)])


def test_noise_with_no_trend_gives_a_slope_interval_that_holds_zero():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=11)
    times = [float(t) for t in range(200)]

    line = TheilSen().fit(times, rng.normal(0.0, 1.0, 200))

    assert line.straddles_zero


# EWMA.


def test_an_ewma_stays_inside_its_limits_on_the_baseline_and_leaves_them_on_a_shift():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=3)
    baseline = rng.normal(0.0, 1.0, 200)
    shifted = rng.normal(1.5, 1.0, 60)

    quiet = EwmaResidual().monitor(baseline, baseline[:100])
    alarm = EwmaResidual().monitor(baseline, shifted)

    assert quiet.first_alarm_index is None
    assert alarm.direction == "above"
    assert alarm.first_alarm_index is not None
    assert alarm.first_alarm_index < 15


def test_the_ewma_statistic_and_limits_follow_their_definition():
    baseline = [0.0, 1.0] * 20
    alarm = EwmaResidual(lam=0.5, L=3.0).monitor(baseline, [2.5, 2.5])

    # Center 0.5, mean moving range 1, sigma 1 / (2 / sqrt(pi)).
    sigma = math.sqrt(math.pi) / 2
    assert alarm.center_line == pytest.approx(0.5)
    assert alarm.sigma_hat == pytest.approx(sigma)
    assert alarm.statistic == pytest.approx((1.5, 2.0))
    assert alarm.ucl[0] == pytest.approx(0.5 + 3 * sigma * math.sqrt(1 / 3 * (1 - 0.25)))
    assert alarm.ucl[1] == pytest.approx(0.5 + 3 * sigma * math.sqrt(1 / 3 * (1 - 0.0625)))
    # 1.5 is inside the first limit of 1.829, and 2.0 is past the second of 1.986.
    assert (alarm.first_alarm_index, alarm.direction) == (1, "above")


def test_an_ewma_baseline_below_its_minimum_is_refused():
    with pytest.raises(InsufficientSamplesError, match="needs 30 values"):
        EwmaResidual().monitor([0.0] * 10, [1.0])


# The prediction.


def test_a_prediction_carries_the_trend_the_slope_interval_and_the_crossing():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=5)
    times = [900.0 * i for i in range(96)]
    values = [1e-5 * t + float(rng.normal(0.0, 0.02)) for t in times]

    prediction = predict(times, values, limit=2.0, device_id="conv-02-motor", channel_id="vib_rms")

    assert prediction.subject == "pdm.prediction.v1"
    assert prediction.mann_kendall.trend == "increasing"
    assert prediction.time_to_threshold.status == "bounded"
    assert prediction.slope_lower_per_s <= 1e-5 <= prediction.slope_upper_per_s
    assert prediction.predicted_at == times[-1]
    # The clean line reaches 2.0 at t = 200000 s.
    assert prediction.crossing_lower_ts is not None
    assert prediction.crossing_upper_ts is not None
    assert prediction.crossing_lower_ts <= 200000.0 <= prediction.crossing_upper_ts
    assert prediction.inside_planning_horizon
    assert prediction.ols_slope_per_s == pytest.approx(1e-5, rel=0.1)


def test_a_prediction_on_noise_says_the_interval_has_no_upper_bound():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=5)
    times = [900.0 * i for i in range(96)]

    prediction = predict(
        times, rng.normal(0.0, 0.02, 96), limit=2.0, device_id="conv-02-motor", channel_id="vib_rms"
    )

    assert prediction.time_to_threshold.status == "unbounded"
    assert prediction.time_to_threshold.point_s is None
    assert prediction.crossing_upper_ts is None
    assert not prediction.inside_planning_horizon


# The learned detector and the bakeoff.


def test_an_isolation_forest_scores_a_far_point_above_the_points_it_was_fitted_on():
    rng = generator_for("model.train.isolation_forest.seed", base_seed=13)
    rows = rng.normal(0.0, 1.0, (300, 3))
    forest = IsolationForestDetector(n_trees=50, subsample=128)
    forest.fit(rows, generator_for("model.train.isolation_forest.seed", base_seed=17))

    inside = forest.score(rows[:50])
    outside = forest.score([[9.0, 9.0, 9.0]])[0]

    assert outside > max(inside)
    assert all(0 < value < 1 for value in (*inside, outside))


def test_an_isolation_forest_fit_is_a_function_of_its_seed_and_its_rows():
    rows = generator_for("model.train.isolation_forest.seed", base_seed=13).normal(0, 1, (80, 2))

    def scores(seed: int) -> tuple[float, ...]:
        forest = IsolationForestDetector(n_trees=20, subsample=64)
        forest.fit(rows, generator_for("model.train.isolation_forest.seed", base_seed=seed))
        return forest.score(rows[:10])

    assert scores(1) == scores(1)
    assert scores(1) != scores(2)


def test_the_bakeoff_reports_every_detector_and_counts_an_early_alarm_as_false():
    incidents = [
        Incident(
            incident_id="a", onset_index=100, failure_index=500, n_samples=600, sample_period_s=900
        ),
        Incident(
            incident_id="b", onset_index=200, failure_index=400, n_samples=600, sample_period_s=900
        ),
        Incident(incident_id="clean", n_samples=672, sample_period_s=900),
    ]
    alarms = {
        "theil_sen": {"a": 140, "b": 260, "clean": None},
        "ewma": {"a": 110, "b": None, "clean": 50},
        "isolation_forest": {"a": 90, "b": 230, "clean": None},
    }

    reports = {report.detector_id: report for report in bakeoff(incidents, alarms)}

    assert sorted(reports) == ["ewma", "isolation_forest", "theil_sen"]
    trend = reports["theil_sen"]
    assert (trend.detection_rate, trend.false_alarms, trend.censored_n) == (1.0, 0, 0)
    assert trend.mttd_p50_s == pytest.approx(50 * 900)
    assert trend.prognostic_horizon_p50_s == pytest.approx(250 * 900)
    ewma = reports["ewma"]
    assert (ewma.detection_rate, ewma.false_alarms, ewma.censored_n) == (0.5, 1, 1)
    # Fault-free time: 100 + 200 + 672 samples of 900 s.
    assert ewma.fp_per_device_week == pytest.approx(1 / (972 * 900 / 604800))
    forest = reports["isolation_forest"]
    assert (forest.detection_rate, forest.false_alarms) == (0.5, 1)


def test_the_bakeoff_refuses_a_detector_with_no_result_for_an_incident():
    incidents = [Incident(incident_id="a", onset_index=1, n_samples=10, sample_period_s=1)]

    with pytest.raises(PdmError, match="has no result for"):
        bakeoff(incidents, {"ewma": {}})


# Detect, then trend.


def _ramp_after(change: int, n: int, *, slope: float, seed: int) -> list[float]:
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=seed)
    return [max(0, i - change) * slope + float(rng.normal(0.0, 0.1)) for i in range(n)]


def test_the_change_an_alarm_points_back_to_is_where_the_statistic_left_the_center_line():
    baseline = [0.1, -0.1] * 20
    series = [-0.2, -0.2, -0.2, 0.4, 0.8, 1.2, 1.6, 2.0]

    alarm = EwmaResidual().monitor(baseline, series)

    # The statistic is below the center line through index 2 and above it
    # from index 3. It passes the limit two points later.
    assert alarm.statistic[2] < alarm.center_line < alarm.statistic[3]
    assert alarm.first_alarm_index == 5
    assert alarm.change_index == 2


def test_no_alarm_means_no_change_and_no_prediction():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=3)
    baseline = rng.normal(0.0, 0.1, 100)
    times = [900.0 * i for i in range(60)]

    found = assess(
        baseline, times, baseline[:60], limit=2.0, device_id="conv-02-motor", channel_id="vib"
    )

    assert (found.alarm_index, found.change_index, found.prediction) == (None, None, None)


def test_the_trend_is_fitted_from_the_change_and_not_from_the_quiet_stretch_before_it():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=3)
    baseline = rng.normal(0.0, 0.1, 100)
    times = [900.0 * i for i in range(160)]
    values = _ramp_after(80, 160, slope=0.01, seed=9)

    found = assess(baseline, times, values, limit=2.0, device_id="conv-02-motor", channel_id="vib")
    whole = predict(times, values, limit=2.0, device_id="conv-02-motor", channel_id="vib")

    assert found.prediction is not None
    # The rise starts at index 80 and is a tenth of the noise a sample, so
    # the estimate lands a few samples after it.
    assert found.change_index is not None
    assert 80 <= found.change_index <= 90
    assert found.prediction.window_start == times[found.change_index]
    # The clean ramp climbs 0.01 a sample, which is 0.01 / 900 a second. The
    # line through the whole series is flatter than the rise it holds.
    true_slope = 0.01 / 900.0
    fitted = found.prediction
    assert fitted.slope_lower_per_s <= true_slope <= fitted.slope_upper_per_s
    assert whole.slope_upper_per_s < true_slope


def test_an_alarm_with_too_few_points_after_the_change_gives_no_prediction_yet():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=3)
    baseline = rng.normal(0.0, 0.1, 100)
    times = [900.0 * i for i in range(86)]
    values = _ramp_after(80, 86, slope=0.2, seed=9)

    found = assess(baseline, times, values, limit=9.0, device_id="conv-02-motor", channel_id="vib")

    assert found.alarm_index is not None
    assert found.prediction is None


def test_a_watch_for_a_rise_is_not_started_by_a_run_of_low_readings():
    baseline = [0.1, -0.1] * 20
    low_then_high = [-0.6] * 6 + [0.9] * 8

    both = EwmaResidual().monitor(baseline, low_then_high)
    above = EwmaResidual().monitor(baseline, low_then_high, side="above")

    assert (both.direction, both.first_alarm_index) == ("below", 0)
    assert above.direction == "above"
    assert above.first_alarm_index is not None
    assert above.first_alarm_index >= 6


# The ramp model.

HOUR = 3600.0
#: 65 hourly readings: a 64-hour window, so an onset on a whole hour is one
#: of the 64 onsets the fit tries.
RAMP_TIMES = [HOUR * i for i in range(65)]


def _power_ramp(onset_h: float, exponent: float, level_at_end: float) -> list[float]:
    """A noise-free ramp over `RAMP_TIMES` that stands at `level_at_end` at hour 64."""
    return [
        level_at_end * ((at / HOUR - onset_h) / (64.0 - onset_h)) ** exponent
        if at / HOUR > onset_h
        else 0.0
        for at in RAMP_TIMES
    ]


def _noisy(values: list[float], sd: float, seed: int) -> list[float]:
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=seed)
    return [value + float(rng.normal(0.0, sd)) for value in values]


def test_a_ramp_with_no_noise_is_recovered_with_its_onset_exponent_and_crossing():
    # Onset at hour 16, exponent 2, level 4 at hour 64. It reaches 9 where
    # ((t - 16) / 48) ** 2 == 9 / 4, which is hour 88: 24 hours ahead.
    fit = PowerRamp().fit(RAMP_TIMES, _power_ramp(16.0, 2.0, 4.0), limit=9.0)

    assert fit.onset_ts == 16 * HOUR
    assert fit.exponent == 2.0
    assert fit.residual_sum_squares == pytest.approx(0.0, abs=1e-9)
    assert fit.level(64 * HOUR) == pytest.approx(4.0)
    assert fit.level(10 * HOUR) == 0.0
    interval = fit.time_to_threshold
    assert interval.status == "bounded"
    assert interval.point_s == pytest.approx(24 * HOUR)
    # With nothing left over, no other curve is supported.
    assert interval.lower_s == pytest.approx(24 * HOUR, rel=1e-4)
    assert interval.upper_s == pytest.approx(24 * HOUR, rel=1e-4)


def test_a_straight_ramp_is_the_ramp_with_exponent_one():
    fit = PowerRamp().fit(RAMP_TIMES, _power_ramp(32.0, 1.0, 2.0), limit=3.0)

    assert (fit.onset_ts, fit.exponent) == (32 * HOUR, 1.0)
    # 2 at hour 64 and one more every 16 hours.
    assert fit.time_to_threshold.point_s == pytest.approx(16 * HOUR)


@pytest.mark.parametrize("exponent", [1.0, 2.0, 3.0])
@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_the_ramp_interval_holds_its_point_whenever_it_is_bounded(exponent, seed):
    values = _noisy(_power_ramp(16.0, exponent, 4.0), 0.2, seed)

    interval = PowerRamp().fit(RAMP_TIMES, values, limit=9.0).time_to_threshold

    assert interval.status in ("bounded", "unbounded")
    assert interval.lower_s is not None
    if interval.status == "bounded":
        assert interval.point_s is not None
        assert interval.upper_s is not None
        assert 0 <= interval.lower_s <= interval.point_s <= interval.upper_s
        assert interval.contains(interval.point_s)
    else:
        assert interval.point_s is None
        assert interval.upper_s is None


def test_a_wider_confidence_level_gives_an_interval_that_holds_the_narrower_one():
    values = _noisy(_power_ramp(16.0, 2.0, 4.0), 0.1, 5)

    narrow = PowerRamp(ci_level=0.80).fit(RAMP_TIMES, values, limit=9.0).time_to_threshold
    wide = PowerRamp(ci_level=0.95).fit(RAMP_TIMES, values, limit=9.0).time_to_threshold

    assert narrow.status == wide.status == "bounded"
    assert narrow.lower_s is not None
    assert narrow.upper_s is not None
    assert wide.lower_s is not None
    assert wide.upper_s is not None
    assert wide.lower_s <= narrow.lower_s
    assert narrow.upper_s <= wide.upper_s
    assert wide.upper_s - wide.lower_s > narrow.upper_s - narrow.lower_s


def test_noise_with_no_ramp_in_it_gives_no_bounded_crossing():
    values = _noisy([0.0] * len(RAMP_TIMES), 0.2, 6)

    interval = PowerRamp().fit(RAMP_TIMES, values, limit=9.0).time_to_threshold

    assert interval.status in ("unbounded", "receding")
    assert interval.point_s is None
    assert interval.upper_s is None


def test_a_fall_toward_a_limit_below_reads_as_the_rise_it_mirrors():
    rising = _noisy(_power_ramp(16.0, 2.0, 4.0), 0.1, 7)
    falling = [10.0 - value for value in rising]

    up = PowerRamp().fit(RAMP_TIMES, rising, limit=9.0)
    down = PowerRamp().fit(RAMP_TIMES, falling, limit=1.0, center=10.0)

    # `10 - (10 - value)` is the value to rounding and no closer.
    assert down.time_to_threshold.status == up.time_to_threshold.status == "bounded"
    for name in ("point_s", "lower_s", "upper_s"):
        assert getattr(down.time_to_threshold, name) == pytest.approx(
            getattr(up.time_to_threshold, name), rel=1e-9
        )
    assert (down.onset_ts, down.exponent) == (up.onset_ts, up.exponent)
    assert down.scale == pytest.approx(-up.scale)
    assert down.level(64 * HOUR) == pytest.approx(10.0 - up.level(64 * HOUR))


def test_a_ramp_already_past_the_limit_has_crossed():
    fit = PowerRamp().fit(RAMP_TIMES, _power_ramp(16.0, 2.0, 4.0), limit=3.0)

    interval = fit.time_to_threshold
    assert (interval.status, interval.point_s, interval.lower_s, interval.upper_s) == (
        "crossed",
        0.0,
        0.0,
        0.0,
    )


def test_a_ramp_steeper_than_any_exponent_tried_says_its_interval_is_cut():
    inside = PowerRamp().fit(RAMP_TIMES, _noisy(_power_ramp(16.0, 2.0, 4.0), 0.05, 8), limit=9.0)
    beyond = PowerRamp().fit(RAMP_TIMES, _noisy(_power_ramp(16.0, 6.0, 4.0), 0.05, 8), limit=9.0)

    assert not inside.exponent_at_edge
    assert beyond.exponent_at_edge


def test_the_ramp_fit_refuses_what_it_cannot_fit():
    values = _power_ramp(16.0, 2.0, 4.0)

    with pytest.raises(InsufficientSamplesError, match="at least 10"):
        PowerRamp().fit(RAMP_TIMES[:9], values[:9], limit=9.0)
    with pytest.raises(PdmError, match="starts from"):
        PowerRamp().fit(RAMP_TIMES, values, limit=0.0)
    with pytest.raises(PdmError, match="finite"):
        PowerRamp().fit(RAMP_TIMES, values, limit=math.inf)
    with pytest.raises(PdmError, match="ci_level"):
        PowerRamp(ci_level=1.0)
    with pytest.raises(PdmError, match="positive"):
        PowerRamp(exponents=[1.0, 0.0])
    with pytest.raises(PdmError, match="onsets"):
        PowerRamp(onsets=0)


def test_the_ramp_prediction_carries_the_interval_as_instants_and_the_horizon_verdict():
    values = _noisy(_power_ramp(16.0, 2.0, 4.0), 0.02, 9)

    near = predict_ramp(RAMP_TIMES, values, limit=9.0, device_id="conv-02-motor", channel_id="vib")
    short_horizon = predict_ramp(
        RAMP_TIMES,
        values,
        limit=9.0,
        device_id="conv-02-motor",
        channel_id="vib",
        config=PdmConfig(planning_horizon_days=0.5),
    )

    assert (near.subject, near.model) == ("pdm.prediction.v1", "power_ramp")
    assert (near.predicted_at, near.window_start, near.n_samples) == (64 * HOUR, 0.0, 65)
    interval = near.time_to_threshold
    assert interval.status == "bounded"
    assert interval.lower_s is not None
    assert interval.upper_s is not None
    assert near.crossing_lower_ts == 64 * HOUR + interval.lower_s
    assert near.crossing_upper_ts == 64 * HOUR + interval.upper_s
    assert interval.contains(24 * HOUR)
    assert near.level == pytest.approx(4.0, abs=0.1)
    # The crossing is about a day out: inside 30 days, outside half a day.
    assert near.inside_planning_horizon
    assert not short_horizon.inside_planning_horizon


def test_assess_ramp_waits_for_the_alarm_and_then_fits_the_whole_series():
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=3)
    baseline = [float(value) for value in rng.normal(0.0, 0.1, 100)]
    quiet = _noisy([0.0] * len(RAMP_TIMES), 0.1, 10)
    rising = _noisy(_power_ramp(16.0, 2.0, 4.0), 0.1, 10)

    before = assess_ramp(
        baseline, RAMP_TIMES, quiet, limit=9.0, device_id="conv-02-motor", channel_id="vib"
    )
    after = assess_ramp(
        baseline, RAMP_TIMES, rising, limit=9.0, device_id="conv-02-motor", channel_id="vib"
    )

    assert before.alarm_index is None
    assert before.prediction is None
    assert after.alarm_index is not None
    assert after.prediction is not None
    # The fit took the quiet stretch too, and placed the onset inside it.
    assert after.prediction.window_start == 0.0
    assert after.prediction.n_samples == len(RAMP_TIMES)
    assert after.prediction.onset_ts == pytest.approx(16 * HOUR, abs=6 * HOUR)


def test_the_same_series_gives_the_same_ramp_fit():
    values = _noisy(_power_ramp(16.0, 2.0, 4.0), 0.1, 11)

    assert PowerRamp().fit(RAMP_TIMES, values, limit=9.0) == PowerRamp().fit(
        RAMP_TIMES, values, limit=9.0
    )
