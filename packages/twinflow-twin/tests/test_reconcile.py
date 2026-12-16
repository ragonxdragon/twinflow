"""Twin against reality: the estimators, the acceptance rule, and divergence."""

from __future__ import annotations

import math

import pytest

from twinflow.rng import generator_for
from twinflow.twin.reconcile import (
    CUSUM_H,
    DivergenceMonitor,
    ReconcileError,
    SyncPolicy,
    _digamma,
    _trigamma,
    calibrate,
    fit,
    pettitt,
)

PATH = "/layout/stations/0/service_time"


def _draws(seed: int, n: int, *, family: str, scale: float, shape: float = 1.0) -> list[float]:
    rng = generator_for("twin.reconcile.test_draws", base_seed=seed)
    if family == "lognormal":
        return [scale * float(x) for x in rng.lognormal(0.0, shape, size=n)]
    if family == "gamma":
        return [float(x) for x in rng.gamma(shape, scale, size=n)]
    return [float(x) for x in rng.exponential(scale, size=n)]


def test_digamma_and_trigamma_match_their_closed_forms():
    """psi(1) = -gamma, psi(1/2) = -gamma - 2 ln 2, psi'(1) = pi^2 / 6."""
    euler = 0.5772156649015329
    assert _digamma(1.0) == pytest.approx(-euler, abs=1e-12)
    assert _digamma(0.5) == pytest.approx(-euler - 2 * math.log(2), abs=1e-12)
    assert _trigamma(1.0) == pytest.approx(math.pi**2 / 6, abs=1e-12)


def test_the_gamma_fit_satisfies_its_likelihood_equation():
    values = _draws(1, 400, family="gamma", scale=10.0, shape=2.5)
    mean, _, shape = fit(values, "gamma")
    assert shape is not None
    s = math.log(mean) - math.fsum(math.log(v) for v in values) / len(values)
    assert math.log(shape) - _digamma(shape) == pytest.approx(s, abs=1e-10)
    assert shape == pytest.approx(2.5, rel=0.2)


def test_the_lognormal_fit_reports_the_median_dist_spec_means():
    median, _, sigma = fit(_draws(2, 2000, family="lognormal", scale=30.0, shape=0.4), "lognormal")
    assert median == pytest.approx(30.0, rel=0.05)
    assert sigma == pytest.approx(0.4, rel=0.05)


def test_a_fit_on_one_observation_is_refused():
    with pytest.raises(ReconcileError):
        fit([1.0], "exponential")


def test_pettitt_finds_a_step_and_not_noise():
    rng = generator_for("twin.reconcile.test_draws", base_seed=3)
    shifted = [float(x) for x in rng.normal(10, 1, 30)] + [float(x) for x in rng.normal(14, 1, 30)]
    at, p = pettitt(shifted)
    assert 27 <= at <= 33
    assert p < 0.001
    _, p_noise = pettitt([float(x) for x in rng.normal(10, 1, 60)])
    assert p_noise > 0.05


def test_a_large_window_from_a_drifted_process_is_accepted_and_patches_config():
    observed = _draws(4, 400, family="exponential", scale=33.0)
    estimate = calibrate(PATH, observed, family="exponential", prior=30.0)
    assert estimate.accepted, estimate.rejection_reason
    assert 30.0 < estimate.estimate < estimate.fitted
    assert estimate.config_patch() == [
        {"op": "replace", "path": f"{PATH}/scale_s", "value": estimate.estimate}
    ]


def test_a_thin_window_is_shrunk_toward_the_prior():
    """Twenty observations do not rewrite a parameter, per section 5.14 step 3."""
    observed = _draws(5, 20, family="exponential", scale=60.0)
    estimate = calibrate(PATH, observed, family="exponential", prior=30.0)
    assert abs(estimate.estimate - 30.0) < abs(estimate.fitted - 30.0)
    assert not estimate.accepted
    assert estimate.config_patch() == []


def test_a_step_past_the_policy_limit_is_rejected_with_its_reason():
    observed = _draws(6, 600, family="exponential", scale=60.0)
    estimate = calibrate(PATH, observed, family="exponential", prior=30.0, policy=SyncPolicy())
    assert not estimate.accepted
    assert estimate.rejection_reason is not None
    assert "exceeds" in estimate.rejection_reason


def test_a_change_point_pauses_acceptance():
    observed = _draws(7, 200, family="lognormal", scale=30.0, shape=0.2) + _draws(
        8, 200, family="lognormal", scale=38.0, shape=0.2
    )
    estimate = calibrate(PATH, observed, family="lognormal", prior=34.0)
    assert estimate.changepoint_detected
    assert not estimate.accepted


def _ensemble(center: float, seed: int) -> list[float]:
    return [
        float(x)
        for x in generator_for("twin.reconcile.test_draws", base_seed=seed).normal(center, 2.0, 30)
    ]


def test_a_twin_that_tracks_reality_stays_in_control():
    """Reality half a predictive standard deviation off, every window: inside
    the CUSUM slack and under the EWMA limit, so nothing fires however long it
    runs. A random walk here would make the test a false-alarm-rate draw."""
    monitor = DivergenceMonitor("throughput_per_hour")
    for window in range(200):
        predicted = _ensemble(100.0, window)
        mean = sum(predicted) / len(predicted)
        sd = (sum((x - mean) ** 2 for x in predicted) / (len(predicted) - 1)) ** 0.5
        monitor.observe(predicted, mean + 0.5 * sd)
    assert monitor.finding() is None
    assert {s.state for s in monitor.history} == {"in_control"}


def test_a_level_shift_diverges_and_suggests_recalibration():
    monitor = DivergenceMonitor("throughput_per_hour")
    for window in range(10):
        monitor.observe(_ensemble(100.0, window), 100.0)
    for window in range(10, 20):
        monitor.observe(_ensemble(100.0, window), 104.0)
    finding = monitor.finding()
    assert finding is not None
    assert finding.suggested_next_tool == "recalibrate"
    assert finding.finding_type == "TWIN_DIVERGENCE"
    assert max(finding.evidence.cusum_high, abs(finding.evidence.ewma)) > 0
    assert (
        monitor.history[-1].cusum_high > CUSUM_H
        or abs(monitor.history[-1].ewma) > monitor.history[-1].ewma_limit
    )


def test_a_shift_with_an_input_change_points_at_the_assignable_cause():
    monitor = DivergenceMonitor("cycle_time_p50")
    for window in range(15):
        monitor.observe(_ensemble(30.0, window), 40.0)
    finding = monitor.finding(input_changed=True)
    assert finding is not None
    assert finding.suggested_next_tool == "investigate_assignable_cause"


def test_the_ewma_limit_widens_to_its_asymptote():
    monitor = DivergenceMonitor("x")
    asymptote = 3.0 * math.sqrt(0.2 / 1.8)
    assert monitor.ewma_limit(1) == pytest.approx(3.0 * 0.2)
    assert monitor.ewma_limit(200) == pytest.approx(asymptote)


def test_an_ensemble_of_one_is_refused():
    with pytest.raises(ReconcileError):
        DivergenceMonitor("x").observe([1.0], 1.0)
