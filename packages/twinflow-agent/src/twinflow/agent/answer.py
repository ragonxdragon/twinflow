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

Step 2, classify and route, runs in half. With a `context`, the pipeline sorts
the question into one route before it plans (`twinflow.agent.routing`): the
route narrows the plan schema to the tools that kind of question needs and
loads one playbook for the planner and the composer. The other half, E45's
router choosing a model tier by class, is not run.

Not run here: the model-tier router of step 2, the cache probe (step
3), the budget reservation of step 1 (`BudgetLedger` is owned by governance,
which has not landed), and the events of step 10. `Answer` carries a cost record
from `CostMeter`, which is the accounting half of step 10 without the bus.

Two seams for later work packages
---------------------------------
Self-consistency (step 6, E26e, WP-P3-12) and calibrated abstention (step 9,
E26g, WP-P3-13) are separate work packages. Each has a protocol here, and the
pipeline calls through it:

    ConsensusPolicy     how many plans to sample and which executed sample wins.
                        `SingleSample` draws one and selects it, and
                        `self_consistency.SelfConsistency` votes over several.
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
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal, Protocol, Self, get_args, runtime_checkable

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
    QueryUnanswerable,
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
from twinflow.agent.routing import AgentContext, ContextError, Route
from twinflow.agent.tools import (
    DETECTOR_SCORES,
    EXPLAIN_FINDING,
    GET_BOTTLENECK,
    GET_FINDINGS,
    GET_FLEET_HEALTH,
    GET_WORK_IN_PROCESS,
    QUERY_METRIC,
    RUN_CAPABILITY_REPORT,
    RUN_RF_WHATIF,
    RUN_WHATIF,
    BottleneckResult,
    FleetHealthResult,
    SideEffect,
    StructuredOutputAdapter,
    TimeWindow,
    ToolError,
    ToolRegistry,
    ToolUnanswerable,
    WorkInProcessResult,
)
from twinflow.agent.trace import ExecutionTrace, UnknownResult
from twinflow.schemas import canonical_json

#: The ten tools of section 5.2 and the RF what-if of docs/design/iot-fleet.md
#: section 5.24, and what each needs before the registry can offer it. A tool
#: the registry does not hold is named to the planner with its missing
#: producer, so a question that needs it abstains saying what is absent rather
#: than being answered from whatever tool happened to be registered.
DESIGNED_TOOLS: dict[str, str] = {
    "apply_change": "the L3 apply path, which is disabled by default (open question 1)",
    "compare_scenarios": "the scenario comparison runner, which has not landed",
    EXPLAIN_FINDING: "a FindingsSource over the LSS findings stream",
    GET_BOTTLENECK: "a BottleneckSource over the station states of a run",
    GET_FINDINGS: "a FindingsSource over the LSS findings stream",
    # TODO(WP-P3-19): name a FleetHealthSource here, as the lines beside this
    # one name their ports, when the demo and the eval run are next recorded.
    # The planner of both reads this line, and a cassette is keyed by the
    # prompt it answered, so a new wording misses every recorded response.
    GET_FLEET_HEALTH: "the fleet health producer, which has not landed",
    GET_WORK_IN_PROCESS: "a WorkInProcessSource over the tape of a run",
    QUERY_METRIC: "the governed metrics registry",
    RUN_CAPABILITY_REPORT: "a CapabilityEngine and an ArtifactSink",
    RUN_RF_WHATIF: "an RfWhatIfRunner over the RF model of a dock scene",
    RUN_WHATIF: "a WhatIfRunner, the scenario runner",
}

#: The most steps one plan may hold. A bound rather than a budget: the
#: `per_question` tool-call budget belongs to governance, and this keeps a
#: runaway plan from reaching it.
MAX_PLAN_STEPS = 8

#: What a metric choice emits when no governed metric measures the question.
NO_METRIC = "none"

#: How much of one result's JSON the composer sees. The numerals are listed in
#: full regardless, so a long result loses context, never a citable value.
RESULT_PREVIEW_CHARS = 4000

#: How `_verify` words a draft that holds a link. A caller that asks which
#: check stopped an answer reads this prefix and not the sentence after it.
LINK_PROBLEM = "the draft holds a link"

#: A web address by its scheme or its `www.` start, a markdown link or image,
#: and the start of any HTML tag: `<` with a tag name right after it. The tag
#: rule names no tag, so a tag nobody listed is refused like the rest. A
#: privacy placeholder such as `<LINK_A>` holds an underscore and is no tag.
_ADDRESS = re.compile(r"(?i)(?:\b[a-z][a-z0-9+.-]*://|\bwww\.)[^\s<>\"')\]]+")
_MARKUP = re.compile(r"(?i)\]\(|<[a-z][a-z0-9-]*(?=[\s/>])")

#: The most names of one list the composer is asked to write out. A longer list
#: is a listing: the composer is shown its length, and the answer that cites
#: its result carries its members as the tool returned them. A small model
#: asked to write 112 ids reached its output limit before the draft closed.
INLINE_LIST_LIMIT = 24

#: The grounding policy of a pipeline built with none. It holds each id the
#: draft writes to a string a result carried, beside every numeral: a model
#: asked which pallets were open wrote twenty ids that no result held. It
#: admits a figure echoed from the question only in a draft that also states a
#: number or an id from a result: the same model read an empty list and wrote
#: the arrival rate from the question as the count of open pallets.
ANSWER_GROUNDING = GroundingPolicy(require_logged_names=True, echo_needs_a_result=True)

#: The most drafts a composer may write again after the grounding check
#: refuses one. Each is checked like the first, so the bound limits cost and
#: not what can ship.
MAX_REDRAFTS = 2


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
    #: The answer's combined confidence is under the calibrated threshold, or
    #: the policy earned no threshold (E26g). The default
    #: `ConservativeAbstention` never returns it.
    BELOW_THRESHOLD = "below_threshold"


# --------------------------------------------------------------------------
# What the model emits
# --------------------------------------------------------------------------


