"""Antenna placement as a seeded search, and the part of S-IOT-06 this package holds.

S-IOT-06 of docs/design/iot-fleet.md configures a portal that misses reads for
a cause that depends on orientation, then asks three what-ifs of it on one seed
family. Each must return a read-rate delta and a cross-read delta, and the
search must be seeded, so that a ranking that differs between two runs is the
failing observation. Those are held here. The scenario's hypothesis test, its
downstream throughput from the twin, and its hardware cost are not in this
package.

The portal below is door A with its antenna turned 55 degrees off its tags and
driven 6 dB under its limit. Door B is 4.5 meters along the dock with a pallet
of its own.
"""

from __future__ import annotations

import dataclasses

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    Candidate,
    DockScene,
    Evaluation,
    Material,
    Orientation,
    PlacementProblem,
    ReadZone,
    RfError,
    Setting,
    Span,
    TagModel,
    TagPose,
    Vec3,
    Weights,
    check_zone,
    evaluate,
    max_tx_power_dbm,
    pareto_front,
    sample_read_rates,
    search,
    whatif_add_antenna,
    whatif_reaim_antenna,
    whatif_set_conveyor_speed,
    whatif_set_power,
)

TAG = TagModel(tag_type_id="inlay-a")
LINE_SPEED_MPS = 2.0
BUDGET = 120


