"""The answer pipeline: a question in, a grounded answer or a named abstention out.

docs/design/ai-layer.md section 5.1 numbers the steps. This module runs the ones
whose parts exist in the workspace, in that order, and says which ones it does
not run yet:

    plan       the model emits a plan of tool calls, decoded against a schema
               built from the registry's own args models, so a step naming an
               unknown tool or carrying a malformed argument is not a plan the
               adapter can return (E26d)
    execute    each step runs through the registry at the held autonomy tier,
               inside `twinflow.accuracy.RepairLoop`, so a failing call feeds a
               structured repair message back to the model for a bounded number
               of attempts (E26c), and every attempt enters the execution trace
    compose    the model writes the answer with the trace's results in context
    verify     every result the draft cites names a call that succeeded, and no
               step ended exhausted
    ground     `twinflow.accuracy.GroundingChecker` holds every numeral in the
               draft to the trace's ledger (E26f)
    decide     the abstention rule turns the signals into ship or abstain (E26g)

Not run here: classify and route (step 2, E45's router), the cache probe (step
3), the budget reservation of step 1 (`BudgetLedger` is owned by governance,
which has not landed), and the events of step 10. `Answer` carries a cost record
from `CostMeter`, which is the accounting half of step 10 without the bus.

Two seams for later work packages
---------------------------------
Self-consistency (step 6, E26e, WP-P3-12) and calibrated abstention (step 9,
E26g, WP-P3-13) are separate work packages. Each has a protocol here, and the
pipeline calls through it:

    ConsensusPolicy     how many plans to sample and which executed sample wins.
                        `SingleSample` draws one and selects it.
    AbstentionRule      ship or abstain from the confidence signals.
                        `ConservativeAbstention` abstains on any failed signal:
                        a grounding refusal, a verification failure, or no tool
                        result to stand on. It has no threshold, because a
                        threshold is a calibrated number and none has been
                        calibrated.

So the shipped pipeline samples once and abstains on a rule, not on a measured
risk-coverage curve. Nothing in this module states an accuracy figure.

The adapter owns the model call
-------------------------------
The pipeline calls `StructuredOutputAdapter.structured` with a callback that
returns the prompt, the convention `OllamaStructuredOutput` and
`AnthropicStructuredOutput` share, because the schema has to reach the request
for the constraint to exist. `PydanticStructuredOutput`, whose callback returns
the emission itself, is the wrong adapter for this caller. Every callback
invocation after the first is a validation repair, and the pipeline counts them.

Determinism
-----------
No clock, no random draw, no unordered walk. The question id is a digest of the
question text unless the caller supplies one, the prompts are functions of the
question and the registry, and the trace ids are positional digests (trace.py).
A model behind a recorded transport therefore produces the same `Answer` bytes on
every run.
"""

from __future__ import annotations

import functools
import hashlib
import json
import operator
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, model_validator

from twinflow.accuracy import (
    DEFAULT_REPAIR_RETRIES,
    FailureClass,
    GroundingChecker,
    GroundingPolicy,
    GroundingVerdict,
    QueryPermissionDenied,
    QueryRefused,
    QuerySchemaViolation,
    RepairLoop,
    RepairMessage,
    ResultPlausibilityBand,
    RetryResolution,
    VerificationOutcome,
    VerificationStatus,
)
from twinflow.agent.autonomy import AutonomyTier, TierRefused
from twinflow.agent.cost import CostMeter, PriceBook, TokenUsage
from twinflow.agent.hosted import HostedConstraintNotHonored
from twinflow.agent.local_model import ConstraintNotHonored
from twinflow.agent.tools import (
    EXPLAIN_FINDING,
    GET_FINDINGS,
    QUERY_METRIC,
    RUN_CAPABILITY_REPORT,
    RUN_WHATIF,
    SideEffect,
    StructuredOutputAdapter,
    TimeWindow,
    ToolError,
    ToolRegistry,
)
from twinflow.agent.trace import ExecutionTrace, UnknownResult
from twinflow.schemas import canonical_json

#: The nine tools of section 5.2, and what each needs before the registry can
#: offer it. A tool the registry does not hold is named to the planner with its
#: missing producer, so a question that needs it abstains saying what is absent
#: rather than being answered from whatever tool happened to be registered.
DESIGNED_TOOLS: dict[str, str] = {
    "apply_change": "the L3 apply path, which is disabled by default (open question 1)",
    "compare_scenarios": "the scenario comparison runner, which has not landed",
    EXPLAIN_FINDING: "a FindingsSource over the LSS findings stream",
    "get_bottleneck": "the bottleneck analysis producer, which has not landed",
    GET_FINDINGS: "a FindingsSource over the LSS findings stream",
    "get_fleet_health": "the fleet health producer, which has not landed",
    QUERY_METRIC: "the governed metrics registry",
    RUN_CAPABILITY_REPORT: "a CapabilityEngine and an ArtifactSink",
    RUN_WHATIF: "a WhatIfRunner, the scenario runner",
}

#: The most steps one plan may hold. A bound rather than a budget: the
#: `per_question` tool-call budget belongs to governance, and this keeps a
#: runaway plan from reaching it.
MAX_PLAN_STEPS = 8

