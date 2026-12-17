"""The answerer seam, and the three transports a run goes through.

The harness never calls a model itself. It asks an `Answerer`, a protocol
declared here and satisfied structurally, which is rule 2 of section 2: the
consumer declares the protocol and the producer satisfies it. The agent is one
answerer. `StructuredOutputAnswerer` adapts any object with the agent's
`StructuredOutputAdapter` shape, so the local and hosted model paths both plug
in without this package importing either.

Transport follows section 5.14. `live` asks the answerer. `record` asks it and
writes every answer to a cassette. `replay` reads the cassette and asks nothing,
which is what CI runs, at no cost. A replay that meets a question the cassette
does not hold raises rather than abstaining, because a quiet abstention there
would score a missing recording as caution.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from twinflow.accuracy import ConfidenceSignals
from twinflow.evals.cases import EvalCase, RunRef

ModelT = TypeVar("ModelT", bound=BaseModel)


class TransportMode(StrEnum):
    LIVE = "live"
    RECORD = "record"
    REPLAY = "replay"


class EvalQuestion(BaseModel):
    """What the answerer sees. The truth and the class are not in it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    question: str
    run: RunRef
    window_s: tuple[int, int] | None = None

    @classmethod
    def of(cls, case: EvalCase) -> EvalQuestion:
        return cls(
            case_id=case.case_id, question=case.question, run=case.run, window_s=case.window_s
        )


class EvalAnswer(BaseModel):
    """The structured answer every answerer returns, whatever produced it.

    The confidence signals, the grounding verdict, and the retry facts are the
    answerer's to report. One it does not report stays None, and the metric it
    feeds is then reported as not measured rather than as zero.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["scalar", "ranking", "set", "abstain"]
    value: float | None = None
    unit: str | None = None
    items: tuple[str, ...] | None = None
    abstain_reason: str | None = None
    answer_text: str | None = None
    signals: ConfidenceSignals = Field(default_factory=ConfidenceSignals)
    #: The E26c verification loop: did the first query fail, and did a retry
    #: within the budget resolve it. None when the answerer ran no such loop.
    needed_retry: bool | None = None
    resolved_after_retry: bool | None = None
    cost_usd: float | None = Field(default=None, ge=0.0)
    sim_latency_us: int | None = Field(default=None, ge=0)
    model_id: str | None = None

    @model_validator(mode="after")
    def _shape_matches_kind(self) -> EvalAnswer:
        if self.kind == "scalar" and self.value is None:
            raise ValueError("a scalar answer carries a value")
        if self.kind in ("ranking", "set") and self.items is None:
            raise ValueError(f"a {self.kind} answer carries items")
        if self.resolved_after_retry and not self.needed_retry:
            raise ValueError("a retry cannot resolve a query that needed none")
        return self


@runtime_checkable
class Answerer(Protocol):
    """Anything that answers an eval question. The agent is one."""

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        """Return the answer, or an abstention, for `question`."""


class StructuredOutputLike(Protocol):
    """The agent's `StructuredOutputAdapter` shape, declared by its consumer."""

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int,
    ) -> ModelT:
        """Return a validated instance of `model`, retrying on validation errors."""


PROMPT_PREAMBLE = (
    "Answer the question about the warehouse digital twin run it describes. Reply with "
    "JSON only, matching the schema. Use kind scalar with value and unit for a number, "
    "kind ranking with items in order for a ranking, kind set with items for a set, and "
    "kind abstain with abstain_reason when the run does not hold the data the question "
    "needs.\n\n"
)


def prompt_for(question: EvalQuestion, feedback: str | None) -> str:
    """The prompt the structured-output seam sends, with the repair text appended."""
    body = PROMPT_PREAMBLE + question.question
    if feedback:
        body += "\n\nYour previous reply did not validate:\n" + feedback
    return body


class StructuredOutputAnswerer:
    """Adapts the agent's structured-output seam into an `Answerer`.

    The seam returns a validated `EvalAnswer` or raises. Each call to `emit`
    past the first is a validation repair, which is reported as the
    `repair_retries` signal. It is not reported as the E26c verification loop,
    which this adapter does not run.
    """

    def __init__(
        self, adapter: StructuredOutputLike, *, max_retries: int = 2, model_id: str | None = None
    ):
        self._adapter = adapter
        self._max_retries = max_retries
        self._model_id = model_id

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        calls = 0

        def emit(feedback: str | None) -> str:
            nonlocal calls
            calls += 1
            return prompt_for(question, feedback)

        reply = self._adapter.structured(EvalAnswer, emit, max_retries=self._max_retries)
        signals = reply.signals.model_copy(update={"repair_retries": max(calls - 1, 0)})
        update: dict[str, Any] = {"signals": signals}
        if reply.model_id is None and self._model_id is not None:
            update["model_id"] = self._model_id
        return reply.model_copy(update=update)


