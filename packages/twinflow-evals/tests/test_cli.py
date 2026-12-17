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


class _StopsPartway:
    """An answerer that counts its questions and can fail after some of them,
    the way a laptop that slept ends a long record run."""

    def __init__(self, inner, stop_after: int | None = None) -> None:  # noqa: ANN001
        self.inner = inner
        self.stop_after = stop_after
        self.asked = 0

    def answer(self, question):  # noqa: ANN001, ANN201
        if self.stop_after is not None and self.asked >= self.stop_after:
            raise RuntimeError("the model stopped answering")
        self.asked += 1
        return self.inner.answer(question)


def _record(repo_root, tmp_path, monkeypatch, answerer, *extra: str) -> int:  # noqa: ANN001
    module = types.ModuleType("evals_cli_test_resume")
    setattr(module, "make", lambda: answerer)  # noqa: B010
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return main(
        [
            "--root",
            str(repo_root),
            "run",
            "--answerer",
            f"{module.__name__}:make",
            "--transport",
            "record",
            "--cassette",
            str(tmp_path / "cassette.jsonl"),
            "--model-id",
            "oracle-for-tests",
            "--fast",
            *extra,
            *_outputs(tmp_path),
        ]
    )


def test_a_record_run_that_stopped_is_picked_up_where_it_left_off(
    repo_root, tmp_path, monkeypatch, oracle, capsys
):
    """A full record run takes hours on a laptop. Each answer is on disk as it
    arrives, and a second run asks only the questions the first did not reach."""
    suite = Suite.load(repo_root / "configs" / "evals" / "core.cases.json")
    commit = ("--commit", "a" * 40)
    stopped = _StopsPartway(oracle(suite.cases), stop_after=15)
    with pytest.raises(RuntimeError, match="stopped answering"):
        _record(repo_root, tmp_path, monkeypatch, stopped, *commit)
    cassette = tmp_path / "cassette.jsonl"
    left = cassette.read_text(encoding="utf-8").splitlines()
    assert len(left) == 1 + 15
    assert json.loads(left[0])["commit"] == "a" * 40
    assert not (tmp_path / "latest.json").exists()

    # A line the stopped run was halfway through writing is dropped and asked again.
    with cassette.open("a", encoding="utf-8", newline="\n") as file:
        file.write('{"key": "core.light.27010001.cut-off:00", "answ')
    resumed = _StopsPartway(oracle(suite.cases))
    assert _record(repo_root, tmp_path, monkeypatch, resumed, *commit, "--resume") == 0
    assert resumed.asked == 40 - 15
    assert "asked 25 and kept 15 from the earlier recording" in capsys.readouterr().out
    assert len(cassette.read_text(encoding="utf-8").splitlines()) == 1 + 40

    whole = _StopsPartway(oracle(suite.cases))
    assert _record(repo_root, tmp_path, monkeypatch, whole, *commit) == 0
    assert whole.asked == 40
    assert json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))["n_cases"] == 40


def test_a_recording_from_other_code_is_not_resumed(
    repo_root, tmp_path, monkeypatch, oracle, capsys
):
    suite = Suite.load(repo_root / "configs" / "evals" / "core.cases.json")
    stopped = _StopsPartway(oracle(suite.cases), stop_after=3)
    with pytest.raises(RuntimeError):
        _record(repo_root, tmp_path, monkeypatch, stopped, "--commit", "a" * 40)
    before = (tmp_path / "cassette.jsonl").read_bytes()

    later = _StopsPartway(oracle(suite.cases))
    code = _record(repo_root, tmp_path, monkeypatch, later, "--commit", "b" * 40, "--resume")
    assert code == EXIT_NO_ANSWERER
    assert later.asked == 0
    assert "recorded with another commit" in capsys.readouterr().err
    assert (tmp_path / "cassette.jsonl").read_bytes() == before


def test_a_cassette_with_a_broken_line_in_the_middle_is_refused(tmp_path):
    from twinflow.evals import Cassette

    path = tmp_path / "cassette.jsonl"
    header = '{"cassette": 1, "model_id": null, "recorded_on": "2026-12-17", "suite_version": "1"}'
    path.write_text(header + "\n" + '{"key": "cut' + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2 is not JSON"):
        Cassette.load(path)
    assert Cassette.load(path, partial=True).answers == {}

    path.write_text(header + "\n" + "not json" + "\n" + header + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2 is not JSON"):
        Cassette.load(path, partial=True)