class Draft(BaseModel):
    """The composer's emission: the answer text and the results it rests on.

    `facts` comes before `text`, and it is required, for the reason `steps` is
    in a plan. A constrained decoder writes the fields in this order, so the
    model copies out the values it will use before it writes a sentence, and
    the sentence is written with them in view. A small model asked for the
    text first named a station and left out the figure the question asked for.
    The facts are working notes: only `text` ships, and only `text` is held to
    the ledger.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    answerable: bool
    facts: tuple[str, ...] = Field(max_length=24)
    text: str
    cited_result_ids: tuple[str, ...] = Field(default=(), max_length=64)
    data_needed: tuple[str, ...] = Field(default=(), max_length=16)


class Listing(BaseModel):
    """A list one tool result returned, carried by an answer in full.

    `name` is the result's id and the list's path in it. `items` is the list
    as the tool returned it: no model copies a member, so none is dropped,
    reordered, or misspelled.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    result_id: str
    path: str
    items: tuple[str, ...] = Field(min_length=1)


def step_model(
    registry: ToolRegistry,
    *,
    tools: Sequence[str] | None = None,
    metrics: Sequence[str] | None = None,
    window: TimeWindow | None = None,
) -> Any:
    """The schema of one plan step: a union with one member per registered tool.

    Each member pairs a literal tool name with that tool's own args model, so
    the JSON Schema a decoder is constrained to is the registry's schema rather
    than a copy of it. The union is a plain `anyOf` rather than a discriminated
    `oneOf`, because the hosted structured-output subset is narrower than
    pydantic's and `anyOf` is the member every constrained decoder accepts.

    A `metric` argument is narrowed to the ids the registry declares. Left as a
    free string, it lets a small model write invented names until its token
    limit, and every one of them is a call that can only be refused.

    `tools` narrows the union to those registered tools, which is how a route
    keeps a plan to the tools its kind of question needs. `metrics` narrows
    the `metric` argument further, to the ids a metric choice settled on.
    `window` fixes every time-window argument to the one window a window
    choice settled on.
    """
    names = _tool_names(registry, tools)
    metric_ids = registry.metric_ids if metrics is None else tuple(metrics)
    members = [
        create_model(
            f"Step_{name}",
            __config__=ConfigDict(extra="forbid", frozen=True),
            tool=(Literal[name], ...),  # ty: ignore[invalid-type-form]
            args=(_planned_args(registry.spec(name).args_model, metric_ids, window), ...),
        )
        for name in names
    ]
    if not members:
        raise ToolError("the registry holds no tool, so there is nothing to plan over")
    return functools.reduce(operator.or_, members)


def _planned_args(
    args: type[BaseModel], metric_ids: tuple[str, ...], window: TimeWindow | None = None
) -> type[BaseModel]:
    narrowed: dict[str, Any] = {}
    if metric_ids and "metric" in args.model_fields:
        narrowed["metric"] = (Literal[metric_ids], ...)  # ty: ignore[invalid-type-form]
    if window is not None:
        fixed = _fixed_window(window)
        narrowed.update({name: (fixed, ...) for name in _window_fields(args)})
    if not narrowed:
        return args
    return create_model(args.__name__, __base__=args, **narrowed)


def _window_fields(args: type[BaseModel]) -> tuple[str, ...]:
    """The arguments of `args` that take a time window, required or optional."""
    return tuple(
        name
        for name, field in args.model_fields.items()
        if field.annotation is TimeWindow or TimeWindow in get_args(field.annotation)
    )


def _fixed_window(window: TimeWindow) -> type[BaseModel]:
    """A `TimeWindow` whose two ticks are the ticks of `window` and no others."""
    return create_model(
        "TimeWindow",
        __base__=TimeWindow,
        start_sim_ticks=(Literal[window.start_sim_ticks], ...),  # ty: ignore[invalid-type-form]
        end_sim_ticks=(Literal[window.end_sim_ticks], ...),  # ty: ignore[invalid-type-form]
    )


def _tool_names(registry: ToolRegistry, tools: Sequence[str] | None) -> tuple[str, ...]:
    if tools is None:
        return tuple(registry.names())
    return tuple(name for name in registry.names() if name in tools)


def plan_model(
    registry: ToolRegistry,
    *,
    max_steps: int = MAX_PLAN_STEPS,
    tools: Sequence[str] | None = None,
    metrics: Sequence[str] | None = None,
    window: TimeWindow | None = None,
) -> type[BaseModel]:
    """The plan schema for this registry.

    `unavailable_tools` exists only when some designed tool is unregistered,
    and its members are exactly those tools, so a planner can name what it
    lacks and cannot name anything else.

    `steps` is required and may be empty. A constrained decoder is free to skip
    an optional field, and a small model that skips this one has declined the
    question without considering a tool.

    `tools` and `max_steps` are a route's narrowing: the steps come from those
    tools alone, and no more of them than the route allows. `metrics` is a
    metric choice's narrowing of the `metric` argument, and `window` is a
    window choice's fixing of every time-window argument.
    """
    step = step_model(registry, tools=tools, metrics=metrics, window=window)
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

    `facts` holds whatever else the run supplies that a call needs, one
    sentence to an item: the stations, a path a what-if patches, how the hours
    are named. They go to the planner and to a step repair. The route choice,
    the metric choice, and the composer read the question without them.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    tick_hz: int = Field(ge=1)
    finding_kinds: tuple[str, ...] = ()
    subsystems: tuple[str, ...] = ()
    case_noun: str | None = Field(default=None, min_length=1)
    facts: tuple[str, ...] = ()

    @property
    def ticks_per_hour(self) -> int:
        return 3600 * self.tick_hz

    @property
    def hours(self) -> float:
        """How long the run lasts, in hours."""
        return (self.window.end_sim_ticks - self.window.start_sim_ticks) / self.ticks_per_hour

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
        lines.extend(self.facts)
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
    #: Whether a call that returned a result read the governed metrics layer.
    #: None when no call returned one.
    governed_metric: bool | None = None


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

    `listings` holds each list too long for the text to write out, as the
    tool returned it. Each belongs to a result in `result_ids`.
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
    listings: tuple[Listing, ...] = ()

    @model_validator(mode="after")
    def _the_two_outcomes_are_exclusive(self) -> Self:
        if self.status == "answered":
            if not (self.text or "").strip() or self.abstain_reason is not None:
                raise ValueError("an answered question carries text and no abstain reason")
        elif self.abstain_reason is None or self.text is not None:
            raise ValueError("an abstained question carries a reason and no text")
        return self

    @model_validator(mode="after")
    def _a_listing_belongs_to_a_cited_result(self) -> Self:
        if self.listings and self.status != "answered":
            raise ValueError("an abstained question carries no listing")
        for listing in self.listings:
            if listing.result_id not in self.result_ids:
                raise ValueError(
                    f"listing {listing.name} is of {listing.result_id}, a result the answer "
                    f"does not cite"
                )
        if len({listing.name for listing in self.listings}) != len(self.listings):
            raise ValueError("an answer carries a listing once")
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


