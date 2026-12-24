"""The maintenance queue and the cost of deferral, docs/design/production-quality.md 5.16.

The deferral cost is checked on the twin itself: the failing arm is a station
outage, the healthy arm is the same seed without it, and the paired interval
is compared with the interval two unrelated samples give.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.twin.cmms import (
    MIN_REPLICATIONS,
    CmmsError,
    LognormalFailureTime,
    MaintenanceQueue,
    PriorityWeights,
    Replication,
    UnplannedCost,
    WeibullFailureTime,
    deferral_cost_curve,
    estimate_unplanned_cost,
    flow_time_cost,
    priority_score,
    station_outage_replicator,
    student_t_quantile,
)
from twinflow.twin.station import (
    DistributionSpec,
    PalletArrival,
    StationLineSpec,
    StationOutage,
    StationSpec,
    run_station_line,
)

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
WEIGHTS = PriorityWeights(w_rpn=0.4, w_deferral=0.3, w_safety=0.2, w_criticality=0.1)
SEEDS = tuple(range(3141, 3141 + 30))
OTHER_SEEDS = tuple(range(9001, 9001 + 30))


def _line() -> StationLineSpec:
    return StationLineSpec(
        line_id="cmms-line",
        tick_hz=1_000,
        epoch=EPOCH,
        receiving=StationSpec(
            station_id="recv-01",
            kind="receiving",
            zone_id="dock-a",
            capacity=1,
            service_time=DistributionSpec(family="lognormal", scale_s=30.0, shape=0.4),
        ),
        putaway=StationSpec(
            station_id="put-01",
            kind="putaway",
            zone_id="storage-a",
            capacity=2,
            service_time=DistributionSpec(family="gamma", scale_s=45.0, shape=2.0),
        ),
        staging_capacity=4,
        arrivals=tuple(
            PalletArrival(
                pallet_id=f"plt-{index:04d}",
                sku_id="sku-0001",
                qty_units=10,
                release_tick=index * 60_000,
            )
            for index in range(20)
        ),
    )


OUTAGE = StationOutage(
    station_id="put-01", start_tick=300_000, duration_ticks=1_800_000, failure_mode="bearing"
)


def _unplanned(mean: float = 1000.0, half: float = 100.0) -> UnplannedCost:
    return UnplannedCost(
        mean=mean,
        ci_low=mean - half,
        ci_high=mean + half,
        ci_level=0.95,
        replications=30,
        method="paired_crn_twin_runs",
        reason="Every pair drew the same count from every stream.",
        seeds=SEEDS,
    )


@pytest.mark.parametrize(
    ("p", "dof", "expected"),
    [
        (0.975, 1, 12.706),
        (0.975, 9, 2.262),
        (0.975, 29, 2.045),
        (0.95, 9, 1.833),
        (0.995, 4, 4.604),
    ],
)
def test_the_t_quantile_at_five_fixed_points(p, dof, expected):
    """Values from scipy 1.18.1, rounded to three decimals, so this runs where scipy is absent."""
    assert student_t_quantile(p, dof) == pytest.approx(expected, abs=5e-4)


def test_the_t_quantile_agrees_with_scipy_for_whole_and_fractional_degrees_of_freedom():
    stats = pytest.importorskip("scipy.stats")

    for dof in (1, 2, 3.7, 9, 17.25, 29, 58, 400):
        for p in (0.6, 0.9, 0.95, 0.975, 0.995):
            assert student_t_quantile(p, dof) == pytest.approx(stats.t.ppf(p, dof), rel=1e-9)


def test_the_t_quantile_is_odd_about_one_half_and_nears_the_normal():
    assert student_t_quantile(0.5, 9) == 0.0
    assert student_t_quantile(0.025, 9) == pytest.approx(-student_t_quantile(0.975, 9))
    assert student_t_quantile(0.975, 1e6) == pytest.approx(1.959964, abs=1e-5)
    with pytest.raises(CmmsError):
        student_t_quantile(1.0, 9)
    with pytest.raises(CmmsError):
        student_t_quantile(0.9, 0)


def test_the_lognormal_puts_the_interval_ends_at_its_two_tail_quantiles():
    time = LognormalFailureTime.from_interval(11.6, 37.06, ci_level=0.95)

    assert time.p_fail(11.6) == pytest.approx(0.025)
    assert time.p_fail(37.06) == pytest.approx(0.975)
    assert time.p_fail(math.sqrt(11.6 * 37.06)) == pytest.approx(0.5)
    assert time.p_fail(0.0) == 0.0
    with pytest.raises(CmmsError):
        LognormalFailureTime.from_interval(5.0, 5.0)


def test_the_weibull_reaches_one_minus_one_over_e_at_its_scale():
    time = WeibullFailureTime(scale_days=12.0, shape=2.5)

    assert time.p_fail(12.0) == pytest.approx(1.0 - math.exp(-1.0))
    assert time.p_fail(0.0) == 0.0
    assert time.p_fail(6.0) < time.p_fail(7.0)


def test_the_curve_matches_the_formula_worked_by_hand():
    """Unplanned 1000, planned 200, and P(fail by day 12) of 1 - 1/e."""
    curve = deferral_cost_curve(
        "wo-000001",
        WeibullFailureTime(scale_days=12.0, shape=2.0),
        _unplanned(),
        lambda day: 200.0,
        horizon_days=30,
    )

    p = 1.0 - math.exp(-1.0)
    point = curve.point(12)
    assert point.p_failure == pytest.approx(p)
    assert point.expected_cost == pytest.approx(p * 1000.0)
    assert point.planned_cost == 200.0
    assert point.total_expected_cost == pytest.approx(p * 1000.0 + (1.0 - p) * 200.0)
    assert point.ci_low == pytest.approx(p * 900.0 + (1.0 - p) * 200.0)
    assert point.ci_high == pytest.approx(p * 1100.0 + (1.0 - p) * 200.0)
    assert len(curve.curve) == 31
    assert curve.point(0).total_expected_cost == 200.0
    assert curve.recommended_window == 0
    assert curve.slope_per_day == pytest.approx((1.0 - math.exp(-1 / 144)) * 800.0)
    assert (curve.method, curve.replications) == ("paired_crn_twin_runs", 30)


def test_a_cheaper_window_later_moves_the_recommendation_into_it():
    """A planned changeover on days 5 to 7 makes the work cheap there."""

    def planned(day: int) -> float:
        return 50.0 if 5 <= day <= 7 else 400.0

    curve = deferral_cost_curve(
        "wo-000001", WeibullFailureTime(scale_days=40.0, shape=2.0), _unplanned(), planned
    )

    assert curve.recommended_window == 5
    assert curve.point(5).total_expected_cost < curve.point(0).total_expected_cost


def test_the_recommendation_stays_inside_the_days_allowed():
    curve = deferral_cost_curve(
        "wo-000001",
        WeibullFailureTime(scale_days=12.0, shape=2.0),
        _unplanned(),
        lambda day: 200.0,
        candidate_days=[9, 4, 14],
    )

    assert curve.recommended_window == 4
    with pytest.raises(CmmsError, match="candidate days"):
        deferral_cost_curve(
            "wo-000001",
            WeibullFailureTime(scale_days=12.0, shape=2.0),
            _unplanned(),
            lambda day: 200.0,
            candidate_days=[31],
        )


@given(
    scale=st.floats(2.0, 80.0),
    shape=st.floats(1.0, 4.0),
    unplanned=st.floats(10.0, 5000.0),
    planned=st.floats(1.0, 5000.0),
    horizon=st.integers(1, 45),
)
def test_deferral_curve_monotone(scale, shape, unplanned, planned, horizon):
    """With a hazard that never falls, the failure probability never falls and no earlier day beats
    the recommended one."""
    curve = deferral_cost_curve(
        "wo-000001",
        WeibullFailureTime(scale_days=scale, shape=shape),
        _unplanned(unplanned, 0.1 * unplanned),
        lambda day: planned,
        horizon_days=horizon,
    )

    probabilities = [point.p_failure for point in curve.curve]
    assert probabilities == sorted(probabilities)
    best = curve.point(curve.recommended_window).total_expected_cost
    for point in curve.curve[: curve.recommended_window]:
        assert point.total_expected_cost > best
    for point in curve.curve:
        assert point.total_expected_cost >= best
        assert point.ci_low <= point.total_expected_cost <= point.ci_high
    if unplanned >= planned:
        totals = [point.total_expected_cost for point in curve.curve]
        assert all(b >= a - 1e-9 * abs(a) for a, b in zip(totals, totals[1:], strict=False))


def test_a_failure_probability_that_falls_is_refused():
    class Falling:
        def p_fail(self, days: float) -> float:
            return 0.5 if days < 3 else 0.4

    with pytest.raises(CmmsError, match="after"):
        deferral_cost_curve("wo-000001", Falling(), _unplanned(), lambda day: 1.0)


def test_the_outage_costs_the_line_waiting_time_and_the_pair_is_exact():
    """Thirty paired runs of the twin, which is the count scenario E2E-CMMS-006 names."""
    replicate = station_outage_replicator(
        _line(), OUTAGE, cost=lambda run: flow_time_cost(run, cost_per_pallet_hour=12.0)
    )

    estimate = estimate_unplanned_cost(replicate, seeds=SEEDS)

    assert estimate.method == "paired_crn_twin_runs"
    assert estimate.replications == 30
    assert estimate.mean > 0
    assert estimate.ci_low > 0
    assert estimate.ci_low < estimate.mean < estimate.ci_high
    assert estimate.seeds == SEEDS


def test_common_random_numbers_give_a_narrower_interval_than_unrelated_samples():
    """The same thirty failing runs, against healthy runs on the same seeds and on other seeds."""
    replicate = station_outage_replicator(
        _line(), OUTAGE, cost=lambda run: flow_time_cost(run, cost_per_pallet_hour=12.0)
    )

    paired = estimate_unplanned_cost(replicate, seeds=SEEDS)
    unrelated = estimate_unplanned_cost(
        replicate, seeds=SEEDS, use_common_random_numbers=False, independent_seeds=OTHER_SEEDS
    )

    assert unrelated.method == "independent_samples"
    assert "wider" in unrelated.reason
    assert paired.half_width < unrelated.half_width
    assert unrelated.ci_low < paired.mean < unrelated.ci_high
    # The figures the package README states for this scenario.
    assert paired.mean == pytest.approx(90.94, abs=0.005)
    assert paired.half_width == pytest.approx(2.79, abs=0.005)
    assert unrelated.half_width == pytest.approx(3.44, abs=0.005)
    assert paired.half_width / unrelated.half_width == pytest.approx(0.813, abs=0.0005)


def test_flow_time_cost_is_the_waiting_of_every_pallet_at_the_rate():
    run = run_station_line(_line(), seed=3141)
    created = {
        e.subject: int(e.twinflowsimts)
        for e in run.events
        if e.type == "twinflow.twin.pallet_created"
    }
    stored = {
        e.subject: int(e.twinflowsimts)
        for e in run.events
        if e.type == "twinflow.twin.activity_completed" and e.data["activity"] == "putaway"
    }
    hours = sum(stored[p] - created[p] for p in created) / 1_000 / 3600

    assert flow_time_cost(run, cost_per_pallet_hour=12.0) == pytest.approx(12.0 * hours)

    cut = run_station_line(_line(), seed=3141, horizon_ticks=600_000)
    assert flow_time_cost(cut, cost_per_pallet_hour=12.0) < 12.0 * hours


def test_a_pair_that_drew_different_counts_falls_back_to_the_unpaired_estimator():
    """A horizon cuts the failing arm short, so it finishes fewer pallets and draws fewer values."""
    replicate = station_outage_replicator(
        _line(),
        OUTAGE,
        cost=lambda run: flow_time_cost(run, cost_per_pallet_hour=12.0),
        horizon_ticks=1_500_000,
    )

    estimate = estimate_unplanned_cost(replicate, seeds=SEEDS)

    assert estimate.method == "independent_samples"
    assert "seed 3141" in estimate.reason
    assert "not exact" in estimate.reason


def test_the_paired_interval_is_the_t_interval_of_the_differences():
    costs = {True: [12.0, 15.0, 11.0, 18.0, 14.0, 13.0, 16.0, 12.5, 17.0, 15.5]}
    costs[False] = [value - 4.0 - 0.1 * index for index, value in enumerate(costs[True])]

    def replicate(seed: int, fails: bool) -> Replication:
        return Replication(cost=costs[fails][seed], draws={"s": 1})

    estimate = estimate_unplanned_cost(replicate, seeds=range(10))

    differences = [4.0 + 0.1 * index for index in range(10)]
    mean = sum(differences) / 10
    sd = math.sqrt(sum((d - mean) ** 2 for d in differences) / 9)
    assert estimate.mean == pytest.approx(mean)
    assert estimate.half_width == pytest.approx(student_t_quantile(0.975, 9) * sd / math.sqrt(10))


def test_an_estimate_refuses_too_few_or_repeated_seeds():
    def replicate(seed: int, fails: bool) -> Replication:
        return Replication(cost=1.0)

    with pytest.raises(CmmsError, match="at least"):
        estimate_unplanned_cost(replicate, seeds=range(MIN_REPLICATIONS - 1))
    with pytest.raises(CmmsError, match="twice"):
        estimate_unplanned_cost(replicate, seeds=[1] * MIN_REPLICATIONS)
    with pytest.raises(CmmsError, match="own seeds"):
        estimate_unplanned_cost(replicate, seeds=range(10), use_common_random_numbers=False)
    with pytest.raises(CmmsError, match="shares no seed"):
        estimate_unplanned_cost(
            replicate,
            seeds=range(10),
            use_common_random_numbers=False,
            independent_seeds=range(5, 15),
        )


def test_the_priority_is_the_weighted_sum_and_keeps_every_term():
    """RPN 240, a slope of 150 a day against a scale of 50, safety 0.5, criticality 1."""
    terms = priority_score(
        rpn=240,
        deferral_cost_slope_per_day=150.0,
        safety_multiplier=0.5,
        asset_criticality=1.0,
        weights=WEIGHTS,
        deferral_slope_scale=50.0,
    )

    assert terms.rpn_term == pytest.approx(0.4 * 0.24)
    assert terms.deferral_term == pytest.approx(0.3 * 0.75)
    assert terms.safety_term == pytest.approx(0.2 * 0.5)
    assert terms.criticality_term == pytest.approx(0.1)
    assert terms.score == pytest.approx(0.096 + 0.225 + 0.1 + 0.1)


def test_a_slope_at_or_below_zero_adds_nothing():
    terms = priority_score(
        rpn=240,
        deferral_cost_slope_per_day=-20.0,
        safety_multiplier=0.0,
        asset_criticality=0.0,
        weights=WEIGHTS,
        deferral_slope_scale=50.0,
    )

    assert terms.deferral_term == 0.0
    assert terms.score == pytest.approx(0.096)


def test_weights_and_ratings_out_of_range_are_refused():
    with pytest.raises(ValidationError, match="sum to 1"):
        PriorityWeights(w_rpn=0.5, w_deferral=0.3, w_safety=0.2, w_criticality=0.1)
    with pytest.raises(ValidationError):
        PriorityWeights(w_rpn=1.2, w_deferral=-0.2, w_safety=0.0, w_criticality=0.0)
    common = {"weights": WEIGHTS, "deferral_slope_scale": 50.0, "deferral_cost_slope_per_day": 1.0}
    with pytest.raises(CmmsError, match="risk priority"):
        priority_score(rpn=1001, safety_multiplier=0.1, asset_criticality=0.1, **common)
    with pytest.raises(CmmsError, match="safety_multiplier"):
        priority_score(rpn=10, safety_multiplier=1.5, asset_criticality=0.1, **common)


def _priority(rpn: int):
    return priority_score(
        rpn=rpn,
        deferral_cost_slope_per_day=0.0,
        safety_multiplier=0.0,
        asset_criticality=0.0,
        weights=WEIGHTS,
        deferral_slope_scale=50.0,
    )


def _create(queue: MaintenanceQueue, asset: str, rpn: int, at: float = 0.0):
    return queue.create(
        asset_id=asset,
        wo_type="predictive",
        source_finding_id=f"finding-{asset}-{int(at)}",
        created_at=at,
        priority=_priority(rpn),
        rpn=rpn,
        predicted_failure_window=(at + 86_400.0, at + 5 * 86_400.0),
        estimated_duration_s=3600.0,
        required_skills=["mechanic", "electrician"],
        required_parts=["bearing-6204"],
    )


def test_the_queue_ranks_by_priority_then_by_id():
    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)
    low = _create(queue, "form-01", 120)
    high = _create(queue, "conveyor-02", 480)
    tie = _create(queue, "form-03", 120)

    assert [order.wo_id for order in queue.ranked()] == [high.wo_id, low.wo_id, tie.wo_id]
    assert (low.wo_id, high.wo_id, tie.wo_id) == ("wo-000001", "wo-000002", "wo-000003")
    assert high.required_skills == ("electrician", "mechanic")
    assert high.priority_score == high.priority_terms.score


def test_the_created_record_carries_the_fields_the_design_lists():
    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)

    payload = _create(queue, "form-01", 240).model_dump()

    assert payload["subject"] == "cmms.work_order.created"
    for field in (
        "wo_id",
        "asset_id",
        "wo_type",
        "source_finding_id",
        "priority_score",
        "rpn",
        "predicted_failure_window",
        "required_skills",
        "required_parts",
        "estimated_duration_s",
    ):
        assert field in payload


def test_completing_an_order_closes_its_finding_and_updates_the_two_means():
    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)
    first = _create(queue, "form-01", 240)
    queue.schedule(
        first.wo_id,
        window_start=1000.0,
        window_end=6000.0,
        production_impact_units=40,
        approved_by="planner",
    )

    done = queue.complete(
        first.wo_id, completed_at=5000.0, actual_duration_s=3000.0, parts_used=["bearing-6204"]
    )

    assert done.findings_closed == ("finding-form-01-0",)
    assert done.mttr_after_s == 3000.0
    assert done.mtbf_after_s is None
    assert queue.ranked() == ()
    booked = queue.scheduled(first.wo_id)
    assert booked is not None
    assert booked.production_impact_units == 40

    second = _create(queue, "form-01", 240, at=30 * 86_400.0)
    again = queue.complete(
        second.wo_id, completed_at=30 * 86_400.0 + 5000.0, actual_duration_s=5000.0
    )

    assert again.mttr_after_s == 4000.0
    assert again.mtbf_after_s == 30 * 86_400.0
    assert not second.repeat_failure


def test_a_new_order_soon_after_a_repair_is_marked_a_repeat_failure():
    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)
    first = _create(queue, "form-01", 240)
    queue.complete(first.wo_id, completed_at=5000.0, actual_duration_s=3000.0)

    soon = _create(queue, "form-01", 240, at=5000.0 + 2 * 86_400.0)
    elsewhere = _create(queue, "form-02", 240, at=5000.0 + 2 * 86_400.0)

    assert soon.repeat_failure
    assert not elsewhere.repeat_failure


def test_the_queue_refuses_what_it_cannot_do():
    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)
    order = _create(queue, "form-01", 240)

    with pytest.raises(CmmsError, match="no work order"):
        queue.complete("wo-000099", completed_at=1.0, actual_duration_s=1.0)
    with pytest.raises(CmmsError, match="shorter"):
        queue.schedule(
            order.wo_id,
            window_start=0.0,
            window_end=600.0,
            production_impact_units=0,
            approved_by="planner",
        )
    queue.complete(order.wo_id, completed_at=5000.0, actual_duration_s=3000.0)
    with pytest.raises(CmmsError, match="completed"):
        queue.complete(order.wo_id, completed_at=6000.0, actual_duration_s=3000.0)
    with pytest.raises(CmmsError):
        MaintenanceQueue(repeat_failure_window_s=0.0)


def test_the_loop_from_a_prediction_to_a_ranked_order_with_its_curve():
    """A prediction interval of day 11.6 to 37.06, a 30 minute outage, and thirty paired runs."""
    replicate = station_outage_replicator(
        _line(), OUTAGE, cost=lambda run: flow_time_cost(run, cost_per_pallet_hour=12.0)
    )
    unplanned = estimate_unplanned_cost(replicate, seeds=SEEDS)
    failure_time = LognormalFailureTime.from_interval(11.6, 37.06)

    def planned(day: int) -> float:
        return 0.2 * unplanned.mean if day in (6, 7) else 0.6 * unplanned.mean

    curve = deferral_cost_curve("wo-000001", failure_time, unplanned, planned, horizon_days=30)

    assert curve.recommended_window == 6
    assert curve.point(6).p_failure < 0.025
    assert curve.method == "paired_crn_twin_runs"

    queue = MaintenanceQueue(repeat_failure_window_s=7 * 86_400.0)
    order = queue.create(
        asset_id="form-01",
        wo_type="predictive",
        source_finding_id="pdm-form-01-0001",
        created_at=0.0,
        priority=priority_score(
            rpn=240,
            deferral_cost_slope_per_day=curve.slope_per_day,
            safety_multiplier=0.0,
            asset_criticality=0.8,
            weights=WEIGHTS,
            deferral_slope_scale=unplanned.mean,
        ),
        rpn=240,
        predicted_failure_window=(11.6 * 86_400.0, 37.06 * 86_400.0),
        estimated_duration_s=1800.0,
    )

    assert queue.ranked() == (order,)
    assert order.priority_terms.rpn_term == pytest.approx(0.096)
    assert order.priority_terms.criticality_term == pytest.approx(0.08)