#: How much of one result's JSON the composer sees. The numerals are listed in
#: full regardless, so a long result loses context, never a citable value.
RESULT_PREVIEW_CHARS = 4000


class AbstainReason(StrEnum):
    """Why an answer did not ship. One member per rule that can stop it."""

    #: The model's plan did not validate within the repair budget.
    PLAN_REJECTED = "plan_rejected"
    #: The planner named a designed tool this deployment has not registered.
    TOOL_UNAVAILABLE = "tool_unavailable"
    #: The plan held no step, or no step returned a result.
    NO_TOOL_RESULT = "no_tool_result"
    #: A step still failed after its repair retries (section 5.2).
    TOOL_FAILURE = "tool_failure"
    #: A step needed a tier above the one held.
    TIER_REFUSED = "tier_refused"
    #: Every result that came back is a declared absence awaiting a subsystem.
    AWAITING_SUBSYSTEM = "awaiting_subsystem"
    #: The composer said the results do not answer the question.
    INSUFFICIENT_DATA = "insufficient_data"
    #: The draft did not validate within the repair budget.
    DRAFT_REJECTED = "draft_rejected"
    #: The draft cited a result no successful call produced.
    VERIFICATION_FAILED = "verification_failed"
    #: The draft stated a numeral the ledger does not hold (E26f).
    GROUNDING_FAILED = "grounding_failed"
    #: The consensus policy found no majority among its samples (E26e). The
    #: shipped `SingleSample` never returns it.
    NO_MAJORITY = "no_majority"


# --------------------------------------------------------------------------
# What the model emits
# --------------------------------------------------------------------------


class Draft(BaseModel):
    """The composer's emission: the answer text and the results it rests on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    answerable: bool
    text: str
    cited_result_ids: tuple[str, ...] = Field(default=(), max_length=64)
    data_needed: tuple[str, ...] = Field(default=(), max_length=16)


def step_model(registry: ToolRegistry) -> Any:
    """The schema of one plan step: a union with one member per registered tool.

    Each member pairs a literal tool name with that tool's own args model, so
    the JSON Schema a decoder is constrained to is the registry's schema rather
    than a copy of it. The union is a plain `anyOf` rather than a discriminated
    `oneOf`, because the hosted structured-output subset is narrower than
    pydantic's and `anyOf` is the member every constrained decoder accepts.

    A `metric` argument is narrowed to the ids the registry declares. Left as a
    free string, it lets a small model write invented names until its token
    limit, and every one of them is a call that can only be refused.
    """
    members = [
        create_model(
            f"Step_{name}",
            __config__=ConfigDict(extra="forbid", frozen=True),
            tool=(Literal[name], ...),  # ty: ignore[invalid-type-form]
            args=(_planned_args(registry.spec(name).args_model, registry.metric_ids), ...),
        )
        for name in registry.names()
    ]
    if not members:
        raise ToolError("the registry holds no tool, so there is nothing to plan over")
    return functools.reduce(operator.or_, members)


def _planned_args(args: type[BaseModel], metric_ids: tuple[str, ...]) -> type[BaseModel]:
    if not metric_ids or "metric" not in args.model_fields:
        return args
    declared = Literal[metric_ids]  # ty: ignore[invalid-type-form]
    return create_model(args.__name__, __base__=args, metric=(declared, ...))


def plan_model(registry: ToolRegistry, *, max_steps: int = MAX_PLAN_STEPS) -> type[BaseModel]:
    """The plan schema for this registry.

    `unavailable_tools` exists only when some designed tool is unregistered,
    and its members are exactly those tools, so a planner can name what it
    lacks and cannot name anything else.

    `steps` is required and may be empty. A constrained decoder is free to skip
    an optional field, and a small model that skips this one has declined the
    question without considering a tool.
    """
    step = step_model(registry)
    fields: dict[str, Any] = {
        "steps": (
            tuple[step, ...],  # ty: ignore[invalid-type-form]
            Field(max_length=max_steps),
        ),
        "data_needed": (tuple[str, ...], Field(default=(), max_length=16)),
    }
    missing = _missing_tools(registry)
    if missing:
        fields["unavailable_tools"] = (
            tuple[Literal[tuple(missing)], ...],  # ty: ignore[invalid-type-form]
            Field(default=(), max_length=len(missing)),
        )
    return create_model("Plan", __config__=ConfigDict(extra="forbid", frozen=True), **fields)


# --------------------------------------------------------------------------
# The Answer
# --------------------------------------------------------------------------


class RunContext(BaseModel):
    """What the planner is told about the run its questions are about.

    A tool's window and filters take values only the run can supply. A planner
    that is not told them guesses, and a wrong window or kind comes back as an
    empty page, which reads as a clean run.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    tick_hz: int = Field(ge=1)
    finding_kinds: tuple[str, ...] = ()
    subsystems: tuple[str, ...] = ()
    case_noun: str | None = Field(default=None, min_length=1)

    def case_line(self) -> str:
        """What a case is in this run, for the composer. A result lists
        `case_ids`, and a question asks about pallets."""
        if self.case_noun is None:
            return ""
        return f"Each case id in a result names one {self.case_noun}.\n\n"

    def render(self) -> str:
        lines = [
            f"The run covers start_sim_ticks {self.window.start_sim_ticks} to end_sim_ticks "
            f"{self.window.end_sim_ticks}, at {self.tick_hz} ticks per second. A question "
            f"about the whole run uses that window."
        ]
        if self.finding_kinds:
            lines.append(f"Finding types in this run: {', '.join(self.finding_kinds)}.")
        if self.subsystems:
            lines.append(f"Subsystems in this run: {', '.join(self.subsystems)}.")
        lines.append("Leave an optional argument null unless the question asks for that filter.")
        return "\n".join(lines) + "\n\n"