class _SampleLedger:
    """The trace as the grounding check reads it, held to one sample's results."""

    def __init__(self, trace: ExecutionTrace, sample: Sample) -> None:
        self._trace = trace
        self._held = frozenset(r.result_id for r in sample.steps if r.result_id is not None)

    def numerals(self) -> Iterable[Any]:
        return (n for n in self._trace.numerals() if n.result_id in self._held)

    def identifiers(self) -> Iterable[tuple[str, str]]:
        return ((rid, text) for rid, text in self._trace.identifiers() if rid in self._held)

    def windows(self) -> Iterable[Any]:
        return (w for w in self._trace.windows() if w.result_id in self._held)


@runtime_checkable
class ConsensusPolicy(Protocol):
    """Step 6, E26e. How many samples to draw and which one wins.

    `select` receives the samples that executed without failure and returns
    the index into that sequence of the winner, or None when no cluster holds a
    majority, which abstains with `no_majority`. `agreeing` is how many of them
    stand with the winner, or with the largest cluster when none won, and it is
    what the answer reports as its agreement. `nonce` is what tells one
    sample's plan request from another's: None sends the request a single
    sample sends. `twinflow.agent.self_consistency.SelfConsistency` is the
    policy that clusters executed results.
    """

    @property
    def samples(self) -> int:
        """Return how many plans to draw for one question."""

    def select(self, candidates: Sequence[Sample]) -> int | None:
        """Return the index of the winning sample, or None when none wins."""

    def agreeing(self, candidates: Sequence[Sample]) -> int:
        """Return how many candidates share the largest cluster."""

    def nonce(self, question_id: str, index: int) -> str | None:
        """Return the nonce of one sample's plan request, or None for none."""


class SingleSample:
    """n = 1: one plan, executed once, selected. No vote, so no agreement claim."""

    @property
    def samples(self) -> int:
        return 1

    def select(self, candidates: Sequence[Sample]) -> int | None:
        if len(candidates) != 1:
            raise ValueError(f"SingleSample draws one sample and was given {len(candidates)}")
        return 0

    def agreeing(self, candidates: Sequence[Sample]) -> int:
        return len(candidates)

    def nonce(self, question_id: str, index: int) -> str | None:
        return None


