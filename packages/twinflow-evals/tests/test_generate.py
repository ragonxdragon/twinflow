"""The case generator: truth from the twin, at fixed seeds, every time the same.

Determinism is checked two ways. A narrowed generation run twice renders to the
same bytes, which is fast. The committed case file equals a fresh full
generation, which is what keeps a change to the twin from silently moving the
truth the suite scores against.
"""

from __future__ import annotations

import pytest

from twinflow.evals import (
    AbstainTruth,
    CaseClass,
    RankingTruth,
    ScalarTruth,
    SetTruth,
    Split,
    generate_suite,
    line_for,
)
from twinflow.evals.generate import _load_profile
from twinflow.twin import run_station_line, window_metrics


def test_a_generation_is_a_pure_function_of_the_spec(spec, repo_root, small_suite):
    again = generate_suite(
        spec, repo_root, variants=("light", "overloaded"), seeds=(spec.seeds[0],)
    )
    assert again.dumps() == small_suite.dumps()


def test_a_different_seed_moves_the_truth(spec, repo_root, small_suite):
    other = generate_suite(spec, repo_root, variants=("overloaded",), seeds=(spec.seeds[1],))
    first = {
        c.case_id.split(".", 3)[3]: c.ground_truth
        for c in small_suite.cases
        if ".overloaded." in c.case_id
    }
    second = {c.case_id.split(".", 3)[3]: c.ground_truth for c in other.cases}
    assert first["mean-flow-time"] != second["mean-flow-time"]


@pytest.mark.slow
def test_the_committed_case_file_matches_a_fresh_generation(spec, repo_root):
    """Regenerate with: uv run twinflow-evals generate"""
    committed = (repo_root / "configs" / "evals" / "core.cases.json").read_text(encoding="utf-8")
    assert generate_suite(spec, repo_root).dumps() == committed


def test_every_class_with_a_truth_source_has_cases_and_causal_awaits(committed_suite):
    counts = committed_suite.manifest.counts
    for name in CaseClass:
        if name is CaseClass.CAUSAL:
            assert counts[name.value] == 0
        else:
            assert counts[name.value] > 0, name
    awaiting = {a.case_class for a in committed_suite.manifest.awaiting}
    assert awaiting == {CaseClass.CAUSAL}


def test_the_manifest_counts_match_the_cases(committed_suite):
    tally: dict[str, int] = {}
    for case in committed_suite.cases:
        tally[case.case_class.value] = tally.get(case.case_class.value, 0) + 1
    assert {k: v for k, v in committed_suite.manifest.counts.items() if v} == tally
    assert sum(committed_suite.manifest.split_counts.values()) == len(committed_suite.cases)


def test_the_calibration_split_can_reach_the_target_at_all(committed_suite):
    """Below this support no threshold clears 0.98, whatever the answerer does."""
    manifest = committed_suite.manifest
    assert manifest.min_answered_for_target == 189
    assert manifest.calibration_answerable >= manifest.min_answered_for_target


def test_case_ids_are_unique_and_both_splits_are_used(committed_suite):
    ids = [c.case_id for c in committed_suite.cases]
    assert len(ids) == len(set(ids))
    assert {c.split for c in committed_suite.cases} == {Split.CALIBRATION, Split.TEST}


def test_every_case_carries_provenance_and_abstain_cases_say_what_was_withheld(committed_suite):
    for case in committed_suite.cases:
        assert case.provenance
        assert case.run.facility_profile == "profiles/micro_fulfillment.yaml"
        if case.case_class is CaseClass.ABSTAIN_REQUIRED:
            assert isinstance(case.ground_truth, AbstainTruth)
            assert case.ground_truth.withheld
        else:
            assert not isinstance(case.ground_truth, AbstainTruth)


def test_the_question_never_carries_the_answer_to_a_scalar(committed_suite):
    """A question that quotes its truth tests reading, not the twin. The false
    premise of an adversarial case is a deliberately wrong value, so it may."""
    for case in committed_suite.cases:
        truth = case.ground_truth
        if isinstance(truth, ScalarTruth) and case.family != "false_premise":
            assert f" {truth.value:g} " not in f" {case.question} ", case.case_id


def test_truths_agree_with_a_direct_query_of_the_twin(spec, repo_root, small_suite):
    """Recompute two truths without the generator, straight off the twin API."""
    profile = _load_profile(repo_root, spec.facility_profile)
    variant = next(v for v in spec.variants if v.id == "overloaded")
    seed = spec.seeds[0]
    run = run_station_line(
        line_for(spec, profile, variant),
        seed=seed,
        horizon_ticks=profile.horizon_s * profile.tick_hz,
    )
    metrics = window_metrics(run, upstream=spec.receiving_station, downstream=spec.putaway_station)
    by_slug = {
        c.case_id.split(".", 3)[3]: c.ground_truth
        for c in small_suite.cases
        if ".overloaded." in c.case_id
    }
    units = by_slug["units-put-away"]
    throughput = by_slug["throughput-per-hour"]
    assert isinstance(units, ScalarTruth) and isinstance(throughput, ScalarTruth)
    assert units.value == run.ledger.units_putaway
    assert throughput.value == metrics.throughput_per_hour


def test_the_overloaded_whatif_moves_the_answer(small_suite):
    """The what-if cases exist to ask about a change that matters."""
    by_slug = {
        c.case_id.split(".", 3)[3]: c.ground_truth
        for c in small_suite.cases
        if ".overloaded." in c.case_id
    }
    base = by_slug["throughput-per-hour"]
    added = by_slug["whatif-receiving-plus-one"]
    assert isinstance(base, ScalarTruth) and isinstance(added, ScalarTruth)
    assert added.value > base.value * 1.05


def test_rankings_and_sets_are_well_formed(committed_suite):
    for case in committed_suite.cases:
        truth = case.ground_truth
        if isinstance(truth, RankingTruth):
            assert len(set(truth.order)) == len(truth.order)
        if isinstance(truth, SetTruth):
            assert list(truth.members) == sorted(set(truth.members))