class NumberCitation(BaseModel):
    """One numeral of the answer text and what grounded it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    kind: str
    value: str | None
    unit: str | None
    result_ids: tuple[str, ...]
    allowance: str | None


class AttemptRecord(BaseModel):
    """One execution attempt of one plan step."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    number: int = Field(ge=0)
    program: str
    failure: str | None
    detail: str | None


class ToolCallRecord(BaseModel):
    """One plan step, every attempt it took, and the result it settled on."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    step: int = Field(ge=0)
    sample: int = Field(ge=0)
    tool: str
    args: dict[str, Any]
    result_id: str | None
    verification: VerificationStatus
    retries: int = Field(ge=0)
    needed_retry: bool
    attempts: tuple[AttemptRecord, ...]
    note: str | None = None


class GroundingReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["pass", "refuse"]
    numerals_checked: int = Field(ge=0)
    unmatched: tuple[str, ...]
    allowance_hits: dict[str, int]
    policy_version: int
    cited_result_ids: tuple[str, ...]


class VerificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    problems: tuple[str, ...]


class RepairCounts(BaseModel):
    """Every repair retry the question took, by where it happened.

    `steps_needing_retry` and `steps_resolved_after_retry` are the two counts
    `twinflow.accuracy.retry_resolution_rate` divides, so an eval harness sums
    them over a suite without re-running anything.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_retries: int = Field(ge=0)
    draft_retries: int = Field(ge=0)
    step_retries: int = Field(ge=0)
    steps_needing_retry: int = Field(ge=0)
    steps_resolved_after_retry: int = Field(ge=0)


class AnswerSignals(BaseModel):
    """The inputs the abstention rule reads (section 5.3.2(g))."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    samples: int = Field(ge=1)
    agreeing_samples: int = Field(ge=0)
    tool_results: int = Field(ge=0)
    repair_retries: int = Field(ge=0)
    verification_passed: bool | None
    grounding_passed: bool | None


class AnswerCost(BaseModel):
    """What the question spent, from `CostMeter`. Dollars as strings.

    `model_calls` counts every structured-output call the pipeline made.
    `metered_model_calls` counts the ones whose adapter reported token usage;
    the local path reports none, so its tokens are unknown rather than zero.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    usd_modeled: str
    price_book_version: str
    model_calls: int = Field(ge=0)
    metered_model_calls: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class Answer(BaseModel):
    """The pipeline's output (section 3.1), answered or abstained.

    Answered: `text` is set, every numeral in it is listed in `numbers` with the
    trace results that ground it, and `result_ids` is the set those cite.
    Abstained: `text` is None, `abstain_reason` names the rule that stopped it,
    `abstain_detail` says what happened, and `data_needed` says what would let
    the twin answer. A draft that failed grounding never reaches `text`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str
    question: str
    status: Literal["answered", "abstained"]
    text: str | None
    abstain_reason: AbstainReason | None
    abstain_detail: str | None
    data_needed: tuple[str, ...]
    numbers: tuple[NumberCitation, ...]
    result_ids: tuple[str, ...]
    tool_calls: tuple[ToolCallRecord, ...]
    trace: tuple[dict[str, Any], ...]
    trace_digest: str
    grounding: GroundingReport | None
    verification: VerificationReport | None
    repair: RepairCounts
    confidence: AnswerSignals
    cost: AnswerCost | None
    tier: AutonomyTier
    model: str
    notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_two_outcomes_are_exclusive(self) -> Self:
        if self.status == "answered":
            if self.text is None or self.abstain_reason is not None:
                raise ValueError("an answered question carries text and no abstain reason")
        elif self.abstain_reason is None or self.text is not None:
            raise ValueError("an abstained question carries a reason and no text")
        return self

    @property
    def abstained(self) -> bool:
        return self.status == "abstained"

    def retry_resolution(self) -> RetryResolution:
        """This answer's share of `retry_resolution_rate`, as the two counts."""
        return RetryResolution(
            self.repair.steps_resolved_after_retry, self.repair.steps_needing_retry
        )


@runtime_checkable
class QuestionAnswerer(Protocol):
    """Question in, `Answer` out. What an eval harness or a chat surface calls."""

    def __call__(self, question: str, /) -> Answer:
        """Return the answered or abstained `Answer` for `question`."""


