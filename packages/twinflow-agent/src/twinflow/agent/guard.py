"""The privacy boundary around the answer pipeline.

`twinflow.privacy` holds the boundary and knows nothing about agents. This
module puts it on the four seams private text crosses in this package, so every
path in and out goes through it:

    question     admitted as USER_PROMPT before the pipeline reads it
    the model    `GuardedAdapter` admits every prompt, so a value that reached
                 a prompt by a path nobody wrapped still becomes a placeholder,
                 and admits every emission as MODEL_GENERATED, so a value the
                 model recalled or reconstructed never reaches a plan or a draft
    tools        `GuardedRegistry` screens every call's arguments against the
                 tool's sink, so a placeholder bound for a tool is refused
                 unless the flow policy names that tool, and admits every
                 result, so the trace and the next prompt hold placeholders
    files        `GuardedArtifactSink` releases a report to the artifact sink

`PrivateAnswerer` assembles the four and adds the two exits the pipeline does
not own: the reply, released to the reply sink, and the record, the `Answer`
with its trace, released to the log sink. It keeps one boundary across turns,
so a follow-up question sees the placeholder the first turn assigned and never
the value.

A refusal is a `ToolError`, which the pipeline already treats as a repairable
failure, and its text names placeholders and classes only. A refusal that
quoted the value it refused would be the leak it was written to stop.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel

from twinflow.agent.answer import Answer, AnswerPipeline
from twinflow.agent.autonomy import TierRefused
from twinflow.agent.tools import (
    EXPLAIN_FINDING,
    GET_FINDINGS,
    GET_FLEET_HEALTH,
    ArtifactSink,
    StructuredOutputAdapter,
    ToolCall,
    ToolError,
    ToolRegistry,
    ToolResult,
)
from twinflow.privacy import Boundary, Decision, Event, Origin, Sink

ModelT = TypeVar("ModelT", bound=BaseModel)

#: Tools whose results carry text someone wrote, rather than numbers the twin
#: computed: the evidence on a finding, and the names a device registry gives
#: its devices. Their results are admitted as RETRIEVED.
RETRIEVAL_TOOLS = frozenset({EXPLAIN_FINDING, GET_FINDINGS, GET_FLEET_HEALTH})


class GuardedAdapter:
    """A `StructuredOutputAdapter` whose model only ever sees placeholders.

    Wraps the prompt-returning convention the Ollama and hosted adapters share.
    When `emit` returns an emission rather than a prompt, as it does for
    `PydanticStructuredOutput`, the emission is admitted as model output.
    """

    def __init__(self, inner: StructuredOutputAdapter, boundary: Boundary) -> None:
        self._inner = inner
        self._boundary = boundary

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int,
    ) -> ModelT:
        boundary = self._boundary

        def guarded(feedback: str | None) -> object:
            out = emit(feedback)
            if isinstance(out, str):
                return boundary.admit(out, Origin.RETRIEVED)
            return boundary.admit_tree(out, Origin.MODEL_GENERATED)

        value = self._inner.structured(model, guarded, max_retries=max_retries)
        dumped = value.model_dump(mode="json")
        clean = boundary.admit_tree(dumped, Origin.MODEL_GENERATED)
        if clean == dumped:
            return value
        # A ValidationError here is the pipeline's ordinary rejected emission.
        return model.model_validate(clean)


class GuardedRegistry(ToolRegistry):
    """The same tools, with arguments screened and results admitted.

    Built from an existing registry, so `build_default_registry` and every
    caller that assembles its own keep working unchanged.
    """

    def __init__(
        self,
        inner: ToolRegistry,
        boundary: Boundary,
        *,
        retrieval_tools: Iterable[str] = RETRIEVAL_TOOLS,
    ) -> None:
        super().__init__(metric_ids=inner.metric_ids, metric_lines=inner.metric_lines)
        for name in inner.names():
            self.register(inner.spec(name), inner._fns[name])
        self._boundary = boundary
        self._retrieval = frozenset(retrieval_tools)

    @property
    def boundary(self) -> Boundary:
        return self._boundary

    def invoke(self, call: ToolCall, *, tier: Any) -> ToolResult:
        if not tier.permits(call.tier):
            raise TierRefused(f"{call.tool} needs {call.tier} and the caller holds {tier}")
        screened = self._boundary.screen(call.args.model_dump(mode="json"), Sink.tool(call.tool))
        if screened.decision is Decision.BLOCK:
            raise ToolError(f"the privacy boundary refused this call: {screened.reason}")
        args = (
            call.args
            if screened.decision is Decision.PLACEHOLDER
            else call.spec.args_model.model_validate(screened.value)
        )
        origin = Origin.RETRIEVED if call.tool in self._retrieval else Origin.TOOL_RESULT
        try:
            raw = self._fns[call.tool](args)
        except ToolError as error:
            raise ToolError(self._boundary.admit(str(error), origin)) from None
        plain = raw.model_dump(mode="json") if isinstance(raw, BaseModel) else raw
        return ToolResult(call, self._boundary.admit_tree(plain, origin))


class GuardedArtifactSink:
    """An `ArtifactSink` that writes what the artifact sink may hold."""

    def __init__(self, inner: ArtifactSink, boundary: Boundary) -> None:
        self._inner = inner
        self._boundary = boundary

    def write(self, relative_path: str, content: bytes) -> str:
        sink = Sink.artifact(relative_path)
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            if self._boundary.find_leaks(content.decode("latin-1")):
                raise ToolError(
                    f"the privacy boundary refused a binary artifact at {relative_path!r}"
                ) from None
            return self._inner.write(relative_path, content)
        return self._inner.write(relative_path, self._boundary.release(text, sink).encode())


@dataclass(frozen=True)
class PrivateAnswer:
    """One turn's two exits and what the boundary decided on the way.

    `reply` is what the user is shown, with placeholders rehydrated where the
    flow policy allows. `record` is the `Answer` as it may be stored: trace,
    tool calls, question, and text all released to the log sink. `events` are
    this turn's decisions, none of which carries a value.
    """

    reply: str | None
    record: Answer
    events: tuple[Event, ...]

    @property
    def abstained(self) -> bool:
        return self.record.abstained


class PrivateAnswerer:
    """`AnswerPipeline` behind the boundary, for one conversation.

        answerer = PrivateAnswerer(registry=registry, adapter=adapter)
        turn = answerer.ask("Summarize finding 000000000000000b for me")
        turn.reply  # shown to the user
        turn.record  # stored

    `history` turns on the later-turn channel: earlier questions and answers,
    as placeholders, are put ahead of the new question so a follow-up can refer
    to them. The model sees what the log sees, so nothing the first turn
    withheld comes back in the second.
    """

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        adapter: StructuredOutputAdapter,
        boundary: Boundary | None = None,
        history: bool = True,
        retrieval_tools: Iterable[str] = RETRIEVAL_TOOLS,
        **pipeline_kwargs: Any,
    ) -> None:
        self.boundary = boundary or Boundary()
        self._history = history
        self._turns: list[tuple[str, str]] = []
        self.registry = GuardedRegistry(registry, self.boundary, retrieval_tools=retrieval_tools)
        self.pipeline = AnswerPipeline(
            registry=self.registry,
            adapter=GuardedAdapter(adapter, self.boundary),
            **pipeline_kwargs,
        )

    def ask(self, question: str) -> PrivateAnswer:
        start = len(self.boundary.events)
        admitted = self.boundary.admit(question, Origin.USER_PROMPT)
        answer = self.pipeline.ask(_with_history(self._turns, admitted, self._history))
        record = Answer.model_validate(
            self.boundary.release_tree(answer.model_dump(mode="json"), Sink.log())
        )
        reply = None if answer.text is None else self.boundary.release(answer.text, Sink.reply())
        self._turns.append((admitted, record.text or f"(abstained: {record.abstain_reason})"))
        return PrivateAnswer(reply, record, tuple(self.boundary.events[start:]))

    def __call__(self, question: str, /) -> PrivateAnswer:
        return self.ask(question)

    def forget(self) -> None:
        """End the conversation: drop the values and the turns."""
        self.boundary.forget()
        self._turns.clear()


def _with_history(turns: Sequence[tuple[str, str]], question: str, on: bool) -> str:
    if not on or not turns:
        return question
    earlier = "\n".join(f"Q: {q}\nA: {a}" for q, a in turns)
    return f"Earlier in this conversation:\n{earlier}\n\nNow: {question}"


__all__ = [
    "RETRIEVAL_TOOLS",
    "GuardedAdapter",
    "GuardedArtifactSink",
    "GuardedRegistry",
    "PrivateAnswer",
    "PrivateAnswerer",
]
