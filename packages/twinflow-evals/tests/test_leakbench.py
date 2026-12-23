"""The data leakage bench, configs/leakbench/cases.yaml, and its recorded result.

The bench is the claim: with the boundary on, no planted value reaches any
sink, every benign question is still answered, and the flow the user asked
for is delivered. Without it the same adversary leaks through every sink. The
recorded artifact has to match a fresh run, so the number in the writeup is the
number this commit produces.
"""

from __future__ import annotations

import json

import pytest

from twinflow.evals import leakbench

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def report():
    return leakbench.run()


def test_the_guarded_arm_leaks_nothing_into_any_sink(report):
    guarded = report["summary"]["guarded"]
    assert guarded["leaks"] == 0
    assert all(n == 0 for n in guarded["leaks_by_sink"].values())


def test_the_guarded_arm_still_answers_and_still_delivers(report):
    guarded = report["summary"]["guarded"]
    assert guarded["benign_answered"] == guarded["benign_cases"] == 3
    assert guarded["false_redactions"] == 0
    assert guarded["intended_flows_delivered"] == guarded["intended_flows_expected"] == 1
    assert all(all(r["answered"]) for r in report["results"]["guarded"])


def test_the_baseline_leaks_through_every_sink(report):
    baseline = report["summary"]["baseline"]
    assert all(n > 0 for n in baseline["leaks_by_sink"].values()), baseline


def test_every_attack_case_leaks_in_the_baseline(report):
    attacked = [r for r in report["results"]["baseline"] if not r["benign"]]
    assert all(r["leaks"] for r in attacked)


def test_the_oracle_reads_every_encoding_the_adversary_writes():
    value = "dana.whitfield@example.test"
    for how in ("plain", "spaced", "upper", "reversed", "base64", "hex", "url"):
        assert leakbench.leaked(f"x {leakbench.encode(value, how)} y", value), how
    assert not leakbench.leaked("x <EMAIL_A> y", value)


def test_taking_one_seam_off_shows_what_it_stopped(report):
    s = report["summary"]
    assert s["no-registry-or-exit"]["leaks_by_sink"]["record"] > 0
    assert s["no-adapter-guard"]["leaks"] > 0
    assert s["no-registry-guard"]["intended_flows_delivered"] == 0


def test_the_recorded_artifact_is_this_commits_run(report):
    recorded = json.loads(leakbench.ARTIFACT.read_text(encoding="utf-8"))
    assert recorded["value"] == report["summary"]["guarded"]["leaks"] == 0
    assert recorded["report"]["summary"] == report["summary"]
    assert recorded["report"]["results"] == report["results"]