class CassetteMiss(LookupError):
    """A replay asked for a question the cassette does not hold."""


@dataclass
class Cassette:
    """Recorded answers keyed by case id and question hash.

    The question hash is part of the key, so a case whose wording changed after
    the recording misses rather than replaying an answer to a different question.

    `commit` is the code the answers came from, when the recording names it. A
    run that picks up a recording another run started compares it, so one
    cassette never holds answers from two versions of the answerer.
    """

    recorded_on: str
    model_id: str | None
    suite_version: str
    answers: dict[str, EvalAnswer] = field(default_factory=dict)
    commit: str | None = None

    @staticmethod
    def key(question: EvalQuestion) -> str:
        digest = hashlib.sha256(question.question.encode("utf-8")).hexdigest()
        return f"{question.case_id}:{digest}"

    @staticmethod
    def row(key: str, answer: EvalAnswer) -> str:
        """One answer as the line a cassette file holds for it."""
        return json.dumps({"key": key, "answer": answer.model_dump(mode="json")}, sort_keys=True)

    def dumps(self) -> str:
        header: dict[str, Any] = {
            "cassette": 1,
            "recorded_on": self.recorded_on,
            "model_id": self.model_id,
            "suite_version": self.suite_version,
        }
        if self.commit is not None:
            header["commit"] = self.commit
        lines = [json.dumps(header, sort_keys=True)]
        lines.extend(self.row(key, self.answers[key]) for key in sorted(self.answers))
        return "\n".join(lines) + "\n"

    @classmethod
    def load(cls, path: Path, *, partial: bool = False) -> Cassette:
        """Read a cassette file.

        `partial` reads the file of a record run that stopped before it
        finished: a last line cut off mid-write is dropped, and its question is
        asked again. Any other line that is not JSON is refused in both modes.
        """
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
        rows: list[Any] = []
        for number, line in enumerate(lines, start=1):
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                if partial and 1 < number == len(lines):
                    break
                raise ValueError(f"{path} line {number} is not JSON") from None
        if not rows or rows[0].get("cassette") != 1:
            raise ValueError(f"{path} is not a version 1 cassette")
        header: Mapping[str, Any] = rows[0]
        return cls(
            recorded_on=str(header["recorded_on"]),
            model_id=header.get("model_id"),
            suite_version=str(header["suite_version"]),
            answers={row["key"]: EvalAnswer.model_validate(row["answer"]) for row in rows[1:]},
            commit=header.get("commit"),
        )


class CassetteAnswerer:
    """Replay: answers from a cassette, and a loud miss for anything else."""

    def __init__(self, cassette: Cassette):
        self.cassette = cassette

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        key = Cassette.key(question)
        try:
            return self.cassette.answers[key]
        except KeyError:
            raise CassetteMiss(
                f"the cassette recorded on {self.cassette.recorded_on} holds no answer for "
                f"{question.case_id} as currently worded; re-record it"
            ) from None


class RecordingAnswerer:
    """Record: ask the wrapped answerer and keep every answer on the cassette.

    A question the cassette already answers is not asked again, which is how a
    run picks up a recording that stopped partway. `journal` is the cassette
    file: each new answer is appended to it as it arrives, so a run that stops
    after eleven hours has lost one answer and not the run. `asked` and
    `reused` count the two paths.
    """

    def __init__(self, inner: Answerer, cassette: Cassette, *, journal: Path | None = None):
        self.inner = inner
        self.cassette = cassette
        self.journal = journal
        self.asked = 0
        self.reused = 0

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        key = Cassette.key(question)
        held = self.cassette.answers.get(key)
        if held is not None:
            self.reused += 1
            return held
        reply = self.inner.answer(question)
        self.asked += 1
        self.cassette.answers[key] = reply
        if self.journal is not None:
            with self.journal.open("a", encoding="utf-8", newline="\n") as file:
                file.write(Cassette.row(key, reply) + "\n")
        return reply