# --------------------------------------------------------------------------
# The two seams
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Sample:
    """One planned and executed sample, as a consensus policy sees it."""

    index: int
    steps: tuple[ToolCallRecord, ...]
    outcomes: tuple[VerificationOutcome, ...]


@runtime_checkable
class ConsensusPolicy(Protocol):
    """Step 6, E26e. How many samples to draw and which one wins.

    `select` receives the samples that executed without failure and returns
    the index into that sequence of the winner, or None when no cluster holds a
    majority, which abstains with `no_majority`. WP-P3-12 supplies the policy
    that clusters executed results.
    """

    @property
    def samples(self) -> int:
        """Return how many plans to draw for one question."""

    def select(self, candidates: Sequence[Sample]) -> int | None:
        """Return the index of the winning sample, or None when none wins."""


class SingleSample:
    """n = 1: one plan, executed once, selected. No vote, so no agreement claim."""

    @property
    def samples(self) -> int:
        return 1

    def select(self, candidates: Sequence[Sample]) -> int | None:
        if len(candidates) != 1:
            raise ValueError(f"SingleSample draws one sample and was given {len(candidates)}")
        return 0


@runtime_checkable
class AbstentionRule(Protocol):
    """Step 9, E26g. Ship or abstain from the confidence signals.

    Returns None to ship, or the reason to abstain. WP-P3-13 supplies the rule
    that reads a calibrated threshold from `configs/abstention_policy.json`.
    """

    def decide(self, signals: AnswerSignals) -> AbstainReason | None:
        """Return the reason to abstain, or None to ship the answer."""


class ConservativeAbstention:
    """Abstain on any failed signal. No threshold, because none is calibrated."""

    def decide(self, signals: AnswerSignals) -> AbstainReason | None:
        if signals.tool_results == 0:
            return AbstainReason.NO_TOOL_RESULT
        if signals.verification_passed is not True:
            return AbstainReason.VERIFICATION_FAILED
        if signals.grounding_passed is not True:
            return AbstainReason.GROUNDING_FAILED
        return None


class UsageRelay:
    """Carries an adapter's token usage to the meter of the question in flight.

    The hosted adapter reports usage through the `on_usage` callback it is
    built with, and the adapter outlives any one question. Build it with this
    relay and pass the same relay to the pipeline, which points it at each
    question's meter while that question runs.
    """

    def __init__(self) -> None:
        self._meter: CostMeter | None = None

    def attach(self, meter: CostMeter | None) -> None:
        self._meter = meter

    def __call__(self, model_id: str, usage: TokenUsage) -> None:
        if self._meter is not None:
            self._meter.record_model_call(model_id, usage)


# --------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------


class _Abstain(Exception):
    """Internal: stop the pipeline with a reason. Never leaves this module."""

    def __init__(self, reason: AbstainReason, detail: str, needed: Sequence[str] = ()) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.needed = tuple(needed)


@dataclass(frozen=True, slots=True)
class _StepProgram:
    """A plan step as `RepairLoop` sees it: a program text and its metric refs.

    The program text is the canonical JSON of the call, so the loop's
    "the generator returned the same query" test compares calls exactly.
    """

    sql: str
    metric_refs: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _StepResult:
    """A registry result as `RepairLoop` reads it, with its trace id."""

    result_id: str
    tool: str
    value: Any = field(repr=False)
    scalars: Mapping[str, Decimal] = field(default_factory=dict)
    error: str | None = None
    row_count: int = 1


