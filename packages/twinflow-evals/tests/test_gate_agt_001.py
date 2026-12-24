"""Gate VAL-GATE-AGT-001, and the proof that it can fail.

The suite runs here as a replay of the published cassette, which needs no
model. The gate passes when that replay reproduces the published run, the run
is the full suite, and accuracy on the questions the fitted policy answers is
at least the suite's target. The release workflow appends the eval figures to
the notes of every tag, and the last tests hold it to that.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from twinflow.evals import gate_problems as exported_gate_problems
from twinflow.evals.cli import EXIT_NO_RUN, LATEST, SPEC, main
from twinflow.evals.gate import GATE_KEYS, gate_problems, release_notes
from twinflow.evals.generate import SuiteSpec

CASSETTE = Path("docs/eval/cassettes/local-llama3.1.jsonl")
RELEASE_WORKFLOW = Path(".github/workflows/release.yml")
ABOVE = "conditional_accuracy_above_threshold"


def _document(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def target(repo_root: Path) -> float:
    return SuiteSpec.load(repo_root / SPEC).target_conditional_accuracy


@pytest.fixture(scope="module")
def published(repo_root: Path) -> dict[str, Any]:
    return _document(repo_root / LATEST)


@pytest.fixture(scope="module")
def replayed(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("replay")
    code = main(
        [
            "--root",
            str(repo_root),
            "run",
            "--cassette",
            str(repo_root / CASSETTE),
            "--out",
            str(out / "latest.json"),
            "--records-out",
            str(out / "records.jsonl"),
            "--policy-out",
            "",
        ]
    )
    assert code == 0
    return _document(out / "latest.json")


def test_the_published_run_passes_the_gate(published, replayed, target) -> None:
    assert target == 0.98
    assert gate_problems(published, replayed, target=target) == []
    assert exported_gate_problems is gate_problems


def test_a_replay_of_the_cassette_reproduces_the_published_run(published, replayed) -> None:
    assert replayed["transport_mode"] == "replay"
    assert published["transport_mode"] == "record"
    assert published["selection"] == "full"
    for key in GATE_KEYS:
        assert replayed[key] == published[key], key


def test_accuracy_above_the_abstention_threshold_reaches_the_target(replayed, target) -> None:
    rate = replayed["metrics"][ABOVE]

    assert rate["denominator"] > 0
    assert rate["value"] == rate["numerator"] / rate["denominator"]
    assert rate["value"] >= target


def _changed(document: dict[str, Any], **metric: Any) -> dict[str, Any]:
    doctored = copy.deepcopy(document)
    doctored["metrics"][ABOVE] = {**doctored["metrics"][ABOVE], **metric}
    return doctored


def test_the_gate_fails_on_accuracy_below_the_target(published, target) -> None:
    low = _changed(published, value=0.975, numerator=234, denominator=240)

    problems = gate_problems(low, low, target=target)

    assert problems == [
        "accuracy above the abstention threshold is 0.975 (234 of 240), below the 0.98 the "
        "gate asks for"
    ]


def test_the_gate_fails_on_a_policy_that_answers_nothing(published, target) -> None:
    closed = _changed(published, value=None, numerator=0, denominator=0)

    problems = gate_problems(closed, closed, target=target)

    assert len(problems) == 1
    assert "answers no question of the test split" in problems[0]


def test_the_gate_fails_when_the_replay_scores_differently(published, replayed, target) -> None:
    stale = copy.deepcopy(published)
    stale["metrics"]["agent_eval_accuracy"]["numerator"] -= 1

    problems = gate_problems(stale, replayed, target=target)

    assert problems == ["the published run and a replay of its cassette differ in `metrics`"]


def test_the_gate_fails_on_a_run_of_the_fast_subset(published, target) -> None:
    fast = {**published, "selection": "fast"}

    problems = gate_problems(fast, fast, target=target)

    assert problems == [
        "the published run is the 'fast' selection, and the gate reads the full suite"
    ]


def test_the_release_notes_carry_accuracy_and_the_abstention_rate(published) -> None:
    notes = release_notes(published)
    metrics = published["metrics"]

    for name, label in (
        ("agent_eval_accuracy", "Eval-suite accuracy"),
        ("calibrated_abstention_rate", "Abstention under the calibrated policy"),
        (ABOVE, "Accuracy on the questions the policy answers"),
    ):
        rate = metrics[name]
        assert (
            f"- {label} is {round(rate['value'], 4)!r}, which is {rate['numerator']} of "
            f"{rate['denominator']}."
        ) in notes
    assert notes.startswith(
        f"The agent eval suite `core` {published['suite_version']}, full selection: "
        f"{published['n_cases']} questions answered by `local:llama3.1` at commit "
        f"`{published['commit'][:7]}`.\n\n"
    )
    assert notes.endswith(".\n")


def test_a_rate_with_nothing_in_its_denominator_is_not_printed_as_a_number(published) -> None:
    closed = _changed(published, value=None, numerator=0, denominator=0)

    notes = release_notes(closed)

    assert (
        "- Accuracy on the questions the policy answers is not measured: no answer counts "
        "toward it."
    ) in notes
    assert "None" not in notes


def test_the_notes_command_prints_the_notes_of_the_published_run(
    repo_root, published, capsys
) -> None:
    assert main(["--root", str(repo_root), "notes"]) == 0

    assert capsys.readouterr().out == release_notes(published)


def test_the_notes_command_refuses_a_missing_run_document(repo_root, tmp_path, capsys) -> None:
    code = main(["--root", str(repo_root), "notes", "--latest", str(tmp_path / "absent.json")])

    captured = capsys.readouterr()
    assert code == EXIT_NO_RUN
    assert captured.out == ""
    assert "no run document at" in captured.err


def test_the_release_workflow_appends_the_eval_notes_to_the_release_notes(repo_root) -> None:
    lines = (repo_root / RELEASE_WORKFLOW).read_text(encoding="utf-8").splitlines()
    appends = [i for i, line in enumerate(lines) if "uv run twinflow-evals notes" in line]
    creates = [i for i, line in enumerate(lines) if "gh release create" in line]
    builds = [i for i, line in enumerate(lines) if "CHANGELOG.md > release-notes.md" in line]

    assert len(appends) == len(creates) == len(builds) == 1
    assert ">> release-notes.md" in lines[appends[0]]
    assert builds[0] < appends[0] < creates[0]
