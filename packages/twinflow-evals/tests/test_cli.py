"""The command line, and above all its refusal to produce numbers from nothing."""

from __future__ import annotations

import json
import sys
import types

import pytest

from twinflow.evals import Suite
from twinflow.evals.cli import ANSWERER_ENV, EXIT_NO_ANSWERER, main


def _outputs(tmp_path):
    return [
        "--out",
        str(tmp_path / "latest.json"),
        "--records-out",
        str(tmp_path / "records.jsonl"),
        "--policy-out",
        str(tmp_path / "policy.json"),
    ]


def test_run_with_no_answerer_exits_nonzero_and_writes_nothing(
    repo_root, tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv(ANSWERER_ENV, raising=False)
    code = main(["--root", str(repo_root), "run", *_outputs(tmp_path)])
    assert code == EXIT_NO_ANSWERER
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert "no answerer configured" in err
    assert "Nothing was written" in err


def test_run_with_no_answerer_does_not_touch_the_published_file(repo_root, monkeypatch):
    monkeypatch.delenv(ANSWERER_ENV, raising=False)
    latest = repo_root / "docs" / "eval" / "latest.json"
    before = latest.read_bytes() if latest.exists() else None
    assert main(["--root", str(repo_root), "run"]) == EXIT_NO_ANSWERER
    after = latest.read_bytes() if latest.exists() else None
    assert before == after


def test_a_live_run_needs_an_answerer_even_with_a_cassette_named(repo_root, tmp_path, monkeypatch):
    monkeypatch.delenv(ANSWERER_ENV, raising=False)
    code = main(
        [
            "--root",
            str(repo_root),
            "run",
            "--transport",
            "live",
            "--cassette",
            str(tmp_path / "c.jsonl"),
            *_outputs(tmp_path),
        ]
    )
    assert code == EXIT_NO_ANSWERER


def test_a_malformed_answerer_name_is_refused(repo_root, tmp_path):
    code = main(["--root", str(repo_root), "run", "--answerer", "nocolon", *_outputs(tmp_path)])
    assert code == EXIT_NO_ANSWERER


def test_a_named_answerer_runs_the_fast_subset_end_to_end(repo_root, tmp_path, monkeypatch, oracle):
    """The test-only oracle, registered as a module for the duration of this test."""
    suite = Suite.load(repo_root / "configs" / "evals" / "core.cases.json")
    module = types.ModuleType("evals_cli_test_oracle")
    setattr(module, "make", lambda: oracle(suite.cases))  # noqa: B010
    monkeypatch.setitem(sys.modules, module.__name__, module)
    cassette = tmp_path / "cassette.jsonl"
    code = main(
        [
            "--root",
            str(repo_root),
            "run",
            "--answerer",
            f"{module.__name__}:make",
            "--transport",
            "record",
            "--cassette",
            str(cassette),
            "--fast",
            "--commit",
            "0" * 40,
            *_outputs(tmp_path),
        ]
    )
    assert code == 0
    document = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert document["event"] == "eval.run.completed"
    assert document["n_cases"] == 40
    assert document["transport_mode"] == "record"
    assert document["awaiting"][0]["case_class"] == "causal"

    replay = main(
        [
            "--root",
            str(repo_root),
            "run",
            "--cassette",
            str(cassette),
            "--fast",
            *_outputs(tmp_path),
        ]
    )
    assert replay == 0
    again = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert again["transport_mode"] == "replay"
    assert again["metrics"]["agent_eval_accuracy"] == document["metrics"]["agent_eval_accuracy"]


@pytest.mark.slow
def test_generate_check_passes_on_the_committed_file(repo_root):
    """The committed case file, checked the way a contributor checks it."""
    assert main(["--root", str(repo_root), "generate", "--check"]) == 0