class _RegistryExecutor:
    """Runs a step program through the registry and the trace, at one tier.

    Satisfies `twinflow.accuracy.ExecutorLike`. A refusal is raised as the
    `QueryRefused` subclass whose failure class names it, so the repair message
    the model reads says PermissionDenied for a tier refusal and
    SchemaViolation for an argument the registry would not bind.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        trace: ExecutionTrace,
        tier: AutonomyTier,
        meter: CostMeter | None,
    ) -> None:
        self._registry = registry
        self._trace = trace
        self._tier = tier
        self._meter = meter

    def run_sql(self, sql: str, *, limits: Any) -> _StepResult:
        del limits
        program = json.loads(sql)
        if "rejected" in program:
            raise QuerySchemaViolation(str(program["rejected"]))
        tool, args = str(program["tool"]), program["args"]
        try:
            call = self._registry.bind(tool, args)
        except (ValidationError, ToolError) as error:
            raise QuerySchemaViolation(str(error)) from None
        if self._meter is not None:
            self._meter.record_tool_call(tool)
        try:
            result, rid = self._trace.invoke(self._registry, call, tier=self._tier)
        except TierRefused as error:
            raise QueryPermissionDenied(str(error)) from None
        except ValidationError as error:
            raise QuerySchemaViolation(f"{tool} returned an invalid result: {error}") from None
        except ToolError as error:
            raise QueryRefused(str(error)) from None
        entry = self._trace.get(rid)
        scalars = {n.path: n.value for n in entry.numerals}
        return _StepResult(rid, tool, result.value, scalars)


class AnswerPipeline:
    """Section 5.1, steps 4 through 9, over one registry and one model adapter.

        pipeline = AnswerPipeline(registry=registry, adapter=adapter)
        answer = pipeline("How many high-severity findings in the first hour?")

    Satisfies `QuestionAnswerer`. `adapter` must own the model call (see the
    module docstring). `tier` is the autonomy tier the session holds; the
    registry refuses a call above it, and the refusal is a repairable failure
    that ends in `tier_refused` if no allowed call replaces it. `run` is what the
    planner is told about the recorded run, and a question about one needs it.
    """

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        adapter: StructuredOutputAdapter,
        tier: AutonomyTier = AutonomyTier.L1,
        model_label: str = "unnamed",
        grounding: GroundingPolicy | None = None,
        max_repair_retries: int = DEFAULT_REPAIR_RETRIES,
        max_schema_retries: int = 2,
        plausibility: Mapping[str, ResultPlausibilityBand] | None = None,
        consensus: ConsensusPolicy | None = None,
        abstention: AbstentionRule | None = None,
        price_book: PriceBook | None = None,
        usage: UsageRelay | None = None,
        run: RunContext | None = None,
    ) -> None:
        self._registry = registry
        self._run_facts = "" if run is None else run.render()
        self._case_line = "" if run is None else run.case_line()
        self._adapter = adapter
        self._tier = tier
        self._model_label = model_label
        self._grounding = grounding or GroundingPolicy()
        self._max_repair_retries = max_repair_retries
        self._max_schema_retries = max_schema_retries
        self._loop = RepairLoop(bands=plausibility)
        self._consensus: ConsensusPolicy = consensus or SingleSample()
        self._abstention: AbstentionRule = abstention or ConservativeAbstention()
        self._price_book = price_book
        self._usage = usage
        # A model, not the bare union: every adapter calls `model_validate` and
        # `model_json_schema` on what it is given, and the hosted subset wants
        # an object at the top of the schema.
        self._step = create_model(
            "CorrectedStep",
            __config__=ConfigDict(extra="forbid", frozen=True),
            step=(step_model(registry), ...),
        )
        self._plan = plan_model(registry)

    def __call__(self, question: str, /) -> Answer:
        return self.ask(question)

    def ask(self, question: str, *, question_id: str | None = None) -> Answer:
        """Answer one question, or abstain saying why and what is missing."""
        text = question.strip()
        if not text:
            raise ValueError("a question has text")
        qid = question_id or _question_id(text)
        turn = _Turn(self, text, qid)
        return turn.run()

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def tier(self) -> AutonomyTier:
        return self._tier


class _Turn:
    """One question's run of the pipeline. Holds the trace, the meter, and the
    counters, and is discarded when the answer is built."""

    def __init__(self, pipeline: AnswerPipeline, question: str, question_id: str) -> None:
        self.p = pipeline
        self.question = question
        self.question_id = question_id
        self.trace = ExecutionTrace()
        self.meter = (
            CostMeter(pipeline._price_book, question_id)
            if pipeline._price_book is not None
            else None
        )
        self.executor = _RegistryExecutor(
            pipeline._registry, self.trace, pipeline._tier, self.meter
        )
        self.model_calls = 0
        self.plan_retries = 0
        self.draft_retries = 0
        self.records: list[ToolCallRecord] = []
        self.outcomes: list[VerificationOutcome] = []
        self.grounding: GroundingReport | None = None
        self.verification: VerificationReport | None = None
        self.signals: AnswerSignals | None = None

    # -- the run ------------------------------------------------------------

    def run(self) -> Answer:
        if self.p._usage is not None:
            self.p._usage.attach(self.meter)
        try:
            return self._answer()
        except _Abstain as stop:
            return self._abstained(stop.reason, stop.detail, stop.needed)
        finally:
            if self.p._usage is not None:
                self.p._usage.attach(None)

    def _answer(self) -> Answer:
        samples: list[Sample] = []
        first_stop: _Abstain | None = None
        for index in range(self.p._consensus.samples):
            try:
                samples.append(self._sample(index))
            except _Abstain as stop:
                first_stop = first_stop or stop
        if not samples:
            assert first_stop is not None
            raise first_stop
        chosen = self.p._consensus.select(samples)
        if chosen is None:
            raise _Abstain(
                AbstainReason.NO_MAJORITY,
                f"no executed result held a majority of {len(samples)} samples",
            )
        sample = samples[chosen]
        self._awaiting_check(sample)

        draft = self._compose(sample)
        if not draft.answerable:
            raise _Abstain(
                AbstainReason.INSUFFICIENT_DATA,
                "the results that came back do not answer the question",
                draft.data_needed,
            )
        problems = self._verify(sample, draft)
        self.verification = VerificationReport(passed=not problems, problems=problems)
        verdict = GroundingChecker(self.trace, self.p._grounding).check(
            draft.text, question=self.question
        )
        self.grounding = _grounding_report(verdict)
        results = sum(1 for r in sample.steps if r.result_id is not None)
        self.signals = AnswerSignals(
            samples=self.p._consensus.samples,
            agreeing_samples=1,
            tool_results=results,
            repair_retries=self._retries(),
            verification_passed=self.verification.passed,
            grounding_passed=verdict.passed,
        )
        reason = self.p._abstention.decide(self.signals)
        if reason is not None:
            raise _Abstain(reason, _why(reason, problems, verdict))
        return self._build(
            status="answered",
            text=draft.text,
            numbers=tuple(_citation(c) for c in verdict.checked),
            result_ids=tuple(
                sorted(set(verdict.cited_result_ids) | set(self.trace.cite(draft.cited_result_ids)))
            ),
            notes=tuple(r.note for r in sample.steps if r.note),
        )

    # -- plan and execute ----------------------------------------------------

    def _sample(self, index: int) -> Sample:
        plan = self._plan_once()
        missing = tuple(getattr(plan, "unavailable_tools", ()))
        if missing:
            raise _Abstain(
                AbstainReason.TOOL_UNAVAILABLE,
                f"the question needs {', '.join(missing)}, which this deployment has not "
                f"registered",
                tuple(f"{tool}: {DESIGNED_TOOLS[tool]}" for tool in missing),
            )
        steps = _without_repeats(plan.steps, self.p._registry)
        if not steps:
            raise _Abstain(
                AbstainReason.NO_TOOL_RESULT,
                "the planner found no registered tool that answers the question",
                tuple(plan.data_needed),
            )
        records: list[ToolCallRecord] = []
        outcomes: list[VerificationOutcome] = []
        for number, step in enumerate(steps):
            outcome = self.p._loop.run(
                self._generator(step),
                self.executor,
                self.p._max_repair_retries,
            )
            record = _record(number, index, step, outcome)
            records.append(record)
            outcomes.append(outcome)
            self.records.append(record)
            self.outcomes.append(outcome)
            if not outcome.shippable:
                last = outcome.attempts[-1]
                reason = (
                    AbstainReason.TIER_REFUSED
                    if last.failure is FailureClass.PERMISSION_DENIED
                    else AbstainReason.TOOL_FAILURE
                )
                raise _Abstain(
                    reason,
                    f"step {number} ({record.tool}) failed after {outcome.retries} repair "
                    f"retries: {last.detail}",
                    (f"{record.tool}: a call that succeeds at tier {self.p._tier}",),
                )
        return Sample(index, tuple(records), tuple(outcomes))

    def _plan_once(self) -> Any:
        prompt = _plan_prompt(self.question, self.p._registry, self.p._tier, self.p._run_facts)
        try:
            plan, retries = self._structured(self.p._plan, prompt)
        except _Rejected as rejected:
            self.plan_retries += rejected.retries
            raise _Abstain(
                AbstainReason.PLAN_REJECTED,
                f"the plan did not validate within {self.p._max_schema_retries} retries: "
                f"{rejected.detail}",
            ) from None
        self.plan_retries += retries
        return plan

    def _generator(self, step: Any) -> Callable[[RepairMessage | None], _StepProgram]:
        """The QueryGenerator for one step: the planned call first, then the
        model's repair of whatever failed."""

        def generate(repair: RepairMessage | None) -> _StepProgram:
            if repair is None:
                return _program(step)
            prompt = _step_repair_prompt(
                self.question, self.p._registry, self.p._tier, self.p._run_facts, repair
            )
            try:
                repaired, retries = self._structured(self.p._step, prompt)
            except _Rejected as rejected:
                self.plan_retries += rejected.retries
                return _StepProgram(
                    canonical_json(
                        {"rejected": f"the repaired call did not validate: {rejected.detail}"}
                    )
                )
            self.plan_retries += retries
            return _program(repaired.step)

        return generate

    def _awaiting_check(self, sample: Sample) -> None:
        """Abstain when every result is a declared absence (section 5.2)."""
        waits: list[str] = []
        for outcome in sample.outcomes:
            value = getattr(outcome.result, "value", None)
            if getattr(value, "status", None) != "awaiting_subsystem":
                return
            required = getattr(value, "required_by", None)
            waits.append(f"{outcome.result.tool}: requirement {required}")
        raise _Abstain(
            AbstainReason.AWAITING_SUBSYSTEM,
            "every result is a declared absence awaiting a subsystem, so there is no "
            "value to report",
            tuple(waits),
        )

    # -- compose and verify ---------------------------------------------------

    def _compose(self, sample: Sample) -> Draft:
        prompt = _compose_prompt(self.question, self.trace, sample, self.p._case_line)
        try:
            draft, retries = self._structured(Draft, prompt)
        except _Rejected as rejected:
            self.draft_retries += rejected.retries
            raise _Abstain(
                AbstainReason.DRAFT_REJECTED,
                f"the draft did not validate within {self.p._max_schema_retries} retries: "
                f"{rejected.detail}",
            ) from None
        self.draft_retries += retries
        return draft

    def _verify(self, sample: Sample, draft: Draft) -> tuple[str, ...]:
        """Execution-based verification of the draft against what ran."""
        problems: list[str] = []
        for record in sample.steps:
            if record.result_id is None:
                problems.append(f"step {record.step} ({record.tool}) shipped no result")
        for rid in sorted(set(draft.cited_result_ids)):
            try:
                self.trace.cite([rid])
            except UnknownResult as error:
                problems.append(f"the draft cites {rid}: {error.args[0]}")
        return tuple(problems)

    # -- the model ------------------------------------------------------------

    def _structured(self, model: Any, prompt: str) -> tuple[Any, int]:
        """One structured-output call. Returns the value and the repair count."""
        calls = 0

        def emit(feedback: str | None) -> str:
            nonlocal calls
            calls += 1
            if feedback is None:
                return prompt
            return f"{prompt}\n\nYour previous emission was rejected. {feedback}"

        try:
            value = self.p._adapter.structured(model, emit, max_retries=self.p._max_schema_retries)
        except (ValidationError, ConstraintNotHonored, HostedConstraintNotHonored) as error:
            self.model_calls += calls
            raise _Rejected(max(calls - 1, 0), _first_line(error)) from None
        self.model_calls += calls
        return value, max(calls - 1, 0)

    def _retries(self) -> int:
        return self.plan_retries + self.draft_retries + sum(r.retries for r in self.records)

    # -- the answer -----------------------------------------------------------

    def _abstained(self, reason: AbstainReason, detail: str, needed: Sequence[str]) -> Answer:
        return self._build(
            status="abstained",
            text=None,
            reason=reason,
            detail=detail,
            needed=tuple(needed),
        )

    def _build(
        self,
        *,
        status: Literal["answered", "abstained"],
        text: str | None,
        reason: AbstainReason | None = None,
        detail: str | None = None,
        needed: tuple[str, ...] = (),
        numbers: tuple[NumberCitation, ...] = (),
        result_ids: tuple[str, ...] = (),
        notes: tuple[str, ...] = (),
    ) -> Answer:
        signals = self.signals or AnswerSignals(
            samples=self.p._consensus.samples,
            agreeing_samples=0,
            tool_results=sum(1 for r in self.records if r.result_id is not None),
            repair_retries=self._retries(),
            verification_passed=None if self.verification is None else self.verification.passed,
            grounding_passed=None if self.grounding is None else self.grounding.status == "pass",
        )
        return Answer(
            question_id=self.question_id,
            question=self.question,
            status=status,
            text=text,
            abstain_reason=reason,
            abstain_detail=detail,
            data_needed=needed,
            numbers=numbers,
            result_ids=result_ids,
            tool_calls=tuple(self.records),
            trace=tuple(e.as_record() for e in self.trace.entries()),
            trace_digest=self.trace.digest(),
            grounding=self.grounding,
            verification=self.verification,
            repair=RepairCounts(
                plan_retries=self.plan_retries,
                draft_retries=self.draft_retries,
                step_retries=sum(r.retries for r in self.records),
                steps_needing_retry=sum(1 for r in self.records if r.needed_retry),
                steps_resolved_after_retry=sum(
                    1
                    for r in self.records
                    if r.verification is VerificationStatus.RESOLVED_AFTER_RETRY
                ),
            ),
            confidence=signals,
            cost=self._cost(answered=status == "answered"),
            tier=self.p._tier,
            model=self.p._model_label,
            notes=notes,
        )

    def _cost(self, *, answered: bool) -> AnswerCost | None:
        if self.meter is None:
            return None
        closed = self.meter.close(answered=answered)
        usage = closed.usage
        return AnswerCost(
            usd_modeled=str(closed.usd_modeled),
            price_book_version=closed.price_book_version,
            model_calls=self.model_calls,
            metered_model_calls=closed.model_calls,
            tool_calls=sum(1 for r in closed.records if r.model_id is None),
            input_tokens=usage.input_tokens + usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
        )