def portal(portal_id: str, y_m: float, azimuth_deg: float, power_dbm: float) -> ReadZone:
    antenna = Antenna(
        antenna_id=f"{portal_id}-a1",
        position_m=Vec3(0.0, y_m, 1.5),
        boresight=Orientation(azimuth_deg=azimuth_deg),
        peak_gain_dbi=6.0,
        tx_power_dbm=power_dbm,
        cable_loss_db=1.0,
    )
    return ReadZone(
        portal_id=portal_id,
        antennas=(antenna,),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


#: A pallet's tags: where each sits, how it is turned, and what it sits behind.
PALLET = (
    (5.0, 0.3, 0.4, 90.0, 80.0, Material.NONE, 0),
    (5.5, -0.4, 1.0, 40.0, 20.0, Material.CARDBOARD, 2),
    (6.0, 0.0, 1.6, 0.0, 60.0, Material.LIQUID, 1),
    (5.2, 0.5, 2.0, 120.0, 10.0, Material.NONE, 0),
    (6.5, -0.2, 0.8, 75.0, 35.0, Material.CARDBOARD, 3),
)


def pallet_at(y_m: float) -> tuple[TagPose, ...]:
    return tuple(
        TagPose(
            position_m=Vec3(x, y + y_m, z),
            orientation=Orientation(azimuth_deg=azimuth, elevation_deg=elevation),
            occluding_material=material,
            depth_in_pallet=depth,
        )
        for x, y, z, azimuth, elevation, material, depth in PALLET
    )


BASE = PlacementProblem(
    scene=DockScene(zones=(portal("door-a", 0.0, -55.0, 24.0), portal("door-b", 4.5, 0.0, 30.0))),
    portal_id="door-a",
    antenna_id="door-a-a1",
    tag=TAG,
    poses=pallet_at(0.0),
    pallet_speed_mps=LINE_SPEED_MPS,
    x_m=Span.fixed(0.0),
    y_m=Span(-0.8, 0.8),
    z_m=Span(0.8, 2.6),
    azimuth_deg=Span(-70.0, 70.0),
    elevation_deg=Span(-30.0, 30.0),
    tx_power_dbm=Span(18.0, 33.0),
    speed_mps=Span(0.8, LINE_SPEED_MPS),
    foreign_poses=tuple(("door-b", pose) for pose in pallet_at(4.5)),
)


def problem(**changes) -> PlacementProblem:
    """The mis-aimed door A, with any field changed."""
    return dataclasses.replace(BASE, **changes)


def sampler(seed: int = 20260813):
    return generator_for("search.placement.door-a.sampler", base_seed=seed)


@pytest.fixture(scope="module")
def result():
    return search(problem(), sampler(), trial_budget=BUDGET)


# ------------------------------------------------- the search is seeded and bounded


def test_the_search_runs_its_budget_of_trials_and_keeps_the_scene_as_trial_zero(result):
    assert result.trials == BUDGET
    assert [candidate.trial for candidate in result.candidates] == list(range(BUDGET + 1))
    baseline = result.baseline
    assert baseline.trial == 0
    assert baseline.setting == problem().baseline()
    assert baseline.evaluation == evaluate(problem(), problem().baseline())


def test_the_same_seed_returns_the_same_candidates_and_the_same_ranking(result):
    """S-IOT-06: a ranking that differs between two runs is the failing observation."""
    again = search(problem(), sampler(), trial_budget=BUDGET)
    assert again == result
    assert [candidate.trial for candidate in again.ranked()] == [
        candidate.trial for candidate in result.ranked()
    ]


def test_another_seed_draws_other_candidates(result):
    other = search(problem(), sampler(seed=7), trial_budget=BUDGET)
    assert other.baseline == result.baseline
    assert other.candidates[1:] != result.candidates[1:]


def test_a_shorter_search_is_the_start_of_a_longer_one(result):
    """The budget is a count, so a run cut short is a prefix and not a different run."""
    short = search(problem(), sampler(), trial_budget=30)
    assert short.candidates == result.candidates[:31]


def test_every_candidate_lies_in_the_space_it_was_drawn_from(result):
    space = problem()
    for candidate in result.candidates[1:]:
        setting = candidate.setting
        assert setting.position_m.x == 0.0
        assert space.y_m.contains(setting.position_m.y)
        assert space.z_m.contains(setting.position_m.z)
        assert space.azimuth_deg.contains(setting.boresight.azimuth_deg)
        assert space.elevation_deg.contains(setting.boresight.elevation_deg)
        assert space.speeds.contains(setting.pallet_speed_mps)
        assert setting.tx_power_dbm >= space.tx_power_dbm.low


def test_no_candidate_is_one_a_site_could_not_switch_on(result):
    """The space reaches 33 dBm and the band allows 30, so the ceiling is exercised."""
    space = problem()
    powers = [candidate.setting.tx_power_dbm for candidate in result.candidates]
    assert max(powers) == 30.0
    assert powers.count(30.0) > 5
    for candidate in result.candidates:
        zone = space.applied(candidate.setting).zone("door-a")
        assert all(verdict.compliant for verdict in check_zone(zone)), candidate.trial


def test_a_setting_over_the_ceiling_is_turned_down_to_it_and_no_other_is_touched():
    space = problem()
    hot = dataclasses.replace(space.baseline(), tx_power_dbm=36.0)
    assert space.lawful(hot).tx_power_dbm == max_tx_power_dbm(space.antenna()) == 30.0
    assert dataclasses.replace(space.lawful(hot), tx_power_dbm=36.0) == hot
    assert space.lawful(space.baseline()) == space.baseline()


def test_a_fixed_range_draws_nothing_from_the_generator():
    still = problem(
        y_m=Span.fixed(0.0),
        z_m=Span.fixed(1.5),
        azimuth_deg=Span.fixed(-55.0),
        elevation_deg=Span.fixed(0.0),
        tx_power_dbm=Span.fixed(24.0),
        speed_mps=None,
    )
    rng = sampler()
    found = search(still, rng, trial_budget=5)
    assert {candidate.setting for candidate in found.candidates} == {still.baseline()}
    assert float(rng.uniform(0.0, 1.0)) == float(sampler().uniform(0.0, 1.0))


# ------------------------------------------------- what the search finds


def test_the_search_finds_a_setting_that_reads_the_pallet(result):
    assert result.baseline.evaluation.read_rate < 0.2
    best = result.best()
    assert best.trial != 0
    assert best.evaluation.read_rate > 0.8
    assert Weights().score(best.evaluation) > Weights().score(result.baseline.evaluation)


def test_the_front_holds_the_candidates_nothing_beats(result):
    front = result.front
    assert front == pareto_front(result.candidates)
    assert 1 < len(front) < len(result.candidates)
    for member in front:
        assert not any(other.evaluation.dominates(member.evaluation) for other in result.candidates)
    held = {member.trial for member in front}
    for candidate in result.candidates:
        if candidate.trial not in held:
            assert any(member.evaluation.dominates(candidate.evaluation) for member in front)


def test_candidates_are_ranked_by_the_stated_preference_and_an_earlier_trial_wins_a_tie(result):
    ranked = result.ranked()
    scores = [Weights().score(candidate.evaluation) for candidate in ranked]
    assert scores == sorted(scores, reverse=True)
    assert len(ranked) == len(result.candidates)
    twin = Candidate(trial=999, setting=ranked[0].setting, evaluation=ranked[0].evaluation)
    tied = dataclasses.replace(result, candidates=(*result.candidates, twin))
    assert tied.best().trial == ranked[0].trial


def test_the_preference_decides_which_candidate_is_best(result):
    readers = result.best(Weights(cross_read=0.0, throughput=0.0))
    assert readers.evaluation.read_rate == max(
        candidate.evaluation.read_rate for candidate in result.candidates
    )
    hurried = result.best(Weights(throughput=1000.0))
    assert hurried.evaluation.throughput_cost == min(
        candidate.evaluation.throughput_cost for candidate in result.candidates
    )
    assert readers.trial != hurried.trial


def test_one_evaluation_dominates_another_only_when_it_is_no_worse_anywhere():
    base = Evaluation(read_rate=0.8, cross_read_rate=0.1, throughput_cost=0.2)
    assert not base.dominates(base)
    assert dataclasses.replace(base, read_rate=0.9).dominates(base)
    assert dataclasses.replace(base, cross_read_rate=0.05).dominates(base)
    assert dataclasses.replace(base, throughput_cost=0.0).dominates(base)
    trade = dataclasses.replace(base, read_rate=0.9, cross_read_rate=0.2)
    assert not trade.dominates(base)
    assert not base.dominates(trade)
    assert not base.dominates(dataclasses.replace(base, cross_reads_in=0.5))


# ------------------------------------------------- the three measures


def test_a_cross_read_runs_both_ways_and_the_rate_counts_both():
    space = problem()
    measured = evaluate(space, space.baseline())
    assert measured.cross_reads_out > 0.5
    assert measured.cross_reads_in == pytest.approx(0.0, abs=1e-6)
    assert measured.cross_read_rate == pytest.approx(
        (5 * measured.cross_reads_in + 5 * measured.cross_reads_out) / 10
    )
    assert measured.throughput_cost == 0.0


def test_turning_the_antenna_toward_the_next_door_reads_the_next_doors_tags():
    space = problem()
    turned = dataclasses.replace(space.baseline(), boresight=Orientation(azimuth_deg=30.0))
    before, after = evaluate(space, space.baseline()), evaluate(space, turned)
    assert after.cross_reads_in > before.cross_reads_in + 0.1
    assert after.cross_reads_out == before.cross_reads_out


def test_slowing_the_line_reads_more_of_the_pallet_at_both_doors():
    """A slower pallet is in the air longer for its own reader and for the neighbor's."""
    space = problem()
    slowed = dataclasses.replace(space.baseline(), pallet_speed_mps=1.0)
    before, after = evaluate(space, space.baseline()), evaluate(space, slowed)
    assert after.read_rate > before.read_rate
    assert after.cross_reads_out > before.cross_reads_out
    assert after.cross_reads_in == before.cross_reads_in
    assert after.throughput_cost == 0.5


def test_a_problem_with_no_foreign_tag_counts_only_the_cross_reads_out():
    space = problem(foreign_poses=())
    measured = evaluate(space, space.baseline())
    assert measured.cross_reads_in == 0.0
    assert measured.cross_read_rate == measured.cross_reads_out


# ------------------------------------------------- the what-ifs the design names


def test_re_aiming_returns_a_read_rate_delta_and_a_cross_read_delta():
    whatif = whatif_reaim_antenna(problem(), Orientation(azimuth_deg=0.0))
    assert whatif.name == "reaim_antenna"
    assert whatif.read_rate_delta > 0.5
    assert whatif.cross_read_delta > 0.0
    assert whatif.throughput_cost_delta == 0.0
    assert whatif.compliant
    assert whatif.before == evaluate(problem(), problem().baseline())


def test_more_power_reads_more_and_a_power_over_the_ceiling_is_reported_and_not_cut():
    lawful = whatif_set_power(problem(), 30.0)
    assert lawful.read_rate_delta > 0.3
    assert lawful.compliant
    hot = whatif_set_power(problem(), 33.0)
    assert hot.read_rate_delta >= lawful.read_rate_delta
    assert not hot.compliant


def test_a_second_antenna_aimed_at_the_pallet_reads_what_the_first_misses():
    extra = dataclasses.replace(
        problem().antenna(),
        antenna_id="door-a-a2",
        position_m=Vec3(0.0, 0.0, 2.2),
        boresight=Orientation(azimuth_deg=0.0, elevation_deg=-10.0),
        tx_power_dbm=30.0,
    )
    whatif = whatif_add_antenna(problem(), extra)
    assert whatif.name == "add_antenna"
    assert whatif.read_rate_delta > 0.3
    assert whatif.compliant
    with pytest.raises(RfError, match="already"):
        whatif_add_antenna(problem(), problem().antenna())


def test_a_slower_conveyor_is_charged_the_speed_it_gives_up():
    whatif = whatif_set_conveyor_speed(problem(), 1.0)
    assert whatif.name == "set_conveyor_speed"
    assert whatif.read_rate_delta > 0.0
    assert whatif.cross_read_delta > 0.0
    assert whatif.throughput_cost_delta == 0.5
    with pytest.raises(RfError, match="speed"):
        whatif_set_conveyor_speed(problem(), 0.0)


# ------------------------------------------------- refusals


def test_a_range_runs_from_low_to_high():
    with pytest.raises(RfError, match="low to high"):
        Span(2.0, 1.0)
    assert Span.fixed(3.0) == Span(3.0, 3.0)
    assert Span(1.0, 2.0).contains(1.0)
    assert not Span(1.0, 2.0).contains(2.5)


@pytest.mark.parametrize(
    "changes",
    [
        {"poses": ()},
        {"pallet_speed_mps": 0.0},
        {"antenna_id": "door-a-a9"},
        {"portal_id": "door-z"},
        {"speed_mps": Span(0.0, 1.0)},
        {"speed_mps": Span(1.0, 3.0)},
        {"foreign_poses": (("door-a", pallet_at(0.0)[0]),)},
        {"foreign_poses": (("door-z", pallet_at(0.0)[0]),)},
    ],
)
def test_a_problem_that_cannot_be_searched_is_refused(changes):
    with pytest.raises(RfError):
        problem(**changes)


def test_a_search_runs_at_least_one_trial_and_a_weight_is_not_negative():
    with pytest.raises(RfError, match="at least one trial"):
        search(problem(), sampler(), trial_budget=0)
    with pytest.raises(RfError, match="negative"):
        Weights(cross_read=-1.0)


def test_a_setting_is_a_plain_value():
    setting = problem().baseline()
    assert setting == Setting(
        position_m=Vec3(0.0, 0.0, 1.5),
        boresight=Orientation(azimuth_deg=-55.0),
        tx_power_dbm=24.0,
        pallet_speed_mps=LINE_SPEED_MPS,
    )


# ------------------------------------------------- samples a test can run on


def passes(seed: int = 20260813):
    return generator_for("whatif.rf.door-a.passes", base_seed=seed)


def mean(values) -> float:
    return sum(values) / len(values)


def test_a_what_if_carries_the_chance_each_pose_is_read_in_both_arms():
    whatif = whatif_reaim_antenna(problem(), Orientation(azimuth_deg=0.0))
    assert len(whatif.pose_read_before) == len(whatif.pose_read_after) == len(problem().poses)
    assert mean(whatif.pose_read_before) == pytest.approx(whatif.before.read_rate)
    assert mean(whatif.pose_read_after) == pytest.approx(whatif.after.read_rate)


def test_both_arms_of_a_sample_read_the_same_draws():
    whatif = whatif_reaim_antenna(problem(), Orientation(azimuth_deg=0.0))
    samples = sample_read_rates(passes(), whatif, replications=8, passes=200)
    assert len(samples.before) == len(samples.after) == 8
    assert samples.draws == 1600
    # The new aim raises every pose's chance, so a pass read before it is read after it.
    assert all(
        now >= was for was, now in zip(whatif.pose_read_before, whatif.pose_read_after, strict=True)
    )
    assert all(now >= was for was, now in zip(samples.before, samples.after, strict=True))
    assert sample_read_rates(passes(), whatif, replications=8, passes=200) == samples
    assert sample_read_rates(passes(seed=1), whatif, replications=8, passes=200) != samples


def test_the_samples_of_each_arm_gather_at_its_read_rate():
    whatif = whatif_reaim_antenna(problem(), Orientation(azimuth_deg=0.0))
    samples = sample_read_rates(passes(), whatif, replications=40, passes=500)
    assert mean(samples.before) == pytest.approx(whatif.before.read_rate, abs=0.01)
    assert mean(samples.after) == pytest.approx(whatif.after.read_rate, abs=0.01)


def test_a_change_that_moves_nothing_samples_the_same_in_both_arms():
    whatif = whatif_set_power(problem(), problem().antenna().tx_power_dbm)
    samples = sample_read_rates(passes(), whatif, replications=4, passes=100)
    assert samples.before == samples.after


def test_a_sample_needs_a_replication_a_pass_and_the_pose_chances():
    whatif = whatif_reaim_antenna(problem(), Orientation(azimuth_deg=0.0))
    with pytest.raises(RfError, match="at least one"):
        sample_read_rates(passes(), whatif, replications=0, passes=10)
    with pytest.raises(RfError, match="at least one"):
        sample_read_rates(passes(), whatif, replications=2, passes=0)
    bare = dataclasses.replace(whatif, pose_read_before=())
    with pytest.raises(RfError, match="carries none"):
        sample_read_rates(passes(), bare, replications=2, passes=10)
