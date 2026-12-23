"""Antenna placement over evaluations and seeds Hypothesis picks.

test_placement.py holds the search on one seed and one dock chosen by hand.
These hold what the front and the search promise on any set of evaluations and
on any seed. Each property names the observation that fails it, per doctrine
D-12.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    Candidate,
    DockScene,
    Evaluation,
    Orientation,
    PlacementProblem,
    PlacementResult,
    ReadZone,
    Setting,
    Span,
    TagModel,
    TagPose,
    Vec3,
    Weights,
    check_zone,
    pareto_front,
    search,
)

pytestmark = pytest.mark.property

#: Float noise allowed where two numbers are equal on paper.
SLACK = 1e-12

LINE_SPEED_MPS = 2.0
PLACEHOLDER = Setting(
    position_m=Vec3(0.0, 0.0, 1.5),
    boresight=Orientation(azimuth_deg=0.0),
    tx_power_dbm=24.0,
    pallet_speed_mps=LINE_SPEED_MPS,
)

#: Eighths are exact in binary, so a score built from them carries no rounding
#: and a strict order on the measures is a strict order on the score.
eighths = st.integers(min_value=0, max_value=8).map(lambda count: count / 8)
evaluations = st.builds(
    Evaluation, read_rate=eighths, cross_read_rate=eighths, throughput_cost=eighths
)
positive_weights = st.integers(min_value=1, max_value=16).map(lambda count: count / 8)


@st.composite
def candidate_sets(draw) -> tuple[Candidate, ...]:
    drawn = draw(st.lists(evaluations, min_size=1, max_size=12))
    return tuple(
        Candidate(trial=trial, setting=PLACEHOLDER, evaluation=evaluation)
        for trial, evaluation in enumerate(drawn)
    )


def portal(portal_id: str, y_m: float, azimuth_deg: float, power_dbm: float) -> ReadZone:
    return ReadZone(
        portal_id=portal_id,
        antennas=(
            Antenna(
                antenna_id=f"{portal_id}-a1",
                position_m=Vec3(0.0, y_m, 1.5),
                boresight=Orientation(azimuth_deg=azimuth_deg),
                peak_gain_dbi=6.0,
                tx_power_dbm=power_dbm,
                cable_loss_db=1.0,
            ),
        ),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def poses_at(y_m: float) -> tuple[TagPose, ...]:
    return (
        TagPose(
            position_m=Vec3(5.0, y_m + 0.3, 0.4),
            orientation=Orientation(azimuth_deg=90.0, elevation_deg=80.0),
        ),
        TagPose(
            position_m=Vec3(6.0, y_m, 1.6),
            orientation=Orientation(azimuth_deg=0.0, elevation_deg=60.0),
        ),
    )


PROBLEM = PlacementProblem(
    scene=DockScene(zones=(portal("door-a", 0.0, -55.0, 24.0), portal("door-b", 4.5, 0.0, 30.0))),
    portal_id="door-a",
    antenna_id="door-a-a1",
    tag=TagModel(tag_type_id="inlay-a"),
    poses=poses_at(0.0),
    pallet_speed_mps=LINE_SPEED_MPS,
    x_m=Span.fixed(0.0),
    y_m=Span(-0.8, 0.8),
    z_m=Span(0.8, 2.6),
    azimuth_deg=Span(-70.0, 70.0),
    elevation_deg=Span(-30.0, 30.0),
    tx_power_dbm=Span(18.0, 40.0),
    speed_mps=Span(0.8, LINE_SPEED_MPS),
    foreign_poses=tuple(("door-b", pose) for pose in poses_at(4.5)),
)

seeds = st.integers(min_value=0, max_value=2**32 - 1)


def run(seed: int, trial_budget: int) -> PlacementResult:
    rng = generator_for("search.placement.door-a.sampler", base_seed=seed)
    return search(PROBLEM, rng, trial_budget=trial_budget)


# ------------------------------------------------------------- dominance and the front


@given(evaluations, evaluations)
def test_no_evaluation_dominates_itself_and_no_two_dominate_each_other(one, other):
    """Fails when an evaluation beats itself, or when two evaluations each beat the other."""
    assert not one.dominates(one)
    assert not (one.dominates(other) and other.dominates(one))


@given(candidate_sets())
def test_the_front_is_never_empty_and_nothing_on_it_is_beaten(candidates):
    """Fails when a set of candidates has no front, or a front member is dominated."""
    front = pareto_front(candidates)
    assert front
    for member in front:
        assert not any(other.evaluation.dominates(member.evaluation) for other in candidates)


@given(candidate_sets())
def test_every_candidate_off_the_front_is_beaten_by_one_on_it(candidates):
    """Fails when a candidate is left off the front though no front member dominates it."""
    front = pareto_front(candidates)
    for candidate in candidates:
        if candidate not in front:
            assert any(member.evaluation.dominates(candidate.evaluation) for member in front)


@given(candidate_sets())
def test_the_front_keeps_the_order_the_candidates_were_drawn_in(candidates):
    """Fails when the front lists a later trial before an earlier one."""
    trials = [member.trial for member in pareto_front(candidates)]
    assert trials == sorted(trials)


@given(candidate_sets(), positive_weights, positive_weights)
def test_the_best_candidate_under_any_positive_preference_is_on_the_front(
    candidates, cross_read, throughput
):
    """Fails when a preference that prices every measure picks a dominated candidate."""
    result = PlacementResult(candidates=candidates)
    best = result.best(Weights(cross_read=cross_read, throughput=throughput))
    assert best in result.front


@given(candidate_sets(), positive_weights, positive_weights)
def test_a_ranking_holds_every_candidate_once_and_never_scores_upward(
    candidates, cross_read, throughput
):
    """Fails when a ranking drops or repeats a candidate, or lists a better score lower."""
    weights = Weights(cross_read=cross_read, throughput=throughput)
    ranked = PlacementResult(candidates=candidates).ranked(weights)
    assert sorted(candidate.trial for candidate in ranked) == list(range(len(candidates)))
    scores = [weights.score(candidate.evaluation) for candidate in ranked]
    assert scores == sorted(scores, reverse=True)


# --------------------------------------------------------------------- the search


@settings(max_examples=25, deadline=None)
@given(seeds, st.integers(min_value=1, max_value=12))
def test_one_seed_returns_one_result(seed, trial_budget):
    """Fails when two searches on one seed and one budget differ in any candidate."""
    assert run(seed, trial_budget) == run(seed, trial_budget)


@settings(max_examples=25, deadline=None)
@given(seeds, st.integers(min_value=1, max_value=12))
def test_every_sampled_setting_is_in_the_space_and_under_the_ceiling(seed, trial_budget):
    """Fails when a trial lies outside its ranges or sets a power no regulation allows."""
    for candidate in run(seed, trial_budget).candidates[1:]:
        setting = candidate.setting
        assert PROBLEM.y_m.contains(setting.position_m.y)
        assert PROBLEM.z_m.contains(setting.position_m.z)
        assert PROBLEM.azimuth_deg.contains(setting.boresight.azimuth_deg)
        assert PROBLEM.elevation_deg.contains(setting.boresight.elevation_deg)
        assert PROBLEM.speeds.contains(setting.pallet_speed_mps)
        assert setting.tx_power_dbm <= PROBLEM.tx_power_dbm.high
        zone = PROBLEM.applied(setting).zone(PROBLEM.portal_id)
        assert all(verdict.compliant for verdict in check_zone(zone))


@settings(max_examples=25, deadline=None)
@given(seeds, st.integers(min_value=1, max_value=12))
def test_every_measure_of_every_trial_is_a_share(seed, trial_budget):
    """Fails when a read rate, a cross-read rate, or a throughput cost leaves 0 to 1."""
    for candidate in run(seed, trial_budget).candidates:
        evaluation = candidate.evaluation
        for measure in (
            evaluation.read_rate,
            evaluation.cross_read_rate,
            evaluation.throughput_cost,
            evaluation.cross_reads_in,
            evaluation.cross_reads_out,
        ):
            assert -SLACK <= measure <= 1.0 + SLACK