class _Rejected(Exception):
    def __init__(self, retries: int, detail: str) -> None:
        super().__init__(detail)
        self.retries = retries
        self.detail = detail


# --------------------------------------------------------------------------
# Prompts. Functions of their inputs alone, so a recorded transport replays.
# --------------------------------------------------------------------------


def _catalog(registry: ToolRegistry, tier: AutonomyTier) -> str:
    lines = []
    for name in registry.names():
        spec = registry.spec(name)
        held = "callable" if tier.permits(spec.tier) else f"needs {spec.tier}, not callable"
        lines.append(f"- {name} ({spec.tier}, {held}): {spec.description}")
    return "\n".join(lines)


def _missing_tools(registry: ToolRegistry) -> list[str]:
    return sorted(set(DESIGNED_TOOLS) - set(registry.names()))


def _unavailable(registry: ToolRegistry) -> str:
    missing = _missing_tools(registry)
    if not missing:
        return ""
    lines = "\n".join(f"- {name}: needs {DESIGNED_TOOLS[name]}" for name in missing)
    return (
        "\n\nTools that exist in the design but are not available here. If the question "
        "needs one, list it in unavailable_tools and emit no steps:\n" + lines
    )


def _plan_prompt(question: str, registry: ToolRegistry, tier: AutonomyTier, run: str) -> str:
    return (
        "You plan tool calls that answer a question about a warehouse digital twin. "
        "You never compute a number yourself: every number in the answer must come from "
        "a tool result.\n\n"
        f"Question: {question}\n\n"
        f"Your autonomy tier: {tier}.\n\n"
        f"{run}"
        f"Tools:\n{_catalog(registry, tier)}"
        f"{_unavailable(registry)}\n\n"
        "Emit a plan: the ordered steps, each a tool and its arguments. If no tool can "
        "answer, emit no steps and say in data_needed what data would be needed."
    )