@runtime_checkable
class AbstentionRule(Protocol):
    """Step 9, E26g. Ship or abstain from the confidence signals.

    Returns None to ship, or the reason to abstain.
    `twinflow.agent.abstention.CalibratedAbstention` is the rule that reads a
    calibrated threshold from `configs/abstention_policy.json`. A rule may also
    hold `why(signals)`, the sentence its `below_threshold` abstention carries.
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
    SchemaViolation for an argument the registry would not bind. A tool that
    says its source does not hold the value is raised as `QueryUnanswerable`,
    which the loop does not retry.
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
        except ToolUnanswerable as error:
            raise QueryUnanswerable(str(error)) from None
        except ToolError as error:
            raise QueryRefused(str(error)) from None
        entry = self._trace.get(rid)
        scalars = {n.path: n.value for n in entry.numerals}
        return _StepResult(rid, tool, result.value, scalars)


@dataclass(frozen=True)
class _Routed:
    """One route over one registry: its tools, and the schemas narrowed to them.

    `metric` is set once a metric choice has settled the one metric the
    question asks for, and the schemas then hold that id alone. `window` is
    set once a window choice has settled the part of the run the question asks
    about, and every time-window argument then holds that window alone.
    """

    route: Route
    tools: tuple[str, ...]
    plan: type[BaseModel]
    step: type[BaseModel]
    metric: str | None = None
    window: TimeWindow | None = None


def _routed(
    route: Route,
    registry: ToolRegistry,
    metric: str | None = None,
    window: TimeWindow | None = None,
) -> _Routed:
    if route.max_steps > MAX_PLAN_STEPS:
        raise ContextError(
            f"route {route.id!r} allows {route.max_steps} steps, and no plan holds more "
            f"than {MAX_PLAN_STEPS}"
        )
    tools = route.tools_among(registry.names())
    metrics = None if metric is None else (metric,)
    return _Routed(
        route=route,
        tools=tools,
        plan=plan_model(
            registry, max_steps=route.max_steps, tools=tools, metrics=metrics, window=window
        ),
        step=create_model(
            "CorrectedStep",
            __config__=ConfigDict(extra="forbid", frozen=True),
            step=(step_model(registry, tools=tools, metrics=metrics, window=window), ...),
        ),
        metric=metric,
        window=window,
    )


class AnswerPipeline:
    """Section 5.1, steps 4 through 9, over one registry and one model adapter.

        pipeline = AnswerPipeline(registry=registry, adapter=adapter)
        answer = pipeline("How many high-severity findings in the first hour?")

    Satisfies `QuestionAnswerer`. `adapter` must own the model call (see the
    module docstring). `tier` is the autonomy tier the session holds; the
    registry refuses a call above it, and the refusal is a repairable failure
    that ends in `tier_refused` if no allowed call replaces it. `run` is what the
    planner is told about the recorded run, and a question about one needs it.

    `context` turns on routing. The question is sorted into one of the
    context's routes first, and the plan, any step repair, and the answer are
    then made with that route's tools and playbook. A route whose tools the
    registry does not all hold is not offered. Without a context every question
    is planned over every registered tool.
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
        max_redrafts: int = 1,
        plausibility: Mapping[str, ResultPlausibilityBand] | None = None,
        consensus: ConsensusPolicy | None = None,
        abstention: AbstentionRule | None = None,
        price_book: PriceBook | None = None,
        usage: UsageRelay | None = None,
        run: RunContext | None = None,
        context: AgentContext | None = None,
    ) -> None:
        self._registry = registry
        self._run = run
        self._run_facts = "" if run is None else run.render()
        self._case_line = "" if run is None else run.case_line()
        self._adapter = adapter
        self._tier = tier
        self._model_label = model_label
        self._grounding = grounding or ANSWER_GROUNDING
        self._max_repair_retries = max_repair_retries
        self._max_schema_retries = max_schema_retries
        if not 0 <= max_redrafts <= MAX_REDRAFTS:
            raise ValueError(f"max_redrafts is {max_redrafts}; the bound is 0 to {MAX_REDRAFTS}")
        self._max_redrafts = max_redrafts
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
        self._routes: dict[str, _Routed] = {}
        self._narrowed: dict[tuple[str, str | None, TimeWindow | None], _Routed] = {}
        self._fallback = ""
        self._route_choice: type[BaseModel] | None = None
        self._route_choices: dict[tuple[str, ...], type[BaseModel]] = {}
        self._metric_choice: type[BaseModel] | None = None
        if context is not None and registry.metric_ids:
            self._metric_choice = create_model(
                "MetricChoice",
                __config__=ConfigDict(extra="forbid", frozen=True),
                metric=(Literal[(*registry.metric_ids, NO_METRIC)], ...),  # ty: ignore[invalid-type-form]
            )
        self._window_choice: type[BaseModel] | None = None
        if context is not None and run is not None:
            # `time_words` comes first for the reason `asks_for` does below.
            self._window_choice = create_model(
                "WindowChoice",
                __config__=ConfigDict(extra="forbid", frozen=True),
                time_words=(str, Field(max_length=120)),
                whole_run=(bool, ...),
                start_hour=(float, Field(ge=0)),
                end_hour=(float, Field(ge=0)),
            )
        if context is not None:
            self._routes = {
                route.id: _routed(route, registry) for route in context.offered(registry.names())
            }
            self._fallback = context.fallback.id
            self._route_choice = self._choice_among(tuple(self._routes))

    def _choice_among(self, route_ids: tuple[str, ...]) -> type[BaseModel]:
        """The route choice over `route_ids`, built once per set. A question
        that says none of a route's words is sorted over the routes left, and
        the schema holds those alone."""
        if route_ids not in self._route_choices:
            # `asks_for` comes first for the reason `facts` does in a Draft:
            # the model says what the question asks for before it names a
            # route, and names the route with that in view.
            self._route_choices[route_ids] = create_model(
                "RouteChoice",
                __config__=ConfigDict(extra="forbid", frozen=True),
                asks_for=(str, Field(max_length=160)),
                route=(Literal[route_ids], ...),  # ty: ignore[invalid-type-form]
            )
        return self._route_choices[route_ids]

    def _narrow(
        self, held: _Routed, *, metric: str | None = None, window: TimeWindow | None = None
    ) -> _Routed:
        """`held` with its schemas narrowed to one metric, one window, or both,
        keeping what an earlier choice settled. Built once per combination."""
        key = (held.route.id, metric or held.metric, window or held.window)
        if key not in self._narrowed:
            self._narrowed[key] = _routed(held.route, self._registry, key[1], key[2])
        return self._narrowed[key]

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
        self.agreeing = 0
        self.routed: _Routed | None = None
        self.route_notes: list[str] = []
        self.offered: dict[str, Listing] = {}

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
        drawn = self.p._consensus.samples
        chosen = self.p._consensus.select(samples)
        agreeing = self.agreeing = self.p._consensus.agreeing(samples)
        if drawn > 1:
            self.route_notes.append(
                f"samples: {drawn} drawn, {len(samples)} executed, {agreeing} agree"
            )
        if chosen is None:
            raise _Abstain(
                AbstainReason.NO_MAJORITY,
                f"no executed result held a majority: the largest group of agreeing samples "
                f"held {agreeing} of the {drawn} drawn",
            )
        sample = samples[chosen]
        self._awaiting_check(sample)

        # The trace holds what every sample executed. An answer is written
        # from the winner, so only the winner's results ground it.
        ledger: Any = self.trace if len(samples) == 1 else _SampleLedger(self.trace, sample)
        checker = GroundingChecker(ledger, self.p._grounding)
        draft = self._written(sample)
        verdict = checker.check(draft.text, question=self.question)
        for _ in range(self.p._max_redrafts):
            if verdict.passed:
                break
            # The composer reads what the check refused and writes again. The
            # new draft meets the same check, so a redraft ships nothing the
            # first draft could not have.
            refused = _ungrounded(verdict)
            self.route_notes.append(
                "redraft: the draft before stated "
                + ", ".join(repr(text) for text in refused)
                + ", which no result holds"
            )
            self.draft_retries += 1
            draft = self._written(sample, refused)
            verdict = checker.check(draft.text, question=self.question)
        problems = self._verify(sample, draft)
        self.verification = VerificationReport(passed=not problems, problems=problems)
        self.grounding = _grounding_report(verdict)
        results = sum(1 for r in sample.steps if r.result_id is not None)
        self.signals = AnswerSignals(
            samples=drawn,
            agreeing_samples=agreeing,
            tool_results=results,
            repair_retries=self._retries(),
            verification_passed=self.verification.passed,
            grounding_passed=verdict.passed,
            governed_metric=self._governed_metric(),
        )
        reason = self.p._abstention.decide(self.signals)
        if reason is not None:
            why = getattr(self.p._abstention, "why", None)
            if reason is AbstainReason.BELOW_THRESHOLD and why is not None:
                raise _Abstain(reason, str(why(self.signals)))
            raise _Abstain(reason, _why(reason, problems, verdict))
        cited = set(verdict.cited_result_ids) | set(self.trace.cite(draft.cited_result_ids))
        return self._build(
            status="answered",
            text=draft.text,
            numbers=tuple(_citation(c) for c in verdict.checked),
            result_ids=tuple(sorted(cited)),
            notes=tuple(r.note for r in sample.steps if r.note),
            # A long list rides on the answer that cites its result. No model
            # chooses to attach it, so none can leave it off.
            listings=tuple(
                listing for listing in self.offered.values() if listing.result_id in cited
            ),
        )

    # -- plan and execute ----------------------------------------------------

    def _sample(self, index: int) -> Sample:
        plan = self._plan_once(self.p._consensus.nonce(self.question_id, index))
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
                if outcome.unanswerable:
                    raise _Abstain(
                        reason,
                        f"step {number} ({record.tool}) was refused, and no rewritten call "
                        f"can answer it: {last.detail}",
                        (f"{record.tool}: a source that holds the value asked for",),
                    )
                raise _Abstain(
                    reason,
                    f"step {number} ({record.tool}) failed after {outcome.retries} repair "
                    f"retries: {last.detail}",
                    (f"{record.tool}: a call that succeeds at tier {self.p._tier}",),
                )
        return Sample(index, tuple(records), tuple(outcomes))

    def _route(self) -> _Routed | None:
        """The route this question takes, chosen once a turn. None when the
        pipeline holds no context."""
        if not self.p._routes:
            return None
        if self.routed is None:
            held = self.p._routes[self._choose()]
            for choice in held.route.choose:
                settle = self._settle_metric if choice == "metric" else self._settle_window
                held = settle(held)
            self.routed = held
        return self.routed

    def _settle_metric(self, held: _Routed) -> _Routed:
        """Choose the one metric the question asks for.

        The choice is a call of its own because a small model picks the right
        metric from a list of titles when that is all it is asked, and picks a
        neighbor when the choice sits inside a plan. A choice that does not
        validate leaves every metric open, which is the route without this
        step.
        """
        model = self.p._metric_choice
        takes_metric = any(
            "metric" in self.p._registry.spec(name).args_model.model_fields for name in held.tools
        )
        if model is None or not takes_metric:
            return held
        try:
            choice, retries = self._structured(
                model, _metric_prompt(self.question, self.p._registry)
            )
        except _Rejected as rejected:
            self.plan_retries += rejected.retries
            self.route_notes.append(
                f"metric: not chosen, because the choice did not validate: {rejected.detail}"
            )
            return held
        self.plan_retries += retries
        self.route_notes.append(f"metric: {choice.metric}")
        if choice.metric == NO_METRIC:
            raise _Abstain(
                AbstainReason.NO_TOOL_RESULT,
                "no governed metric measures what the question asks for",
                ("a governed metric for the figure the question asks for",),
            )
        return self.p._narrow(held, metric=str(choice.metric))

    def _settle_window(self, held: _Routed) -> _Routed:
        """Read the part of the run the question asks about.

        A call of its own for the reason the metric has one: asked for a whole
        plan, a small model writes the whole-run window whatever hours the
        question names, and a question about an hour the run never reached
        comes back answered. A window that reaches past the run's end is
        declined here, since no call could read it. A reading that does not
        validate leaves the window to the planner.
        """
        run = self.p._run
        model = self.p._window_choice
        takes_window = any(
            _window_fields(self.p._registry.spec(name).args_model) for name in held.tools
        )
        if run is None or model is None or not takes_window:
            return held
        try:
            choice, retries = self._structured(model, _window_prompt(self.question, run))
        except _Rejected as rejected:
            self.plan_retries += rejected.retries
            self.route_notes.append(
                f"window: not chosen, because the choice did not validate: {rejected.detail}"
            )
            return held
        self.plan_retries += retries
        first, last = float(choice.start_hour), float(choice.end_hour)
        if choice.whole_run or (first, last) == (0.0, run.hours):
            self.route_notes.append("window: the whole run")
            return self.p._narrow(held, window=run.window)
        if last <= first:
            self.route_notes.append(
                f"window: not chosen, because hours {first:g} to {last:g} is not a window"
            )
            return held
        self.route_notes.append(f"window: hours {first:g} to {last:g}")
        if last > run.hours:
            raise _Abstain(
                AbstainReason.NO_TOOL_RESULT,
                f"the question asks about hours {first:g} to {last:g} of the run, and the "
                f"run ends at hour {run.hours:g}",
                ("a run that covers the hours the question asks about",),
            )
        start = run.window.start_sim_ticks
        window = TimeWindow(
            start_sim_ticks=start + round(first * run.ticks_per_hour),
            end_sim_ticks=start + round(last * run.ticks_per_hour),
        )
        return self.p._narrow(held, window=window)

    def _choose(self) -> str:
        """Ask the model which route fits. A choice that does not validate
        takes the fallback route, which plans over every tool, so a router
        that fails costs the narrowing and never the answer."""
        fallback = self.p._fallback
        fitting = [h.route for h in self.p._routes.values() if h.route.fits(self.question)]
        if len(fitting) <= 1 or self.p._route_choice is None:
            return fallback
        prompt = _route_prompt(self.question, fitting)
        try:
            choice, retries = self._structured(
                self.p._choice_among(tuple(route.id for route in fitting)), prompt
            )
        except _Rejected as rejected:
            self.plan_retries += rejected.retries
            self.route_notes.append(
                f"route: {fallback}, because the route choice did not validate: {rejected.detail}"
            )
            return fallback
        self.plan_retries += retries
        self.route_notes.append(f"route: {choice.route}")
        return str(choice.route)

    def _plan_once(self, nonce: str | None = None) -> Any:
        routed = self._route()
        prompt = _plan_prompt(
            self.question, self.p._registry, self.p._tier, self.p._run_facts, routed
        )
        if nonce is not None:
            # One of several plans drawn for a vote. The model path is
            # deterministic, so the nonce is what makes this request differ
            # from the one before it.
            prompt += f"\n\nSample nonce: {nonce}"
        try:
            plan, retries = self._structured(
                self.p._plan if routed is None else routed.plan, prompt
            )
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
            routed = self.routed
            prompt = _step_repair_prompt(
                self.question, self.p._registry, self.p._tier, self.p._run_facts, repair, routed
            )
            try:
                repaired, retries = self._structured(
                    self.p._step if routed is None else routed.step, prompt
                )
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

    def _written(self, sample: Sample, refused: Sequence[str] = ()) -> Draft:
        """A draft that says it answers the question and holds words. Any
        other draft is the abstention it stands for."""
        draft = self._compose(sample, refused)
        if not draft.answerable:
            raise _Abstain(
                AbstainReason.INSUFFICIENT_DATA,
                "the results that came back do not answer the question",
                draft.data_needed,
            )
        if not draft.text.strip():
            # A draft marked answerable with nothing written is a composer that
            # declined without saying so. Shipped, it is an answer of no words.
            raise _Abstain(
                AbstainReason.INSUFFICIENT_DATA,
                "the composer wrote no answer from the results that came back",
                draft.data_needed,
            )
        return draft

    def _compose(self, sample: Sample, refused: Sequence[str] = ()) -> Draft:
        guide = "" if self.routed is None else self.routed.route.answer
        self.offered = _listings(self.trace, sample)
        prompt = _compose_prompt(
            self.question, self.trace, sample, self.p._case_line, guide, self.offered
        )
        if refused:
            prompt = f"{prompt}\n\n{_redraft_note(refused)}"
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
        held = {record.result_id for record in sample.steps}
        for record in sample.steps:
            if record.result_id is None:
                problems.append(f"step {record.step} ({record.tool}) shipped no result")
        for rid in sorted(set(draft.cited_result_ids)):
            try:
                self.trace.cite([rid])
            except UnknownResult as error:
                problems.append(f"the draft cites {rid}: {error.args[0]}")
                continue
            if rid not in held:
                problems.append(
                    f"the draft cites {rid}, a result of a sample the answer is not written from"
                )
        problems.extend(links_in(draft.text, question=self.question))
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

    def _governed_metric(self) -> bool | None:
        """Whether a call that returned a result read the governed metrics layer."""
        returned = [r for r in self.records if r.result_id is not None]
        return any(r.tool == QUERY_METRIC for r in returned) if returned else None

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
        listings: tuple[Listing, ...] = (),
    ) -> Answer:
        signals = self.signals or AnswerSignals(
            samples=self.p._consensus.samples,
            agreeing_samples=self.agreeing,
            tool_results=sum(1 for r in self.records if r.result_id is not None),
            repair_retries=self._retries(),
            verification_passed=None if self.verification is None else self.verification.passed,
            grounding_passed=None if self.grounding is None else self.grounding.status == "pass",
            governed_metric=self._governed_metric(),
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
            notes=(*self.route_notes, *notes),
            listings=listings,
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


def _catalog(registry: ToolRegistry, tier: AutonomyTier, routed: _Routed | None = None) -> str:
    lines = []
    for name in registry.names() if routed is None else routed.tools:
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


def _metrics(registry: ToolRegistry, routed: _Routed | None = None) -> str:
    """The governed metrics, when a tool in play takes one. The plan schema
    already holds the ids. This says what each id measures."""
    names = registry.names() if routed is None else routed.tools
    takes_metric = any("metric" in registry.spec(n).args_model.model_fields for n in names)
    if not registry.metric_lines or not takes_metric:
        return ""
    if routed is not None and routed.metric is not None:
        chosen = [line for line in registry.metric_lines if line.startswith(f"{routed.metric}:")]
        return "\n\nThe metric this question asks for:\n" + "\n".join(f"- {c}" for c in chosen)
    listed = "\n".join(f"- {line}" for line in registry.metric_lines)
    return (
        "\n\nMetrics. Each line is a metric id, what it measures, its unit, and what it "
        f"may be filtered or sliced by:\n{listed}"
    )


def _window(routed: _Routed | None) -> str:
    """The window a window choice settled, said in the plan prompt. The schema
    already holds its ticks. This says why they are the only ones."""
    if routed is None or routed.window is None:
        return ""
    return (
        f"\n\nThe window this question asks about: start_sim_ticks "
        f"{routed.window.start_sim_ticks} to end_sim_ticks {routed.window.end_sim_ticks}."
    )


def _window_prompt(question: str, run: RunContext) -> str:
    hours = f"{run.hours:g}"
    return (
        "Read which part of a run a question about a warehouse digital twin asks about. "
        "Do not answer the question.\n\n"
        f"Question: {question}\n\n"
        f"The run lasts {hours} hours, counted from hour 0 at its start to hour {hours} "
        "at its end.\n\n"
        "First copy into time_words the words of the question that name a time, or write "
        "none. Set whole_run to true when the question asks about the whole run or the "
        "whole shift, or names no time. Otherwise set whole_run to false and give "
        "start_hour and end_hour, counted from the start of the run. The first hour is "
        "0 to 1. The third hour is 2 to 3. Between hour 2 and hour 4 is 2 to 4. When "
        f"whole_run is true, start_hour is 0 and end_hour is {hours}."
    )


def _playbook(routed: _Routed | None) -> str:
    if routed is None:
        return ""
    return f"\n\nHow to plan this kind of question:\n{routed.route.plan}"


def _metric_prompt(question: str, registry: ToolRegistry) -> str:
    listed = "\n".join(f"- {line}" for line in registry.metric_lines)
    return (
        "Pick the governed metric a question about a warehouse digital twin asks for. "
        "Do not answer the question.\n\n"
        f"Question: {question}\n\n"
        f"Metrics, each with what it measures:\n{listed}\n\n"
        "Emit the id of the one metric whose title names the figure the question asks "
        f"for, or the figure it compares by. Emit {NO_METRIC} if no title names it."
    )


def _route_prompt(question: str, routes: Sequence[Route]) -> str:
    listed = "\n".join(
        f"- {route.id}: {route.when}" + (f" Example: {route.example}" if route.example else "")
        for route in routes
    )
    return (
        "Sort a question about a warehouse digital twin into one route. Do not answer "
        "the question.\n\n"
        f"Question: {question}\n\n"
        f"Routes:\n{listed}\n\n"
        "First write in asks_for, in a few words, what the question asks for. When the "
        "question picks out the one with the most or the least of something, keep those "
        "words. Then emit the id of the route whose description fits that."
    )


def _plan_prompt(
    question: str,
    registry: ToolRegistry,
    tier: AutonomyTier,
    run: str,
    routed: _Routed | None = None,
) -> str:
    return (
        "You plan tool calls that answer a question about a warehouse digital twin. "
        "You never compute a number yourself: every number in the answer must come from "
        "a tool result.\n\n"
        f"Question: {question}\n\n"
        f"Your autonomy tier: {tier}.\n\n"
        f"{run}"
        f"Tools:\n{_catalog(registry, tier, routed)}"
        f"{_unavailable(registry)}"
        f"{_metrics(registry, routed)}"
        f"{_window(routed)}"
        f"{_playbook(routed)}\n\n"
        "Emit a plan: the ordered steps, each a tool and its arguments. If no tool can "
        "answer, emit no steps and say in data_needed what data would be needed."
    )


def _step_repair_prompt(
    question: str,
    registry: ToolRegistry,
    tier: AutonomyTier,
    run: str,
    repair: RepairMessage,
    routed: _Routed | None = None,
) -> str:
    return (
        "A tool call planned for this question failed.\n\n"
        f"Question: {question}\n\n"
        f"Your autonomy tier: {tier}.\n\n"
        f"{run}"
        f"Tools:\n{_catalog(registry, tier, routed)}"
        f"{_metrics(registry, routed)}"
        f"{_window(routed)}"
        f"{_playbook(routed)}\n\n"
        f"{repair.render()}\n\n"
        "Emit one corrected step: a tool and its arguments."
    )


def _compose_prompt(
    question: str,
    trace: ExecutionTrace,
    sample: Sample,
    cases: str,
    guide: str = "",
    listings: Mapping[str, Listing] | None = None,
) -> str:
    playbook = f"How to answer this kind of question:\n{guide}\n\n" if guide else ""
    offered = listings or {}
    blocks = []
    earlier: list[tuple[str, Any]] = []
    for record in sample.steps:
        if record.result_id is None:
            continue
        entry = trace.get(record.result_id)
        names = _row_names(entry.value, earlier)
        earlier.append((record.result_id, entry.value))
        lines = [
            (n.path, f"  {n.path}{names.get(n.path, '')} = {n.value}{_unit_suffix(n.unit)}")
            for n in entry.numerals
        ]
        in_words = _in_words(entry.value)
        if in_words:
            lines = sorted([*lines, *in_words])
        values = "\n".join(line for _, line in lines)
        body = canonical_json(_listed_apart(_jsonable(entry.value), record.result_id, offered))
        if len(body) > RESULT_PREVIEW_CHARS:
            body = body[:RESULT_PREVIEW_CHARS] + " ...(truncated)"
        blocks.append(
            f"[{record.result_id}] {record.tool}\nValues:\n{values or '  (none)'}\nResult: {body}"
        )
    results = "\n\n".join(blocks)
    if offered:
        lines = "\n".join(
            f"  [{name}] {len(listing.items)} items, first {_one_line(listing.items[0])}, "
            f"last {_one_line(listing.items[-1])}"
            for name, listing in offered.items()
        )
        results += (
            "\n\nListings, each a list too long to write out and attached to the answer "
            f"in full:\n{lines}"
        )
    return (
        "Write the answer to a question about a warehouse digital twin from the tool "
        "results below and nothing else.\n\n"
        f"Question: {question}\n\n"
        f"Results:\n{results}\n\n"
        f"{cases}"
        f"{playbook}"
        "Rules: first fill facts with each value the answer needs, one to an item, "
        "copied from a Values line with the name it belongs to. Then write text from "
        "those facts. Every number you write must appear in a result's values, copied as "
        "written or rounded. Do no arithmetic. Put the bracketed id of every result "
        "you used in cited_result_ids. Answer every part of the question: when it asks "
        "for a figure, state the figure, and not only the name of the thing it belongs "
        "to. If the results do not answer the question, set "
        "answerable to false, leave text empty, and say in data_needed what would be "
        "needed."
        f"{LISTING_RULE if offered else ''}"
    )


#: What the composer is told when a result holds a list too long to write out.
LISTING_RULE = (
    " A listing is attached in full to an answer that cites its result. When the answer "
    "is the members of a listing, say in text how many members it has and that they are "
    "listed with the answer. Do not write the members out, and do not write the "
    "listing's bracketed name: the listing replaces any instruction to write every member."
)


def links_in(text: str, *, question: str = "") -> tuple[str, ...]:
    """One problem for each link in an answer's text that the question does not hold.

    An answer cites a result by its bracketed id and has no reason to point
    anywhere else. A tool result can hold text somebody outside the run wrote,
    and a link copied from it sends the reader to a page of that writer's
    choosing, or carries a value out in its address when a client renders an
    image. A web address the question itself holds is the asker's own and
    passes. Markup never passes: a markdown link shows one thing and points at
    another, and an HTML tag is something a client may render or run. An
    answer is plain text, so `<` followed at once by a word reads as a tag,
    whatever the word is.
    """
    addresses = (found.group(0).rstrip(".,;:!?") for found in _ADDRESS.finditer(text))
    problems = [
        f"{LINK_PROBLEM}, {address!r}, which the question does not hold"
        for address in addresses
        if address not in question
    ]
    markup = _MARKUP.search(text)
    if markup is not None:
        problems.append(f"{LINK_PROBLEM} written as markup, {markup.group(0)!r}")
    return tuple(problems)


def _one_line(name: object) -> str:
    """A name as a prompt line writes it.

    A name is one line of printable text and is written as it stands. One that
    holds a line break or any other character that does not print is written as
    its JSON string, so what follows the break stays inside the quotes and never
    starts a line of its own. A name comes from a result, and a result can hold
    text somebody outside the run wrote.
    """
    text = str(name)
    return text if text.isprintable() else json.dumps(text)


def _listings(trace: ExecutionTrace, sample: Sample) -> dict[str, Listing]:
    """Every list of names in the sample's results that is too long to write
    out, by its name: the result's id and the list's path in it."""
    found: dict[str, Listing] = {}
    for record in sample.steps:
        if record.result_id is None:
            continue
        value = _jsonable(trace.get(record.result_id).value)
        for path, items in _long_lists(value, ""):
            name = f"{record.result_id}.{path}"
            found[name] = Listing(name=name, result_id=record.result_id, path=path, items=items)
    return found


def _long_lists(value: Any, path: str) -> Iterable[tuple[str, tuple[str, ...]]]:
    """Each list of more than `INLINE_LIST_LIMIT` strings, by its ledger path."""
    if isinstance(value, Mapping):
        for key, inner in value.items():
            yield from _long_lists(inner, f"{path}.{key}" if path else str(key))
    elif isinstance(value, (list, tuple)):
        if len(value) > INLINE_LIST_LIMIT and all(isinstance(item, str) for item in value):
            yield path, tuple(value)
            return
        for index, inner in enumerate(value):
            yield from _long_lists(inner, f"{path}[{index}]")


def _listed_apart(
    value: Any, result_id: str, listings: Mapping[str, Listing], path: str = ""
) -> Any:
    """A result as the composer reads it: each listing replaced by its length
    and its name, so the members are not in the prompt to be copied."""
    if not listings:
        return value
    listing = listings.get(f"{result_id}.{path}")
    if listing is not None:
        return f"{len(listing.items)} items, in listing [{listing.name}]"
    if isinstance(value, Mapping):
        return {
            key: _listed_apart(inner, result_id, listings, f"{path}.{key}" if path else str(key))
            for key, inner in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _listed_apart(inner, result_id, listings, f"{path}[{index}]")
            for index, inner in enumerate(value)
        ]
    return value


def _row_names(value: Any, earlier: Sequence[tuple[str, Any]] = ()) -> dict[str, str]:
    """The member each row value belongs to and its rank, by the value's ledger
    path. A row's value and its member sit apart in the result, and a small
    model asked for the member with the highest value named one and dropped the
    other. The rows come highest value first, and the same model, asked to list
    them in that order, listed them backwards until each row said its rank. A
    bottleneck result's scores are named by their station, and the first
    station is marked as the bottleneck. A work-in-process result's total says
    what it counts. A fleet health result's score is named by its device and
    the device's state, a rating by its device and failure mode, and a time to
    detect by its fault class.

    `earlier` is the results that ran before this one, by id. A question
    that asks for a figure about the highest member of another metric gets
    two results over the same members, each in its own order. The same model
    read the first row of both, so a row here also says where its member
    stands in each earlier result that ranks the same members."""
    names: dict[str, str] = {}
    if isinstance(value, BottleneckResult):
        for index, load in enumerate(value.stations):
            name = f" ({_one_line(load.station)}{', the bottleneck' if index == 0 else ''})"
            names.update({f"stations[{index}].{score}": name for score in DETECTOR_SCORES.values()})
        return names
    if isinstance(value, WorkInProcessResult):
        return {"total": " (units in the system)"}
    if isinstance(value, FleetHealthResult):
        return _fleet_names(value)
    rows = tuple(getattr(value, "rows", None) or ())
    standings = _standings_elsewhere(rows, earlier)
    for index, row in enumerate(rows):
        members = getattr(row, "members", None)
        if not members:
            continue
        rank = f"rank {index + 1} of {len(rows)}"
        if len(rows) > 1 and index in (0, len(rows) - 1):
            rank += ", highest" if index == 0 else ", lowest"
        elsewhere = standings.get(tuple(str(m) for m in members), "")
        if elsewhere:
            rank = f"here {rank}"
        names[f"rows[{index}].value"] = (
            f" ({', '.join(_one_line(m) for m in members)}, {elsewhere}{rank})"
        )
    return names


def _fleet_names(value: FleetHealthResult) -> dict[str, str]:
    """What each number of a fleet health result is about, by its ledger path.

    A fleet's rows hold one score and several ratings for each device, and two
    devices can hold the same failure mode. A number shown without its device
    is one a composer can attach to the wrong row.
    """
    names: dict[str, str] = {}
    for index, device in enumerate(value.devices):
        names[f"devices[{index}].health_score"] = (
            f" ({_one_line(device.device_id)}, {_one_line(device.lifecycle_state)}"
            f"{', the lowest score' if index == 0 and len(value.devices) > 1 else ''})"
        )
        for at, mode in enumerate(device.active_modes):
            about = f" ({_one_line(device.device_id)}, {_one_line(mode.mode_id)})"
            names.update(
                {
                    f"devices[{index}].active_modes[{at}].{part}": about
                    for part in ("severity", "occurrence", "detection", "rpn", "confidence")
                }
            )
    for index, row in enumerate(value.detection):
        names.update(
            {
                f"detection[{index}].{part}": f" ({_one_line(row.fault_class)})"
                for part in type(row).model_fields
                if part != "fault_class"
            }
        )
    return names


def _in_words(value: Any) -> tuple[tuple[str, str], ...]:
    """A Values line for what a result holds that no numeral says, by ledger
    path. A work-in-process result with no unit holds an empty list, and a
    small model shown `[]` beside a total of 0 wrote the arrival rate from the
    question as the count of open pallets. The empty list is said in words."""
    if isinstance(value, WorkInProcessResult) and not value.unit_ids:
        return (("unit_ids", "  unit_ids = empty: the list holds no unit"),)
    return ()


def _members_in_order(value: Any) -> tuple[tuple[str, ...], ...]:
    """The member of each row of a sliced result, in the result's order."""
    rows = tuple(getattr(value, "rows", None) or ())
    return tuple(tuple(str(m) for m in (getattr(row, "members", None) or ())) for row in rows)


def _standings_elsewhere(
    rows: Sequence[Any], earlier: Sequence[tuple[str, Any]]
) -> dict[tuple[str, ...], str]:
    """What each earlier result that ranks the same members says of a member:
    that it is that result's highest, or its lowest. Empty for a result with
    one row, and for an earlier result over other members."""
    here = tuple(tuple(str(m) for m in (getattr(row, "members", None) or ())) for row in rows)
    if len(here) < 2 or not all(here):
        return {}
    notes: dict[tuple[str, ...], str] = {}
    for result_id, value in earlier:
        theirs = _members_in_order(value)
        if sorted(theirs) != sorted(here):
            continue
        notes[theirs[0]] = notes.get(theirs[0], "") + f"the highest of [{result_id}], "
        notes[theirs[-1]] = notes.get(theirs[-1], "") + f"the lowest of [{result_id}], "
    return notes


def _unit_suffix(unit: str | None) -> str:
    """The unit as the composer reads it. The dimensionless unit is spelled
    `1`, and `4480 1` reads as two numbers. A rate is spelled `1/hour`, and a
    small model that copied `560.0 1/hour` into its answer stated a `1` no
    result holds, so a rate reads `per hour`."""
    if not unit or unit == "1":
        return ""
    if unit.startswith("1/") and len(unit) > 2:
        return f" per {unit[2:]}"
    return f" {unit}"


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


def _ungrounded(verdict: GroundingVerdict) -> tuple[str, ...]:
    """What the draft writes that no result holds: its unmatched numerals,
    then the ids no result carried."""
    numerals = tuple(n.text for n in verdict.unmatched)
    return numerals + tuple(name.text for name in verdict.unlogged_names)


def _grounding_report(verdict: GroundingVerdict) -> GroundingReport:
    return GroundingReport(
        status="pass" if verdict.passed else "refuse",
        numerals_checked=len(verdict.checked),
        unmatched=_ungrounded(verdict),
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


def _redraft_note(refused: Sequence[str]) -> str:
    """What the composer is told when the grounding check refused its draft."""
    listed = ", ".join(repr(text) for text in refused)
    return (
        f"A draft of this answer was refused. It states {listed}, and no result above "
        f"holds that. Write the answer again. State a number or an id only as a result "
        f"above writes it, and leave out a count or a total that no result holds. If the "
        f"results do not answer the question, set answerable to false."
    )


def _why(reason: AbstainReason, problems: Sequence[str], verdict: GroundingVerdict) -> str:
    if reason is AbstainReason.GROUNDING_FAILED:
        listed = ", ".join(repr(text) for text in _ungrounded(verdict))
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
