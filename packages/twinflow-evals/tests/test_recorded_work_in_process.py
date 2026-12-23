"""A recorded run answers `get_work_in_process` with the units the truth holds.

The tool reads the run through `RunWorkInProcess`, which asks the twin's
`units_in_system`. The eval truth for the open-pallets question comes from the
case generator, which walks the tape by a path of its own, so the two can only
agree by both being right.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from twinflow.agent import (
    GET_WORK_IN_PROCESS,
    DirectoryArtifactSink,
    ToolError,
    WorkInProcessQuery,
    get_work_in_process,
)
from twinflow.evals import EvalQuestion, Outcome, Suite, score_case
from twinflow.evals.agent_answerer import ASKS_FOR_NAMES, AgentAnswerer
from twinflow.evals.recorded import RecordedRun, RunWorkInProcess, recorded_registry

TICKS_PER_HOUR = 3_600_000_000
SHIFT = {"start_sim_ticks": 0, "end_sim_ticks": 8 * TICKS_PER_HOUR}
SEED = 27010001
UNIT_IDS = re.compile(r'"unit_ids":(\[[^\]]*\])')
ANSWER = re.compile(r"^Answer: (.*)$", re.MULTILINE)
OFFERED = re.compile(r"^  \[(r\d{4}-[0-9a-f]{12}\.unit_ids)\] (\d+) items", re.MULTILINE)
ATTACHED = re.compile(r"^  (r\d{4}-[0-9a-f]{12}\.unit_ids): \d+ items", re.MULTILINE)


@pytest.fixture(scope="module")
def suite(repo_root: Path) -> Suite:
    return Suite.load(repo_root / "configs" / "evals" / "core.cases.json")


def open_pallets(suite: Suite, variant: str):  # noqa: ANN201
    return next(c for c in suite.cases if c.case_id == f"core.{variant}.{SEED}.open-pallets")


@pytest.mark.parametrize("variant", ["light", "loaded", "saturated", "overloaded"])
def test_the_units_at_the_end_of_the_shift_are_the_ones_the_truth_holds(suite, repo_root, variant):
    recorded = RecordedRun.record(repo_root, variant=variant, seed=SEED)
    out = get_work_in_process(
        WorkInProcessQuery.model_validate({"window": SHIFT}), source=RunWorkInProcess(recorded)
    )

    truth = open_pallets(suite, variant).ground_truth
    assert sorted(out.unit_ids) == sorted(truth.members)
    assert (out.total, out.truncated) == (len(truth.members), False)


def test_an_earlier_instant_holds_its_own_units_and_one_past_the_run_is_refused(repo_root):
    recorded = RecordedRun.record(repo_root, variant="overloaded", seed=SEED)
    source = RunWorkInProcess(recorded)

    def at(hours: int) -> tuple[str, ...]:
        window = {"start_sim_ticks": 0, "end_sim_ticks": hours * TICKS_PER_HOUR}
        return get_work_in_process(
            WorkInProcessQuery.model_validate({"window": window}), source=source
        ).unit_ids

    assert 0 < len(at(2)) < len(at(8))
    with pytest.raises(ToolError, match="the run ends at tick"):
        at(9)


def test_the_registry_of_a_recorded_run_offers_the_tool(repo_root, tmp_path):
    recorded = RecordedRun.record(repo_root, variant="light", seed=SEED)
    registry = recorded_registry(recorded, artifacts=DirectoryArtifactSink(tmp_path))

    assert GET_WORK_IN_PROCESS in registry.names()


class ListingModel:
    """A model that plans the one call, writes out the ids the result lists or
    counts the listing it is shown, and reads the form back off its own
    answer."""

    def structured(self, model, emit, *, max_retries=2):  # noqa: ANN001, ANN201, ARG002
        prompt = emit(None)
        return model.model_validate(getattr(self, f"_{model.__name__}")(prompt))

    def _Plan(self, prompt: str) -> dict[str, Any]:  # noqa: N802
        return {"steps": [{"tool": GET_WORK_IN_PROCESS, "args": {"window": SHIFT}}]}

    def _Draft(self, prompt: str) -> dict[str, Any]:  # noqa: N802
        rid = re.search(r"^\[(r\d{4}-[0-9a-f]{12})\]", prompt, re.MULTILINE)
        assert rid is not None
        offered = OFFERED.search(prompt)
        if offered is not None:
            assert "plt-" not in prompt.split("Listings, each")[0]
            return {
                "answerable": True,
                "facts": [],
                "text": f"{offered.group(2)} pallets were still in the line.",
                "cited_result_ids": [rid.group(1)],
            }
        found = UNIT_IDS.search(prompt)
        assert found is not None
        units = json.loads(found.group(1))
        text = (
            f"The pallets still in the line were {', '.join(units)}."
            if units
            else "No pallet was still in the line when the shift ended."
        )
        return {"answerable": True, "facts": [], "text": text, "cited_result_ids": [rid.group(1)]}

    def _ListingRead(self, prompt: str) -> dict[str, Any]:  # noqa: N802
        attached = ATTACHED.search(prompt)
        assert attached is not None and "Answer with pallet ids" in prompt
        return {"asks_for": ASKS_FOR_NAMES, "listing": attached.group(1)}

    def _QuestionRead(self, prompt: str) -> dict[str, Any]:  # noqa: N802
        assert "Answer with pallet ids" in prompt and "Answer:" not in prompt
        return {"asks_for": ASKS_FOR_NAMES}

    def _AnswerForm(self, prompt: str) -> dict[str, Any]:  # noqa: N802
        found = ANSWER.search(prompt)
        assert found is not None
        return {"form": {"kind": "set", "items": re.findall(r"plt-\d+", found.group(1))}}


@pytest.mark.parametrize("variant", ["light", "saturated", "overloaded"])
def test_an_answer_that_lists_the_units_scores_as_the_set_the_truth_holds(
    suite, repo_root, tmp_path, variant
):
    """A run with none in process is an empty set. A run with over a hundred
    carries them as a listing, and the set scored is the listing's members:
    no model writes one of them."""
    answerer = AgentAnswerer(
        ListingModel(), root=repo_root, model_label="scripted", artifacts_dir=tmp_path
    )
    target = open_pallets(suite, variant)
    scored = answerer.answer(EvalQuestion.of(target))

    assert scored.kind == "set", scored.abstain_reason
    assert len(scored.items or ()) == len(target.ground_truth.members)
    assert score_case(target, scored).outcome is Outcome.CORRECT