def _step_repair_prompt(
    question: str, registry: ToolRegistry, tier: AutonomyTier, run: str, repair: RepairMessage
) -> str:
    return (
        "A tool call planned for this question failed.\n\n"
        f"Question: {question}\n\n"
        f"Your autonomy tier: {tier}.\n\n"
        f"{run}"
        f"Tools:\n{_catalog(registry, tier)}\n\n"
        f"{repair.render()}\n\n"
        "Emit one corrected step: a tool and its arguments."
    )


def _compose_prompt(question: str, trace: ExecutionTrace, sample: Sample, cases: str) -> str:
    blocks = []
    for record in sample.steps:
        if record.result_id is None:
            continue
        entry = trace.get(record.result_id)
        values = "\n".join(
            f"  {n.path} = {n.value}" + (f" {n.unit}" if n.unit else "") for n in entry.numerals
        )
        body = canonical_json(_jsonable(entry.value))
        if len(body) > RESULT_PREVIEW_CHARS:
            body = body[:RESULT_PREVIEW_CHARS] + " ...(truncated)"
        blocks.append(
            f"[{record.result_id}] {record.tool}\nValues:\n{values or '  (none)'}\nResult: {body}"
        )
    results = "\n\n".join(blocks)
    return (
        "Write the answer to a question about a warehouse digital twin from the tool "
        "results below and nothing else.\n\n"
        f"Question: {question}\n\n"
        f"Results:\n{results}\n\n"
        f"{cases}"
        "Rules: every number you write must appear in a result's values, copied as "
        "written or rounded. Do no arithmetic. Put the bracketed id of every result "
        "you used in cited_result_ids. If the results do not answer the question, set "
        "answerable to false, leave text empty, and say in data_needed what would be "
        "needed."
    )


