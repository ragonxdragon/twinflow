"""The E1 replay measurements: a record from the real source, or a refusal."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "measure_replay.py"


@pytest.fixture(scope="module")
def measure():
    spec = importlib.util.spec_from_file_location("measure_replay", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def observation(tmp_path: Path, **changes) -> Path:
    seen = {
        "url": "https://ragonxdragon.github.io/twinflow/replay/",
        "cpu_throttling_rate": 4,
        "samples_seconds": [1.0, 1.2, 1.1, 1.4, 1.0, 1.3, 1.2, 1.1, 1.0, 1.5],
        "run_id": "fixture-run",
        "seed": 7,
        "log_hash": "00",
        "commit": "abc",
        "ci_run_url": "https://github.com/ragonxdragon/twinflow/actions/runs/1",
    }
    seen.update(changes)
    path = tmp_path / "first-frame.json"
    path.write_text(json.dumps(seen), encoding="utf-8")
    return path


def test_a_deployed_observation_becomes_a_median_with_its_run(measure, tmp_path: Path):
    record = measure.first_frame(observation(tmp_path))

    assert record["value"] == 1.15
    assert record["unit"] == "second"
    assert {"seed", "run_id", "tool", "commit"} <= set(record)
    assert (measure.REPO_ROOT / record["tool"]).is_file()


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://127.0.0.1:8000/replay/"},
        {"cpu_throttling_rate": 1},
        {"samples_seconds": [1.0, 1.1]},
        {"commit": None},
    ],
    ids=["local server", "unthrottled", "too few loads", "no commit"],
)
def test_an_observation_that_is_not_the_gate_measurement_is_refused(
    measure, tmp_path: Path, changes
):
    with pytest.raises(SystemExit) as raised:
        measure.first_frame(observation(tmp_path, **changes))
    assert raised.value.code == 2


def test_parity_refuses_while_no_governed_metric_has_an_expression(measure, monkeypatch):
    monkeypatch.setattr(measure, "_built_manifest", lambda: ({}, ["manifest.json"]))
    with pytest.raises(measure.Unmeasurable) as raised:
        measure.query_parity()
    assert any("expression" in item for item in raised.value.missing)


def test_grounding_refuses_a_bundle_with_no_transcript(measure, monkeypatch):
    manifest = {"counts": {"agent_turns": 0}}
    monkeypatch.setattr(measure, "clean_commit", lambda: "abc")
    monkeypatch.setattr(measure, "_built_transcript", lambda: (manifest, None))
    with pytest.raises(measure.Unmeasurable) as raised:
        measure.grounding()
    assert any("no agent turn" in item for item in raised.value.missing)
    assert any("cassette" in item for item in raised.value.missing)


def cite(text: str, ids: tuple[str, ...] = (), allowance: str | None = None) -> dict:
    return {
        "text": text,
        "kind": "quantity",
        "value": None,
        "unit": None,
        "result_ids": list(ids),
        "allowance": allowance,
    }


def turn(text: str | None, numbers: list[dict], *, calls=("r1",), detail: str | None = None):
    return {
        "id": "t1",
        "status": "answered" if text else "abstained",
        "text": text,
        "abstain_detail": detail,
        "numbers": numbers,
        "tool_calls": [{"tool": "get_findings", "result_id": rid} for rid in calls],
        "model": "local:fixture",
    }


def test_a_numeral_cited_to_a_result_a_tool_call_returned_is_logged(measure):
    counted = measure.count_ungrounded(
        [turn("The run raised 42 findings. It rose.", [cite("42", ("r1",))])]
    )

    assert counted["sentences"] == 2
    assert counted["numeric_sentences"] == 1
    assert counted["numerals_with_logged_result_id"] == 1
    assert counted["ungrounded_sentences"] == 0
    assert counted["ungrounded_numerals"] == []


@pytest.mark.parametrize(
    "numbers",
    [
        [],
        [cite("42")],
        [cite("42", ("r9",))],
        [cite("42", ("r1", "r9"))],
        [cite("41", ("r1",))],
    ],
    ids=[
        "no citation",
        "no id and no allowance",
        "an id no call returned",
        "one id of two unlogged",
        "a citation of other text",
    ],
)
def test_a_numeral_with_no_logged_result_id_makes_its_sentence_ungrounded(measure, numbers):
    counted = measure.count_ungrounded([turn("The run raised 42 findings.", numbers)])

    assert counted["ungrounded_sentences"] == 1
    assert counted["numerals_ungrounded"] == 1
    assert counted["ungrounded_numerals"] == [{"turn": "t1", "text": "42"}]


def test_a_failed_tool_call_logs_no_result(measure):
    counted = measure.count_ungrounded(
        [turn("The run raised 42 findings.", [cite("42", ("r1",))], calls=(None,))]
    )

    assert counted["ungrounded_sentences"] == 1


def test_the_count_is_of_sentences_and_not_of_numerals(measure):
    counted = measure.count_ungrounded(
        [
            turn(
                "It moved 42 pallets and 7 totes. Then 9 more.",
                [cite("42", ("r1",)), cite("7"), cite("9")],
            ),
            turn("Station 1 held 5 and 6.", [cite("1"), cite("5"), cite("6")]),
        ]
    )

    assert counted["numerals"] == 6
    assert counted["numerals_ungrounded"] == 5
    assert counted["numeric_sentences"] == 3
    assert counted["ungrounded_sentences"] == 3
    assert [row["ungrounded_sentences"] for row in counted["per_turn"]] == [2, 1]


def test_an_allowance_is_counted_apart_and_not_in_the_value(measure):
    counted = measure.count_ungrounded(
        [
            turn(
                "It moved 42 pallets and 7 totes. Then 9 more.",
                [cite("42", ("r1",)), cite("7", allowance="allow_question_echo"), cite("9")],
            )
        ]
    )

    assert counted["numerals_admitted_by_allowance"] == 1
    assert counted["sentences_resting_on_an_allowance"] == 1
    assert counted["ungrounded_sentences"] == 1


def test_an_abstained_turn_adds_no_sentence_and_its_detail_is_counted_apart(measure):
    detail = "the answer states '12', which match no logged result"
    counted = measure.count_ungrounded([turn(None, [], detail=detail)])

    assert counted["abstained_turns"] == 1 and counted["answered_turns"] == 0
    assert counted["sentences"] == 0 and counted["ungrounded_sentences"] == 0
    assert counted["abstain_detail_numerals"] == 1


def test_a_citation_of_a_numeral_the_text_does_not_hold_is_reported(measure):
    counted = measure.count_ungrounded(
        [turn("The run raised 42 findings.", [cite("42", ("r1",)), cite("8", ("r1",))])]
    )

    assert counted["citations_with_no_numeral"] == 1
    assert counted["ungrounded_sentences"] == 0


def test_a_grounding_record_carries_the_run_and_the_counts(measure, monkeypatch):
    manifest = {
        "counts": {"agent_turns": 1},
        "run": {"seed": 7, "run_id": "fixture-run", "log_hash": "00", "profile": "p.yaml"},
        "cassette": {"sha256": "aa"},
        "transcript": {"sha256": "bb"},
    }
    published = {"turns": [turn("It moved 42 pallets. Then 9 more.", [cite("42", ("r1",))])]}
    monkeypatch.setattr(measure, "clean_commit", lambda: "abc")
    monkeypatch.setattr(measure, "_built_transcript", lambda: (manifest, published))

    record = measure.grounding()

    assert record["metric"] == "replay_ungrounded_numeric_sentences"
    assert (record["value"], record["unit"]) == (1, "sentence")
    assert "ungrounded_sentences" not in record
    assert record["numeric_sentences"] == 2 and record["turns"] == 1
    assert {"seed", "run_id", "tool", "commit", "method"} <= set(record)
    assert record["models"] == ["local:fixture"]
    assert (measure.REPO_ROOT / record["tool"]).is_file()


@pytest.mark.slow
def test_the_committed_grounding_record_is_what_the_built_bundle_counts(measure, monkeypatch):
    path = measure.ARTIFACT_DIR / "replay_ungrounded_numeric_sentences.json"
    committed = json.loads(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(measure, "clean_commit", lambda: committed["commit"])

    fresh = measure.grounding()

    stale = "the transcript changed; run `just measure-replay grounding` from a clean commit"
    assert fresh["transcript_sha256"] == committed["transcript_sha256"], stale
    assert fresh == committed, stale
    # docs/prd/e1-hosted-replay-demo.md section 5 prints these figures.
    assert committed["value"] == 0
    assert (committed["turns"], committed["sentences"]) == (4, 7)
    assert (committed["numeric_sentences"], committed["numerals"]) == (5, 9)
    assert committed["numerals_with_logged_result_id"] == 9
    assert committed["numerals_admitted_by_allowance"] == 0