# --------------------------------------------------------------------------
# internals
# --------------------------------------------------------------------------


def _question_id(text: str) -> str:
    return "q-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _without_repeats(steps: Iterable[Any], registry: ToolRegistry) -> tuple[Any, ...]:
    """The plan's steps with a repeated read dropped.

    A small model fills its plan with one call written several times. Each copy
    returns the same result, and every copy of that result goes to the composer.
    A step with a side effect is kept, because running it twice is not the same.
    """
    kept: list[Any] = []
    seen: set[str] = set()
    for step in steps:
        text = _program(step).sql
        if registry.spec(step.tool).side_effects is SideEffect.NONE and text in seen:
            continue
        seen.add(text)
        kept.append(step)
    return tuple(kept)


def _program(step: Any) -> _StepProgram:
    args = step.args.model_dump(mode="json", by_alias=True, exclude_unset=True)
    metric = getattr(step.args, "metric", None)
    return _StepProgram(
        canonical_json({"tool": step.tool, "args": args}),
        metric_refs=(metric,) if isinstance(metric, str) else (),
    )


def _record(number: int, sample: int, step: Any, outcome: VerificationOutcome) -> ToolCallRecord:
    final = json.loads(outcome.attempts[-1].sql)
    tool = str(final.get("tool", step.tool))
    args = final.get("args", step.args.model_dump(mode="json", by_alias=True))
    result = outcome.result if outcome.shippable else None
    return ToolCallRecord(
        step=number,
        sample=sample,
        tool=tool,
        args=args,
        result_id=None if result is None else result.result_id,
        verification=outcome.status,
        retries=outcome.retries,
        needed_retry=outcome.needed_retry,
        attempts=tuple(
            AttemptRecord(
                number=a.number,
                program=a.sql,
                failure=None if a.failure is None else str(a.failure),
                detail=a.detail,
            )
            for a in outcome.attempts
        ),
        note=outcome.note,
    )


def _grounding_report(verdict: GroundingVerdict) -> GroundingReport:
    return GroundingReport(
        status="pass" if verdict.passed else "refuse",
        numerals_checked=len(verdict.checked),
        unmatched=tuple(n.text for n in verdict.unmatched),
        allowance_hits=dict(verdict.allowance_hits),
        policy_version=verdict.policy_version,
        cited_result_ids=verdict.cited_result_ids,
    )


def _citation(checked: Any) -> NumberCitation:
    numeral = checked.numeral
    return NumberCitation(
        text=numeral.text,
        kind=str(numeral.kind),
        value=None if numeral.value is None else str(numeral.value),
        unit=None if numeral.unit is None else numeral.unit.canonical,
        result_ids=tuple(checked.matched),
        allowance=checked.allowance,
    )


def _why(reason: AbstainReason, problems: Sequence[str], verdict: GroundingVerdict) -> str:
    if reason is AbstainReason.GROUNDING_FAILED:
        listed = ", ".join(repr(n.text) for n in verdict.unmatched)
        return f"the draft states {listed}, which match no logged result"
    if reason is AbstainReason.VERIFICATION_FAILED:
        return "; ".join(problems) or "execution verification did not pass"
    return f"the abstention rule returned {reason}"


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


def _first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__
