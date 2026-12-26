"""The agent tool surface, schema-constrained (requirement 7, E26d, ARCH-5).

docs/design/ai-layer.md sections 3.3 and 5.2 own the shape here: a `ToolSpec`
carries an args model, a result model, a minimum autonomy tier, a declared
side-effect class, and a simulation budget where it runs experiments. This
module ships that registry and eight of the ten tools: `query_metric`, the
four Phase 2 adds, `get_findings`, `explain_finding`, `run_capability_report`,
and `run_whatif`, then `get_bottleneck`, `get_fleet_health`, and
`get_work_in_process`. It also ships `run_rf_whatif`, which section 5.24 of
docs/design/iot-fleet.md names. Each reads its producer through a port
declared here (`MetricValueSource`, `FindingsSource`, `IncidentMemory`,
`CapabilityEngine`, `ArtifactSink`, `WhatIfRunner`, `BottleneckSource`,
`FleetHealthSource`, `WorkInProcessSource`, `RfWhatIfRunner`),
because the run and the statistics that produce their numbers live in sibling
domain packages this one may not import (A1.3). An apps-layer package composes
the real producers.

What E26d actually requires
---------------------------
The accuracy stack's structured-output layer says a malformed tool call is
impossible by construction, not merely discouraged. Three things make that true
here rather than aspirational.

    1. Constructing a `ToolCall` is the validation. There is no second path that
       stores raw arguments and checks them later, so an unvalidated call is not
       a state this module can be in.
    2. `ToolRegistry.register` refuses an args model that tolerates unknown keys.
       Without that, a misspelled argument would be silently dropped and the
       tool would answer a question nobody asked, which is the failure mode the
       layer exists to remove.
    3. `ToolRegistry.register` refuses a result model with no `result_ids`, so
       every number a tool produces has somewhere to enter the ledger. A result
       that cannot be cited cannot be grounded.

ARCH-5, and why Pydantic AI is not imported (ADR-0002)
------------------------------------------------------
ARCHITECTURE.md decision D9 selects Pydantic AI for the provider abstraction and
the validation-retry structured-output guarantee, and D10 pairs it with a local
Ollama path so the demo runs with no API key. This module implements the
structured-output guarantee on pydantic alone, behind the named seam
`StructuredOutputAdapter`, and the later half of the agent runtime swaps the
implementation without touching the tool surface. The reason is a license
constraint rather than a preference, and it was measured rather than assumed.

Resolving pydantic-ai 2.27.0 against the Python Package Index on 2026-08-13
yields 100 distributions, and resolving the bare `pydantic-ai-slim` still yields
20. Both trees contain `certifi`, which is MPL-2.0 and reaches the tree through
httpx as a run-time dependency. The allowlist in CONTRIBUTING.md carries two
MPL-2.0 rows, and the one that applies reads "Shipped at run time | Refused",
because the file-level condition would travel to anyone who installs a twinflow
package. `VAL-GATE-SEC-001` names that allowlist. The full tree adds four more
SPDX ids with no row at all. Adopting the framework is therefore a decision for
the allowlist, not for this work package, and it is reported upward rather than
taken here.

The seam is real and the guarantee is real without it. `PydanticStructuredOutput`
performs the same validate-then-retry loop D9 describes, and
`twinflow.agent.local_model.OllamaStructuredOutput` fills the same seam with the
constrained decoding D10 asks for, on the standard library alone. ADR-0002
records the decision, what it costs, and what would reopen it.

Determinism. Nothing here reads a clock, draws a random number, or iterates an
unordered collection: `names()` and `allowed()` sort, and the argument digest is
computed over canonical JSON with sorted keys, so the value recorded in
`agent.tool.invoked` is a function of the arguments alone.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, Self, TypeVar, final, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from twinflow.agent.autonomy import AutonomyTier, TierRefused
from twinflow.config import METRIC_ID, load_metrics, nearest
from twinflow.schemas import canonical_json

ModelT = TypeVar("ModelT", bound=BaseModel)

#: The first tool. It resolves a definition with the metrics registry alone,
#: and reads a value through `MetricValueSource` when one is wired.
QUERY_METRIC = "query_metric"

#: A tool name is a python-ish identifier because it is also an MCP tool name and
#: a REST path segment, and those three spellings have to be one string.
TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*$")

#: `sim_budget` names a budget key in the facility config rather than carrying a
#: Budget value. `Budget` is owned by twinflow-governance, and redeclaring it
#: here would give one concept two definitions (D-09). The ledger resolves the
#: key; the spec only says which budget applies.
BUDGET_KEY = re.compile(r"^per_[a-z][a-z0-9_]*$")


class ToolError(Exception):
    """A tool refused to run. Contributes nothing to the ledger, per section 5.2."""


class ToolUnanswerable(ToolError):
    """The source a tool reads does not hold what the call asks for.

    No change to the call's arguments returns it, so the repair loop stops at
    this refusal and does not ask the model for a corrected call.
    """


class ToolSpecError(Exception):
    """A tool was declared in a way the registry cannot make safe."""


class SideEffect(StrEnum):
    """What a call changes outside the run. Not the same axis as authority.

    `send` is a call that carries something out of the run to a reader the
    session does not choose: mail, a ticket, a webhook. It changes no config,
    and it cannot be taken back, so it sits above L1, where a person approves
    it. A result can hold text somebody outside the run wrote, and at L1
    nothing that text asks for leaves the run.
    """

    NONE = "none"
    SIMULATE = "simulate"
    SEND = "send"
    WRITE_CONFIG = "write_config"


class CostClass(StrEnum):
    """Roughly what a call costs. Used by the router, never by the gate."""

    CHEAP = "cheap"
    SIM = "sim"
    HEAVY = "heavy"


class ToolSpec(BaseModel):
    """One tool's contract, with the section 3.3 invariants enforced on it.

    Authority and resource cost are separate axes and this model keeps them
    separate. `tier` answers who may change the world; `sim_budget` answers what
    an experiment may consume. Running a simulation changes nothing outside the
    run, so it is L1 with a budget rather than L2 with none.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=TOOL_NAME.pattern)
    args_model: type[BaseModel]
    result_model: type[BaseModel]
    tier: AutonomyTier
    side_effects: SideEffect
    cost_class: CostClass
    sim_budget: str | None = Field(default=None, pattern=BUDGET_KEY.pattern)
    deadline_sim_s: int = Field(ge=1)
    description: str = Field(min_length=1)
    since_version: str = Field(pattern=r"^\d+\.\d+\.\d+$")

    @model_validator(mode="after")
    def _side_effects_agree_with_tier_and_budget(self) -> Self:
        """The three invariants of section 3.3 and the one for a tool that
        sends, stated as one refusal each."""
        if self.side_effects is SideEffect.WRITE_CONFIG:
            if self.tier is not AutonomyTier.L3:
                raise ValueError(
                    f"{self.name!r} writes config, so it is L3. A write reachable below "
                    f"L3 is the gate E5 asks for, absent"
                )
            if self.sim_budget is not None:
                raise ValueError(f"{self.name!r} writes config and runs no experiment")
        elif self.side_effects is SideEffect.SIMULATE:
            if self.tier is not AutonomyTier.L1:
                raise ValueError(
                    f"{self.name!r} runs an experiment against a copy of the config, which "
                    f"changes nothing in the world. Gating it on authority is a category "
                    f"error, and it would put the headline demo behind a flag the shipped "
                    f"config turns off"
                )
            if self.sim_budget is None:
                raise ValueError(
                    f"{self.name!r} consumes compute, which is a budget question. A simulate "
                    f"tool with no sim_budget cannot be denied on exhaustion"
                )
        elif self.side_effects is SideEffect.SEND:
            if self.tier is AutonomyTier.L1:
                raise ValueError(
                    f"{self.name!r} sends something out of the run, so it is L2 or L3. "
                    f"At L1 a call that text in a result asked for would carry data out "
                    f"with nobody approving it"
                )
            if self.sim_budget is not None:
                raise ValueError(f"{self.name!r} sends and runs no experiment")
        elif self.tier is not AutonomyTier.L1 or self.sim_budget is not None:
            raise ValueError(
                f"{self.name!r} has no side effects, so it is L1 and carries no sim_budget"
            )
        return self


@final
class ToolCall:
    """A tool name bound to arguments that have already validated.

    Not a pydantic model, and that is the point. A model could be constructed
    with an `args` value of the wrong type and would need a validator to notice.
    Here the constructor is the validation: `ToolCall(spec, raw)` either returns
    a call whose arguments match the spec or raises `ValidationError`. There is
    no third outcome, which is what E26d means by impossible by construction.
    """

    __slots__ = ("_args", "_args_sha256", "_spec")

    # Declared, not assigned. `__slots__` builds the descriptors and the
    # constructor fills them through `object.__setattr__`, which leaves a
    # reader and a type checker with no statement saying what each one holds.
    # A bare annotation is not a class attribute, so it names the type without
    # colliding with the slot of the same name.
    _spec: ToolSpec
    _args: BaseModel
    _args_sha256: str

    def __init__(self, spec: ToolSpec, raw_args: object) -> None:
        args = spec.args_model.model_validate(raw_args)
        object.__setattr__(self, "_spec", spec)
        object.__setattr__(self, "_args", args)
        object.__setattr__(self, "_args_sha256", _canonical_sha256(args))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(
            f"a ToolCall is settled at construction; {name!r} cannot be reassigned"
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    @property
    def tool(self) -> str:
        return self._spec.name

    @property
    def tier(self) -> AutonomyTier:
        """The minimum tier this call needs, read from the spec rather than
        supplied by the caller."""
        return self._spec.tier

    @property
    def args(self) -> BaseModel:
        return self._args

    @property
    def args_sha256(self) -> str:
        """The digest `agent.tool.invoked` carries. A function of the validated
        arguments, so two spellings of one call hash the same."""
        return self._args_sha256

    def __repr__(self) -> str:
        return f"ToolCall({self.tool!r}, args_sha256={self._args_sha256[:12]}...)"


@final
class ToolResult:
    """What a tool returned, validated against the result model it declared.

    A tool that returns a schema-invalid result contributes nothing to the
    ledger (section 5.2), and this is where that is decided.
    """

    __slots__ = ("_call", "_value")

    #: `_value` is the instance of the tool's declared `result_model`, which
    #: varies per tool, so it is as wide here as the `value` property already
    #: reports.
    _call: ToolCall
    _value: Any

    def __init__(self, call: ToolCall, raw_result: object) -> None:
        value = call.spec.result_model.model_validate(raw_result)
        object.__setattr__(self, "_call", call)
        object.__setattr__(self, "_value", value)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"a ToolResult is settled at construction; {name!r} is read only")

    @property
    def call(self) -> ToolCall:
        return self._call

    @property
    def value(self) -> Any:
        return self._value

    @property
    def result_ids(self) -> tuple[str, ...]:
        """The ledger entries this result contributed."""
        return tuple(self._value.result_ids)


@runtime_checkable
class StructuredOutputAdapter(Protocol):
    """The ARCH-5 seam: turn an untrusted emission into a validated model.

    One method, because one method is what D9 buys. A Pydantic AI agent with an
    `output_type`, and a locally constrained decoder under D10, both satisfy this
    shape, so swapping the implementation is a constructor argument rather than a
    change to any tool.
    """

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int,
    ) -> ModelT:
        """Return a validated instance of `model`, or raise. Never anything else.

        `emit` is called with None first and with the validation error text on
        each retry, which is the repair signal D9's validation-retry depends on.
        """
        ...


class PydanticStructuredOutput:
    """The shipped adapter. Validate, and on failure re-emit with the error.

    This is D9's validation-retry without D9's dependency. It is deliberately
    small: the whole loop is visible in one screen, which is what ARCH-5 means by
    thin and inspectable.
    """

    def structured(
        self,
        model: type[ModelT],
        emit: Callable[[str | None], object],
        *,
        max_retries: int = 2,
    ) -> ModelT:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        feedback: str | None = None
        for attempt in range(max_retries + 1):
            try:
                return model.model_validate(emit(feedback))
            except ValidationError as error:
                # Raising the last failure rather than returning a partial value
                # is the guarantee. An adapter that degraded to "best effort" on
                # the final attempt would undo every refusal above it, so the
                # exhausted branch re-raises rather than falling out of the loop.
                if attempt == max_retries:
                    raise
                feedback = _repair_prompt(model, error)
        raise AssertionError("unreachable: the loop returns or raises on every attempt")


class ToolRegistry:
    """The one registry MCP, REST, and the agent runtime all read (A6).

    `json_schemas` is the single source of truth for the tool descriptions three
    surfaces publish. Two hand-maintained copies would eventually disagree, and
    the one that disagreed would be the one an external client trusted.
    """

    def __init__(self, *, metric_ids: Iterable[str] = (), metric_lines: Iterable[str] = ()) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._fns: dict[str, Callable[[Any], Any]] = {}
        self._metric_ids = tuple(sorted(set(metric_ids)))
        self._metric_lines = tuple(metric_lines)

    @property
    def metric_ids(self) -> tuple[str, ...]:
        """The governed metrics these tools answer about, sorted. Empty means
        the registry was not told, and not that there are none."""
        return self._metric_ids

    @property
    def metric_lines(self) -> tuple[str, ...]:
        """One line per governed metric: its id, what it measures, its unit, and
        what it may be filtered or sliced by. A planner is shown these, because
        an id alone does not say whether a metric is a count or a rate."""
        return self._metric_lines

    def register(self, spec: ToolSpec, fn: Callable[[Any], Any]) -> None:
        """Add one tool, refusing any declaration that would weaken E26d."""
        if spec.name in self._specs:
            raise ToolSpecError(
                f"{spec.name!r} is already registered. One name is one contract, so a "
                f"second registration would make which one answers depend on import order"
            )
        if spec.args_model.model_config.get("extra") != "forbid":
            raise ToolSpecError(
                f"{spec.name!r} declares an args model that tolerates unknown keys. A "
                f"misspelled argument would be dropped and the tool would answer a "
                f'different question, so extra="forbid" is required rather than advised'
            )
        if "result_ids" not in spec.result_model.model_fields:
            raise ToolSpecError(
                f"{spec.name!r} declares a result model with no result_ids. Every result "
                f"model carries them so its numbers enter the ledger, and a number that "
                f"cannot be cited cannot be grounded"
            )
        self._specs[spec.name] = spec
        self._fns[spec.name] = fn

    def spec(self, name: str) -> ToolSpec:
        try:
            return self._specs[name]
        except KeyError:
            hint = nearest(name, sorted(self._specs))
            raise ToolError(
                f"no tool named {name!r}" + (f". Did you mean {hint!r}?" if hint else "")
            ) from None

    def names(self) -> tuple[str, ...]:
        """Every registered tool, sorted (D-03)."""
        return tuple(sorted(self._specs))

    def allowed(self, tier: AutonomyTier) -> tuple[str, ...]:
        """The tools a session at this tier may call, sorted."""
        return tuple(sorted(n for n, s in self._specs.items() if tier.permits(s.tier)))

    def json_schemas(self) -> dict[str, dict[str, Any]]:
        """The published contract per tool: args schema, result schema, metadata."""
        return {
            name: {
                "args": spec.args_model.model_json_schema(),
                "result": spec.result_model.model_json_schema(),
                "tier": str(spec.tier),
                "side_effects": str(spec.side_effects),
                "cost_class": str(spec.cost_class),
                "sim_budget": spec.sim_budget,
                "deadline_sim_s": spec.deadline_sim_s,
                "description": spec.description,
                "since_version": spec.since_version,
            }
            for name, spec in sorted(self._specs.items())
        }

    def bind(self, name: str, raw_args: object) -> ToolCall:
        """Validate arguments against the named tool. The ordinary entry point."""
        return ToolCall(self.spec(name), raw_args)

    def bind_structured(
        self,
        name: str,
        emit: Callable[[str | None], object],
        *,
        adapter: StructuredOutputAdapter,
        max_retries: int = 2,
    ) -> ToolCall:
        """Bind a call from a model emission, retrying on a schema failure.

        The entry point a planner uses. It returns the same `ToolCall` the
        deterministic path returns, so nothing downstream can tell whether the
        arguments came from a model or from a test fixture.
        """
        spec = self.spec(name)
        return ToolCall(spec, adapter.structured(spec.args_model, emit, max_retries=max_retries))

    def invoke(self, call: ToolCall, *, tier: AutonomyTier) -> ToolResult:
        """Run one validated call at one held tier.

        The tier check is here as well as in `AutonomySession.authorize` on
        purpose: the session owns scope and expiry, and this owns the floor, so a
        caller that reached the registry without a session still cannot run an
        L3 tool from an L1 context.
        """
        if not tier.permits(call.tier):
            raise TierRefused(f"{call.tool} needs {call.tier} and the caller holds {tier}")
        return ToolResult(call, self._fns[call.tool](call.args))


# --------------------------------------------------------------------------
# query_metric, the first of the nine tools
# --------------------------------------------------------------------------


class MetricFilter(BaseModel):
    """One predicate over a declared dimension."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dimension: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    op: Literal["eq", "ne", "lt", "lte", "gt", "gte", "in"]
    value: str | int | float | tuple[str, ...]


class TimeWindow(BaseModel):
    """A half-open window in sim ticks.

    Sim ticks rather than timestamps, per foundations invariant T1. A wall-clock
    window would make the same question return different rows on a machine whose
    clock had drifted.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    start_sim_ticks: int = Field(ge=0)
    end_sim_ticks: int = Field(ge=0)

    @model_validator(mode="after")
    def _the_window_moves_forward(self) -> Self:
        if self.end_sim_ticks <= self.start_sim_ticks:
            raise ValueError(
                f"window ends at {self.end_sim_ticks} and starts at {self.start_sim_ticks}"
            )
        return self


class MetricSelection(BaseModel):
    """The args model of `query_metric`, as section 5.2 names it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: str = Field(pattern=METRIC_ID.pattern)
    time_window: TimeWindow
    dimensions: tuple[str, ...] = ()
    filters: tuple[MetricFilter, ...] = ()
    grain: str | None = None
    limit: int = Field(default=100, ge=1, le=5000)


class MetricDefinitionEcho(BaseModel):
    """The governed definition, echoed from the registry rather than restated.

    Echoing matters: an answer that quoted a unit the registry does not carry
    would be ungroundable, and the mismatch would surface as a wrong number
    rather than as an error.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    title: str
    unit: str
    grain: tuple[str, ...]
    direction: Literal["higher_is_better", "lower_is_better", "target_is_best"]
    precision: int
    owner: str
    since: str
    status: str


class MetricRow(BaseModel):
    """One slice of a sliced metric: its member of each dimension, and the value.

    `members` lines up with the result's `dimensions`, so a selection sliced by
    `("station",)` reports rows such as `("putaway-01",)`. A row is a
    measurement in the metric's unit, so it is never a zero standing in for a
    slice the source could not compute: a source with no value for a member
    leaves the member out or refuses the selection.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    members: tuple[str, ...] = Field(min_length=1)
    value: Decimal


class MetricQueryResult(BaseModel):
    """The result model of `query_metric`.

    It follows the "result fields that outrun their producers" rule of section
    5.2. The expression evaluator belongs to the semantics layer, which lands
    later. With no `MetricValueSource` wired the value is absent and the record
    says which requirement supplies it; with one, the value is the source's
    reading and the status is `measured`. `test_kpi_delta_coverage` asks that
    such a field never resolve to a missing key and never to a zero, and the
    validator below is what makes a measured zero standing in for a missing
    number unrepresentable.

    A selection with no `dimensions` measures one `value`. A selection sliced
    by `dimensions` measures `rows`, one per member, ordered highest value
    first with a tie broken by the member's name, so a ranking is read off the
    result and never computed by whoever reads it. The two are exclusive: a
    sliced result carries no total, because a mean of means or a sum of rates
    is a number nobody measured.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: MetricDefinitionEcho
    status: Literal["measured", "awaiting_subsystem"]
    required_by: str | None
    value: Decimal | None
    dimensions: tuple[str, ...] = ()
    rows: tuple[MetricRow, ...] = ()
    rows_scanned: int = Field(default=0, ge=0)
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_two_states_are_exclusive(self) -> Self:
        if self.status == "measured":
            if self.required_by is not None:
                raise ValueError("a measured result waits on nothing")
            if self.dimensions:
                if self.value is not None:
                    raise ValueError("a sliced result carries rows and no total")
                if not self.rows:
                    raise ValueError("a measured result sliced by a dimension carries its rows")
                wide = len(self.dimensions)
                if any(len(row.members) != wide for row in self.rows):
                    raise ValueError(f"every row names one member for each of {self.dimensions}")
            else:
                if self.value is None:
                    raise ValueError("a measured result carries a value")
                if self.rows:
                    raise ValueError("a result that was not sliced carries no rows")
        else:
            if self.value is not None or self.rows:
                raise ValueError(
                    "a result awaiting a subsystem carries no value. A zero here would "
                    "read as a measurement"
                )
            if self.required_by is None:
                raise ValueError("a result awaiting a subsystem names the requirement it waits on")
        return self


class MetricReading(BaseModel):
    """What a `MetricValueSource` hands back for one selection.

    `value` is in the governed metric's unit, and answers a selection with no
    `dimensions`. `rows` answers a sliced one, in any order: the tool orders
    them. `rows_scanned` is the number of records the source read, the
    deterministic cost measure of section 3.2. A source with nothing to report
    raises `ToolError` saying why; it never returns a zero for a number it does
    not have.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: Decimal | None = None
    rows: tuple[MetricRow, ...] = ()
    rows_scanned: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _the_reading_is_one_kind(self) -> Self:
        if (self.value is None) == (not self.rows):
            raise ValueError("a metric reading is one value or a set of rows, never both")
        if self.value is not None and not self.value.is_finite():
            raise ValueError(f"a metric reading is a finite number, not {self.value}")
        return self


@runtime_checkable
class MetricValueSource(Protocol):
    """Where `query_metric` reads a governed metric's value over a window.

    The expression evaluator of the semantics layer is the source section 3.2
    designs. Until it lands, a producer that computes the metric's definition
    off a run (the twin's flow metrics, for one) fills this port, and the tool
    stays what it was: it resolves the id and the grain against the registry
    first, so a source is only ever asked about a metric somebody declared and
    a slice the registry allows. The source answers in the shape of
    `MetricReading`: one value for a selection with no `dimensions`, one row
    per member for a sliced one. It refuses a selection it cannot answer with a
    `ToolError` naming the reason.
    """

    def metric_value(self, selection: MetricSelection, definition: MetricDefinitionEcho) -> object:
        """Return the reading of `selection`, or raise `ToolError` saying why not."""


def query_metric(
    selection: MetricSelection,
    *,
    metrics_path: str | Path,
    schemas_root: Path | None = None,
    source: MetricValueSource | None = None,
) -> MetricQueryResult:
    """Resolve one metric against the governed registry (E26b).

    This tool reads the metrics layer rather than computing a number inline, and
    the difference is the whole requirement. An id the registry does not declare
    is a refusal with a suggestion, not an empty result set; a dimension outside
    the declared grain is a refusal, not a slice nobody governs. With `source`
    the value is the source's reading; without it the result awaits E26.
    """
    document, _diagnostics = load_metrics(metrics_path, schemas_root=schemas_root)
    return _resolve(selection, document, source)


def _resolve(
    selection: MetricSelection, document: Any, source: MetricValueSource | None = None
) -> MetricQueryResult:
    echo = _metric_echo(selection.metric, document)
    grain = echo.grain
    outside = tuple(d for d in selection.dimensions if d not in grain)
    if outside:
        raise ToolError(
            f"metric {selection.metric!r} declares grain {grain} and cannot be sliced by "
            f"{outside}. The grain is the governed answer to what this may be sliced by. "
            f"Leave dimensions empty for the one value, or slice by a dimension it declares"
        )
    if selection.grain is not None and selection.grain not in grain:
        raise ToolError(
            f"metric {selection.metric!r} has no grain {selection.grain!r}, only {grain}"
        )

    if source is None:
        return MetricQueryResult(
            metric=echo,
            status="awaiting_subsystem",
            required_by="E26",
            value=None,
            dimensions=selection.dimensions,
            rows_scanned=0,
            result_ids=(),
        )

    unfiltered = tuple(f.dimension for f in selection.filters if f.dimension not in grain)
    if unfiltered:
        raise ToolError(
            f"metric {selection.metric!r} declares grain {grain} and cannot be filtered by "
            f"{unfiltered}. Remove that filter and send the rest of the call unchanged"
        )
    reading = MetricReading.model_validate(_plain_item(source.metric_value(selection, echo)))
    if bool(selection.dimensions) != bool(reading.rows):
        asked = f"sliced by {selection.dimensions}" if selection.dimensions else "not sliced"
        raise ToolError(
            f"the selection was {asked}, and the source answered "
            f"{'rows' if reading.rows else 'one value'}. A value is never passed off as a "
            f"slice, and a slice is never summed into a value"
        )
    return MetricQueryResult(
        metric=echo,
        status="measured",
        required_by=None,
        value=reading.value,
        dimensions=selection.dimensions,
        rows=_ranked(reading.rows)[: selection.limit],
        rows_scanned=reading.rows_scanned,
        result_ids=(),
    )


def _ranked(rows: Iterable[MetricRow]) -> tuple[MetricRow, ...]:
    """Highest value first, a tie broken by the member's name read naturally.

    Naturally means a run of digits compares as a number, so `hour-2` comes
    before `hour-10`. The order is a function of the rows alone, which is what
    lets a ranking be cited from the result instead of worked out from it.
    """
    return tuple(sorted(rows, key=lambda row: (-row.value, [_natural(m) for m in row.members])))


def _natural(text: str) -> list[tuple[int, int | str]]:
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", text)]


def _metric_echo(metric_id: str, document: Any) -> MetricDefinitionEcho:
    """The governed definition of one metric, or a refusal with the nearest id."""
    declared = [m for m in (document.get("metrics") or []) if m.get("id")]
    by_id = {str(m["id"]): m for m in declared}

    metric = by_id.get(metric_id)
    if metric is None:
        hint = nearest(metric_id, sorted(by_id))
        raise ToolError(
            f"metric {metric_id!r} is not declared in the registry"
            + (f". Did you mean {hint!r}?" if hint else "")
        )

    # `model_validate` rather than the constructor: `direction` is a Literal and
    # the registry hands back a plain string, so the model is the thing that
    # decides whether the string is one of the three. The constructor form
    # states the same rule twice, once as a widening `str()` and once as a
    # suppression comment.
    return MetricDefinitionEcho.model_validate(
        {
            "id": str(metric["id"]),
            "title": str(metric["title"]),
            "unit": str(metric["unit"]),
            "grain": tuple(str(g) for g in metric.get("grain") or ()),
            "direction": str(metric["direction"]),
            "precision": int(metric["precision"]),
            "owner": str(metric["owner"]),
            "since": str(metric["since"]),
            "status": str(metric.get("status") or "active"),
        }
    )


QUERY_METRIC_SPEC = ToolSpec(
    name=QUERY_METRIC,
    args_model=MetricSelection,
    result_model=MetricQueryResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "Resolve one governed metric over a sim-time window. With dimensions, return "
        "one row per member of that dimension, highest value first. Reads the metrics "
        "registry; computes nothing inline."
    ),
    since_version="0.1.0",
)


# --------------------------------------------------------------------------
# The P2 tools: get_findings, explain_finding, run_capability_report, run_whatif
# --------------------------------------------------------------------------
#
# Boundary rule A1.3 keeps twinflow.agent from importing twinflow.lss, which is
# the package that computes every number these four tools report. So each tool
# reads its producer through a port declared here, and the producer is a
# constructor argument of the registry. The port names the shape it hands over
# (finding/v1 for findings, the capability result for capability, the
# hypothesis-test verdict for a what-if), and the tool validates that shape into
# a result model of its own. Nothing here computes a statistic; a tool that did
# would be the agent computing a number, which section 5.2 forbids.

GET_FINDINGS = "get_findings"
EXPLAIN_FINDING = "explain_finding"
RUN_CAPABILITY_REPORT = "run_capability_report"
RUN_WHATIF = "run_whatif"

#: The requirement that supplies incident memory, which `explain_finding`'s
#: `similar_cases` waits on until it lands (section 5.2).
INCIDENT_MEMORY_REQUIREMENT = "E27"

#: The requirement that supplies the what-if surrogate (section 5.2).
SURROGATE_REQUIREMENT = "E28"

#: The KPI table every `run_whatif` answer carries, metric id to the requirement
#: that produces it. None means the simulation produces it today, so a runner
#: that leaves it out has failed rather than waited. The other two are the
#: energy and operator-impact deltas whose producers land after the tool does,
#: and they resolve to an `awaiting_subsystem` record rather than to a missing
#: key or a zero. Their ids follow the metric grammar and are what the registry
#: entries E7 and E6 add are expected to be called; a rename there is a rename
#: here.
WHATIF_KPI_TABLE: dict[str, str | None] = {
    "twin.energy.kwh_per_pallet": "E7",
    "twin.operator.utilization": "E6",
    "twin.throughput.units_per_hour": None,
}

SeverityLevel = Literal["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"]

#: Severity order of finding/v1, lowest first. Declared as data because the
#: enum that owns it lives in twinflow.lss and A1.3 keeps it out of reach.
SEVERITY_ORDER: tuple[SeverityLevel, ...] = ("INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL")

#: How many subjects a findings page counts by name. The rest are in
#: `distinct_subjects`, so a wide plant cannot make the page unbounded.
TOP_SUBJECTS = 10

FINDING_ID = re.compile(r"^[0-9a-f]{16}$")
FINDING_KIND = re.compile(r"^[A-Z][A-Z0-9_]*$")


class FindingSubject(BaseModel):
    """What a finding is about, as finding/v1 spells it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["uns_path", "device_id", "station_id", "lot_id", "metric"]
    value: str


class FindingWindow(BaseModel):
    """The span of the series a finding rests on. No wall-clock field."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start_index: int = Field(ge=0)
    end_index: int = Field(ge=0)
    start_sim_time: float | None = None
    end_sim_time: float | None = None
    n_points: int = Field(ge=0)
    query_result_id: str | None = None


class FindingSeverityView(BaseModel):
    """Severity with the shape and label C12 requires, read rather than derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    level: SeverityLevel
    ordinal: int = Field(ge=0, le=len(SEVERITY_ORDER) - 1)
    shape: str
    label: str

    @model_validator(mode="after")
    def _the_ordinal_agrees_with_the_level(self) -> Self:
        if SEVERITY_ORDER[self.ordinal] != self.level:
            raise ValueError(f"severity {self.level} carries ordinal {self.ordinal}")
        return self


class NextToolHint(BaseModel):
    """One step of the chain the finding's producer suggests running next."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str = Field(pattern=TOOL_NAME.pattern)
    args: dict[str, str | int | float] = Field(default_factory=dict)
    reason: str


class FindingRecord(BaseModel):
    """One finding/v1 record as a `FindingsSource` hands it over.

    Inbound, so unknown keys are dropped rather than refused: finding/v1 grows
    additively, and a minor version that added a field should not make every
    finding unreadable here. The major version is checked instead.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    schema_version: str = Field(pattern=r"^1\.\d+\.\d+$")
    finding_id: str = Field(pattern=FINDING_ID.pattern)
    run_id: str
    producer_id: str = Field(min_length=1)
    kind: str = Field(pattern=FINDING_KIND.pattern)
    subject: FindingSubject
    detected_sim_time: float | None
    evidence_window: FindingWindow
    severity: FindingSeverityView
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    rationalization_id: str | None = None
    evidence: dict[str, Any]
    suggested_next_tool: tuple[NextToolHint, ...] = ()
    state: Literal["NEW", "ACTIVE", "ACKNOWLEDGED", "SHELVED", "RESOLVED"] = "NEW"

    @property
    def subsystem(self) -> str:
        """The producer's first segment: `lss` for `lss.spc`."""
        return self.producer_id.split(".", 1)[0]


@runtime_checkable
class FindingsSource(Protocol):
    """Where `get_findings` and `explain_finding` read the findings stream.

    One method. `window` is the sim-tick window asked about, and None asks for
    the whole run. The source selects by window because it is the one party
    that knows how its findings' sim times map onto ticks; everything else
    (kind, severity, subsystem, order, paging) is done by the tool, so two
    sources that hold the same findings answer the same question the same way.
    Each item is a finding/v1 record, as a mapping or as a pydantic model
    (`twinflow.lss.Finding` is one).
    """

    def findings(self, window: TimeWindow | None) -> Iterable[object]:
        """Return the finding records inside `window`, or all of them for None."""


class EvidenceRef(BaseModel):
    """A pointer into the evidence a finding rests on, never the evidence itself."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["query_result", "chart", "fit"]
    id: str


class FindingDigest(BaseModel):
    """One row of a `get_findings` page.

    The rule, its direction, and the cases it covers are here because they are
    what a finding says. The points and limits it was judged on stay behind
    `explain_finding`. A finding no rule raised leaves them absent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: str
    kind: str
    severity: SeverityLevel
    subject: FindingSubject
    producer_id: str
    detected_sim_time: float | None
    evidence_window: FindingWindow
    evidence_refs: tuple[EvidenceRef, ...]
    suggested_next_tool: tuple[NextToolHint, ...]
    state: str
    rule_id: str | None = None
    rule_statement: str | None = None
    direction: str | None = None
    case_ids: tuple[str, ...] = ()


class FindingsQuery(BaseModel):
    """The args model of `get_findings`, as section 5.2 names it.

    `cursor` is the finding id a previous page ended on. It is a finding id
    rather than an offset so a page boundary names a finding, and a cursor that
    names no finding in the result set is refused rather than read as zero.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    type: str | None = Field(default=None, pattern=FINDING_KIND.pattern)
    severity_min: SeverityLevel | None = None
    subsystem: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")
    limit: int = Field(default=50, ge=1, le=500)
    cursor: str | None = Field(default=None, pattern=FINDING_ID.pattern)


class SubjectCount(BaseModel):
    """How many matching findings one subject has."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: FindingSubject
    findings: int = Field(ge=1)


class FindingsPage(BaseModel):
    """The result model of `get_findings`.

    The counts cover every matching finding, not the page. An answer may state
    only numbers a tool returned, so a count left out here is one no answer can
    give. A severity with no finding is absent from `counts_by_severity`, and
    `top_subjects` lists at most `TOP_SUBJECTS` of the `distinct_subjects`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    findings: tuple[FindingDigest, ...]
    total_matching: int = Field(ge=0)
    counts_by_severity: dict[SeverityLevel, int]
    top_subjects: tuple[SubjectCount, ...] = Field(max_length=TOP_SUBJECTS)
    distinct_subjects: int = Field(ge=0)
    next_cursor: str | None
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _a_page_never_outnumbers_its_total(self) -> Self:
        if len(self.findings) > self.total_matching:
            raise ValueError(
                f"a page of {len(self.findings)} out of {self.total_matching} matching"
            )
        return self

    @model_validator(mode="after")
    def _the_severity_counts_add_up_to_the_total(self) -> Self:
        counted = sum(self.counts_by_severity.values())
        if counted != self.total_matching:
            raise ValueError(
                f"severity counts add up to {counted}, and {self.total_matching} match"
            )
        return self


def get_findings(query: FindingsQuery, *, source: FindingsSource) -> FindingsPage:
    """One page of the findings stream, filtered and in a total order.

    The order is severity descending, then detection time, then the evidence
    start, then the id, which is the order `twinflow.lss.sort_findings` uses, so
    the first page is the one a Black Belt would read first and a re-run of the
    same question pages identically (D-03).
    """
    floor = 0 if query.severity_min is None else SEVERITY_ORDER.index(query.severity_min)
    matching = [
        f
        for f in _ordered(_read_findings(source, query.window))
        if (query.type is None or f.kind == query.type)
        and f.severity.ordinal >= floor
        and (query.subsystem is None or f.subsystem == query.subsystem)
    ]
    start = 0
    if query.cursor is not None:
        ids = [f.finding_id for f in matching]
        if query.cursor not in ids:
            raise ToolError(
                f"cursor {query.cursor!r} names no finding this query returns. A cursor "
                f"is only good for the query that issued it"
            )
        start = ids.index(query.cursor) + 1
    page = matching[start : start + query.limit]
    more = start + len(page) < len(matching)
    levels = Counter(f.severity.level for f in matching)
    subjects = Counter((f.subject.type, f.subject.value) for f in matching)
    ranked = sorted(subjects.items(), key=lambda item: (-item[1], item[0]))
    return FindingsPage(
        findings=tuple(_digest(f) for f in page),
        total_matching=len(matching),
        counts_by_severity={
            level: levels[level] for level in reversed(SEVERITY_ORDER) if levels[level]
        },
        top_subjects=tuple(
            SubjectCount(subject=FindingSubject(type=kind, value=value), findings=n)
            for (kind, value), n in ranked[:TOP_SUBJECTS]
        ),
        distinct_subjects=len(ranked),
        next_cursor=page[-1].finding_id if more and page else None,
        result_ids=(),
    )


class FindingRef(BaseModel):
    """The args model of `explain_finding`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: str = Field(pattern=FINDING_ID.pattern)


class ChartState(BaseModel):
    """The control chart as it stood when an SPC rule fired."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    chart_id: str
    fit_id: str | None
    stream: str | None
    direction: str | None
    limits: dict[str, float]
    open: bool | None


class SimilarCase(BaseModel):
    """One prior case incident memory offers as prior art. Memory suggests;
    statistics decides, so a case here is never a recommendation on its own."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    finding_kind: str = Field(pattern=FINDING_KIND.pattern)
    similarity: float = Field(ge=0.0, le=1.0)
    resolution: str


@runtime_checkable
class IncidentMemory(Protocol):
    """E27's incident memory, as `explain_finding` reads it.

    Absent until Phase 6. Passing one changes the status and the list contents
    of an explanation and never its shape.
    """

    def similar(self, finding: FindingRecord) -> Iterable[object]:
        """Return the stored cases that resemble `finding`."""


class FindingExplanation(BaseModel):
    """The result model of `explain_finding` (section 5.2).

    `similar_cases` and `memory_status` are present from Phase 2 onward. Before
    incident memory exists the list is empty and the status reads
    `awaiting_subsystem` with `required_by: E27`; the schema does not change
    shape when E27 lands, only the status and the contents do.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: str
    kind: str
    severity: SeverityLevel
    subject: FindingSubject
    producer_id: str
    rule_id: str
    evidence_window: FindingWindow
    chart_state: ChartState | None
    evidence: dict[str, Any]
    sop_clause: str | None
    similar_cases: tuple[SimilarCase, ...]
    memory_status: Literal["populated", "empty", "awaiting_subsystem"]
    required_by: str | None
    recommended_next_tool: NextToolHint | None
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_memory_status_describes_the_list(self) -> Self:
        if self.memory_status == "awaiting_subsystem":
            if self.similar_cases:
                raise ValueError("memory that does not exist yet returned no cases")
            if self.required_by is None:
                raise ValueError("a status awaiting a subsystem names the requirement")
        else:
            if self.required_by is not None:
                raise ValueError(f"a {self.memory_status} memory waits on nothing")
            if (self.memory_status == "populated") != bool(self.similar_cases):
                raise ValueError(
                    f"memory_status {self.memory_status} with {len(self.similar_cases)} cases"
                )
        return self


def explain_finding(
    ref: FindingRef, *, source: FindingsSource, memory: IncidentMemory | None = None
) -> FindingExplanation:
    """The rule, the evidence, the chart state, and the prior art for one finding.

    An id the run never raised is a refusal with the nearest id, not an empty
    explanation.
    """
    by_id = {f.finding_id: f for f in _read_findings(source, None)}
    finding = by_id.get(ref.finding_id)
    if finding is None:
        hint = nearest(ref.finding_id, sorted(by_id))
        raise ToolError(
            f"no finding {ref.finding_id!r} in this run"
            + (f". Did you mean {hint!r}?" if hint else "")
        )

    if memory is None:
        cases: tuple[SimilarCase, ...] = ()
        status: Literal["populated", "empty", "awaiting_subsystem"] = "awaiting_subsystem"
        required_by: str | None = INCIDENT_MEMORY_REQUIREMENT
    else:
        cases = tuple(
            sorted(
                (SimilarCase.model_validate(_plain_item(c)) for c in memory.similar(finding)),
                key=lambda c: (-c.similarity, c.case_id),
            )
        )
        status = "populated" if cases else "empty"
        required_by = None

    evidence = finding.evidence
    sop = evidence.get("sop_clause")
    return FindingExplanation(
        finding_id=finding.finding_id,
        kind=finding.kind,
        severity=finding.severity.level,
        subject=finding.subject,
        producer_id=finding.producer_id,
        rule_id=str(evidence.get("rule_id") or finding.kind),
        evidence_window=finding.evidence_window,
        chart_state=_chart_state(evidence),
        evidence=evidence,
        sop_clause=None if sop is None else str(sop),
        similar_cases=cases,
        memory_status=status,
        required_by=required_by,
        recommended_next_tool=(
            finding.suggested_next_tool[0] if finding.suggested_next_tool else None
        ),
        result_ids=(),
    )


class SpecLimitsOverride(BaseModel):
    """Spec limits a caller supplies in place of the configured ones."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lsl: float | None = None
    usl: float | None = None
    target: float | None = None

    @model_validator(mode="after")
    def _the_limits_are_a_spec(self) -> Self:
        if self.lsl is None and self.usl is None:
            raise ValueError("a spec needs at least one of lsl and usl")
        if self.lsl is not None and self.usl is not None and not self.lsl < self.usl:
            raise ValueError(f"lsl {self.lsl} must be below usl {self.usl}")
        below = self.lsl is not None and self.target is not None and self.target < self.lsl
        above = self.usl is not None and self.target is not None and self.target > self.usl
        if below or above:
            raise ValueError(f"target {self.target} is outside the limits")
        return self


class CapabilityRequest(BaseModel):
    """The args model of `run_capability_report`, as section 5.2 names it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: str = Field(pattern=METRIC_ID.pattern)
    window: TimeWindow
    spec_limits: SpecLimitsOverride | None = None
    format: Literal["json", "markdown"] = "json"


@runtime_checkable
class CapabilityEngine(Protocol):
    """The LSS engine's capability study, as `run_capability_report` reads it.

    Returns the capability result for one metric over one window, in the shape
    `twinflow.lss.CapabilityResult` dumps to. `spec_limits` None means the
    configured limits; a metric with none configured is the engine's refusal
    to make, as a `ToolError`.
    """

    def capability(
        self, metric: str, window: TimeWindow, spec_limits: SpecLimitsOverride | None
    ) -> object:
        """Return the capability result for `metric` over `window`."""


@runtime_checkable
class ArtifactSink(Protocol):
    """Where a report is written. Returns the path a reader opens."""

    def write(self, relative_path: str, content: bytes) -> str:
        """Store `content` at `relative_path` and return the stored path."""


class DirectoryArtifactSink:
    """An `ArtifactSink` over one directory, refusing any path that leaves it."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def write(self, relative_path: str, content: bytes) -> str:
        relative = Path(relative_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ToolError(f"artifact path {relative_path!r} leaves the artifact directory")
        target = self._root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target.as_posix()


class CpkBounds(BaseModel):
    """The confidence interval on Cpk, with the method that produced it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lower: float
    upper: float
    level: float = Field(gt=0.0, lt=1.0)
    method: str


class CapabilityHeadline(BaseModel):
    """The capability numbers an answer quotes, as the engine computed them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    n: int = Field(ge=1)
    mean: float
    sigma_within: float
    sigma_overall: float
    lsl: float | None
    usl: float | None
    target: float | None
    cp: float | None
    cpk: float
    pp: float | None
    ppk: float
    cpk_ci: CpkBounds
    cpk_target: float
    sigma_level_shifted: float
    ppm_observed_total: float = Field(ge=0.0)
    n_required: int | None
    stability: Literal["stable", "unstable", "not_checked"]
    verdict: Literal["capable", "unproven", "shortfall"]


class CapabilityReport(BaseModel):
    """The result model of `run_capability_report`: the artifact and its headline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: MetricDefinitionEcho
    window: TimeWindow
    format: Literal["json", "markdown"]
    artifact_path: str = Field(min_length=1)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    headline: CapabilityHeadline
    result_ids: tuple[str, ...] = ()


def run_capability_report(
    request: CapabilityRequest,
    *,
    engine: CapabilityEngine,
    sink: ArtifactSink,
    metrics_path: str | Path,
    schemas_root: Path | None = None,
) -> CapabilityReport:
    """A capability report for one governed metric, written as an artifact.

    The metric is resolved against the governed registry first, as
    `query_metric` resolves it, so a capability report on a metric nobody
    declared is a refusal rather than a study of whatever the engine has.
    """
    document, _diagnostics = load_metrics(metrics_path, schemas_root=schemas_root)
    return _capability_report(request, document, engine, sink)


class JsonPatchOp(BaseModel):
    """One RFC 6902 operation.

    `value` is required by add, replace, and test, and refused by the others;
    `from` is required by move and copy, and refused by the others. A null value
    is a value, so presence is read from the fields that were set rather than
    from whether the value is None.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    op: Literal["add", "remove", "replace", "move", "copy", "test"]
    path: str = Field(pattern=r"^(/([^/~]|~[01])*)*$")
    value: Any = None
    from_: str | None = Field(default=None, alias="from", pattern=r"^(/([^/~]|~[01])*)*$")

    @model_validator(mode="after")
    def _the_operation_has_its_operands(self) -> Self:
        has_value = "value" in self.model_fields_set
        has_from = self.from_ is not None
        needs_value = self.op in ("add", "replace", "test")
        needs_from = self.op in ("move", "copy")
        if needs_value != has_value:
            raise ValueError(f"{self.op} {'needs' if needs_value else 'takes no'} value")
        if needs_from != has_from:
            raise ValueError(f"{self.op} {'needs' if needs_from else 'takes no'} from")
        return self

    def as_rfc6902(self) -> dict[str, Any]:
        """The operation as the patch document spells it."""
        return self.model_dump(mode="json", by_alias=True, exclude_unset=True)


class WhatIfRequest(BaseModel):
    """The args model of `run_whatif`, as section 5.2 names it.

    `horizon` is the simulated length of each replication in sim ticks (T1).
    Two replications is the least a hypothesis test can run on.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    config_change: tuple[JsonPatchOp, ...] = Field(min_length=1)
    horizon: int = Field(ge=1)
    replications: int = Field(ge=2, le=1000)
    seed: int = Field(ge=0)
    use_surrogate: bool = False


class DeltaInterval(BaseModel):
    """A confidence interval on one KPI delta."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lower: Decimal
    upper: Decimal
    level: Decimal = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.lower > self.upper:
            raise ValueError(f"interval lower {self.lower} is above upper {self.upper}")
        return self


class KpiDelta(BaseModel):
    """One row of `kpi_deltas[]` (section 5.2, "result fields that outrun their
    producers"). A KPI whose producer has not landed is present, awaiting, and
    names the requirement it waits on. It is never a missing key and never a
    zero.

    `value` is the change: variant less baseline. The four levels are the
    before and after section 5.2 asks for, so a question about what the KPI
    would be is answered from the result and never by adding the change to a
    number read elsewhere. `baseline_mean` and `variant_mean` are each arm's
    mean over the replications. `baseline_at_seed` and `variant_at_seed` are
    replication 0 of each arm: the run at the request's seed, every random
    stream unchanged, which is the pair a question that holds the seed fixed is
    asking about. A runner reports all four or none.

    `unit` is the unit the change and the four levels are in. `run_whatif`
    fills it from the governed metric when the runner leaves it out, so a level
    read off the result is a quantity and never a bare number."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric: str = Field(pattern=METRIC_ID.pattern)
    status: Literal["measured", "awaiting_subsystem"]
    value: Decimal | None
    interval: DeltaInterval | None
    required_by: str | None
    baseline_mean: Decimal | None = None
    variant_mean: Decimal | None = None
    baseline_at_seed: Decimal | None = None
    variant_at_seed: Decimal | None = None
    unit: str | None = Field(default=None, min_length=1)

    @property
    def levels(self) -> tuple[Decimal | None, ...]:
        return (
            self.baseline_mean,
            self.variant_mean,
            self.baseline_at_seed,
            self.variant_at_seed,
        )

    @model_validator(mode="after")
    def _the_two_states_are_exclusive(self) -> Self:
        held = [level for level in self.levels if level is not None]
        if held and len(held) != len(self.levels):
            raise ValueError(f"delta {self.metric} reports all four levels or none")
        if self.status == "measured":
            if self.value is None:
                raise ValueError(f"measured delta {self.metric} carries a value")
            if self.required_by is not None:
                raise ValueError(f"measured delta {self.metric} waits on nothing")
        else:
            if held:
                raise ValueError(f"delta {self.metric} awaits a subsystem and reports no level")
            if self.value is not None or self.interval is not None:
                raise ValueError(
                    f"delta {self.metric} awaits a subsystem and carries no value. A zero "
                    f"here would read as a measurement"
                )
            if self.required_by is None:
                raise ValueError(f"delta {self.metric} names the requirement it waits on")
        return self


class WhatIfTest(BaseModel):
    """The LSS engine's hypothesis-test verdict, reported and never recomputed.

    `paired` is true only when the runner's crn_integrity record showed every
    shared stream's draw counts matching; `test_choice_reason` says which rule
    chose the test, so an unpaired fallback is stated rather than silent.

    Some tests the engine selects report no interval on the estimate, or no
    effect size: a rank test is one. `not_reported` names what this test left
    out, and each named part is None. A part is present or named here, never
    absent in silence and never filled in by anything but the engine.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    test: str = Field(min_length=1)
    paired: bool
    test_choice_reason: str = Field(min_length=1)
    statistic: float
    p_value: float = Field(ge=0.0, le=1.0)
    alpha: float = Field(gt=0.0, lt=1.0)
    effect_size_name: str | None = Field(default=None, min_length=1)
    effect_size: float | None = None
    estimate_ci: DeltaInterval | None = None
    not_reported: tuple[Literal["effect_size", "estimate_ci"], ...] = ()
    decision: Literal["reject", "fail_to_reject", "equivalent", "inconclusive"]
    verdict_sentence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _each_part_is_present_or_named_absent(self) -> Self:
        if len(set(self.not_reported)) != len(self.not_reported):
            raise ValueError(f"not_reported names a part twice in {self.not_reported}")
        if (self.effect_size is None) != (self.effect_size_name is None):
            raise ValueError("an effect size carries its name, and a name carries a value")
        held = {"effect_size": self.effect_size, "estimate_ci": self.estimate_ci}
        for part, value in held.items():
            if (value is None) != (part in self.not_reported):
                raise ValueError(
                    f"{part} is reported, or it is named in not_reported. This verdict "
                    f"does neither or both"
                )
        return self


class WhatIfResult(BaseModel):
    """The result model of `run_whatif`.

    `test` is the engine's verdict. It is absent in one case, which `test_note`
    states: every replication gave the same KPI in both arms, so there is no
    variance for a test to run on. The change is then a measured zero, and the
    result says so in place of a statistic nobody computed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kpi_deltas: tuple[KpiDelta, ...]
    test: WhatIfTest | None
    test_note: str | None = None
    replications: int = Field(ge=2)
    seed: int = Field(ge=0)
    surrogate_status: Literal["not_requested", "confirmed", "unavailable"]
    surrogate_error_vs_sim: float | None = None
    surrogate_required_by: str | None = None
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_surrogate_status_is_honest(self) -> Self:
        metrics = [d.metric for d in self.kpi_deltas]
        if len(set(metrics)) != len(metrics):
            raise ValueError(f"one KPI reported twice in {metrics}")
        if (self.test is None) == (self.test_note is None):
            raise ValueError("a what-if reports its test verdict, or says why no test ran")
        if self.test is None and any(d.value for d in self.kpi_deltas):
            raise ValueError("a what-if with no test reports no change, and this one reports one")
        if self.surrogate_status == "confirmed":
            if self.surrogate_error_vs_sim is None:
                raise ValueError("a confirmed surrogate states its error against the sim")
            if self.surrogate_required_by is not None:
                raise ValueError("a confirmed surrogate waits on nothing")
        elif self.surrogate_status == "unavailable":
            if self.surrogate_required_by is None:
                raise ValueError("an unavailable surrogate names the requirement")
            if self.surrogate_error_vs_sim is not None:
                raise ValueError("an unavailable surrogate has no error to report")
        elif self.surrogate_error_vs_sim is not None or self.surrogate_required_by is not None:
            raise ValueError("a surrogate nobody asked for reports nothing")
        return self


@runtime_checkable
class WhatIfRunner(Protocol):
    """The scenario runner `run_whatif` reads.

    No what-if engine exists in the workspace yet: the API lists `/whatif` as
    waiting on the job runner and the config delta path. So `run_whatif` is
    built against this port and nothing else. The runner applies the patch to a
    copy of the facility config, runs `replications` seeded replications of the
    baseline and the variant with common random numbers, hands both arms and
    the crn_integrity record to the LSS engine, and returns a `WhatIfResult`
    payload. The tool never fabricates any part of it.
    """

    def run(self, request: WhatIfRequest) -> object:
        """Run the paired what-if `request` and return the engine's payload."""


def run_whatif(
    request: WhatIfRequest, *, runner: WhatIfRunner, units: Mapping[str, str] | None = None
) -> WhatIfResult:
    """Run one what-if through the injected runner and hold it to section 5.2.

    The tool's own work is refusal and completion, never computation. It
    refuses a result that answers a different question (another seed or
    replication count), one that ignored `use_surrogate`, and one that left out
    a KPI the simulation produces today. It completes the KPI table with an
    `awaiting_subsystem` record for every row whose producer has not landed.

    `units` maps a governed metric id to its unit. A measured KPI the runner
    reported with no unit takes the governed one.
    """
    outcome = WhatIfResult.model_validate(_plain_item(runner.run(request)))
    if (outcome.seed, outcome.replications) != (request.seed, request.replications):
        raise ToolError(
            f"the runner answered seed {outcome.seed} with {outcome.replications} "
            f"replications; the call asked for seed {request.seed} with "
            f"{request.replications}"
        )
    if request.use_surrogate == (outcome.surrogate_status == "not_requested"):
        raise ToolError(
            f"use_surrogate is {request.use_surrogate} and the runner reports surrogate "
            f"status {outcome.surrogate_status!r}. The flag is honored or refused, never "
            f"ignored"
        )
    governed = units or {}
    reported = {
        d.metric: d
        if d.unit is not None or d.status != "measured" or d.metric not in governed
        else d.model_copy(update={"unit": governed[d.metric]})
        for d in outcome.kpi_deltas
    }
    owed = sorted(m for m, req in WHATIF_KPI_TABLE.items() if req is None and m not in reported)
    if owed:
        raise ToolError(f"the runner left out {owed}, which the simulation produces today")
    for metric, required_by in sorted(WHATIF_KPI_TABLE.items()):
        if metric not in reported and required_by is not None:
            reported[metric] = KpiDelta(
                metric=metric,
                status="awaiting_subsystem",
                value=None,
                interval=None,
                required_by=required_by,
            )
    return outcome.model_copy(update={"kpi_deltas": tuple(reported[m] for m in sorted(reported))})


GET_FINDINGS_SPEC = ToolSpec(
    name=GET_FINDINGS,
    args_model=FindingsQuery,
    result_model=FindingsPage,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "Page through the findings stream over a sim-time window, filtered by kind, "
        "minimum severity, and subsystem, with counts by severity and subject. A finding "
        "says a rule fired on a subject. It does not say what limits throughput."
    ),
    since_version="0.3.0",
)

EXPLAIN_FINDING_SPEC = ToolSpec(
    name=EXPLAIN_FINDING,
    args_model=FindingRef,
    result_model=FindingExplanation,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "Explain one finding: the rule that fired, the evidence window, the chart state, "
        "the SOP clause when one applies, similar cases with memory_status, and the "
        "recommended next tool."
    ),
    since_version="0.3.0",
)

RUN_CAPABILITY_REPORT_SPEC = ToolSpec(
    name=RUN_CAPABILITY_REPORT,
    args_model=CapabilityRequest,
    result_model=CapabilityReport,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=60,
    description=(
        "Run the LSS capability study on one governed metric over a sim-time window and "
        "write the report. Returns the artifact path and the headline capability numbers."
    ),
    since_version="0.3.0",
)

RUN_WHATIF_SPEC = ToolSpec(
    name=RUN_WHATIF,
    args_model=WhatIfRequest,
    result_model=WhatIfResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.SIMULATE,
    cost_class=CostClass.SIM,
    sim_budget="per_whatif",
    deadline_sim_s=600,
    description=(
        "Apply a JSON Patch to a copy of the facility config, run seeded replications of "
        "baseline and variant with common random numbers, and return each KPI's level "
        "before and after, its change, and the LSS hypothesis-test verdict."
    ),
    since_version="0.3.0",
)


# --------------------------------------------------------------------------
# get_bottleneck
# --------------------------------------------------------------------------
#
# The twin scores every station with three bottleneck detectors over a window
# and publishes all three. Boundary rule A1.3 keeps twinflow.twin out of reach,
# so the tool reads them through `BottleneckSource`. The tool orders the
# stations, counts the detectors that name the same one, and refuses a reading
# that contradicts itself. It scores nothing.

GET_BOTTLENECK = "get_bottleneck"

BottleneckDetector = Literal["active_period", "blocking_starving", "utilization"]

#: Each detector and the field of `StationLoad` that holds its score, in the
#: order a result lists the detectors' leaders.
DETECTOR_SCORES: dict[BottleneckDetector, str] = {
    "active_period": "mean_active_period_s",
    "blocking_starving": "caused_idle_s",
    "utilization": "utilization",
}

#: The detector whose leader a result names as the bottleneck. The twin takes
#: its headline from the active period method, and the tool follows it.
HEADLINE_DETECTOR: BottleneckDetector = "active_period"

BottleneckPart = Literal["queue_length", "sensitivity"]

#: The parts of section 5.2's result that no detector produces yet. A result
#: names them in `not_reported`, so each is absent by name and not in silence.
BOTTLENECK_PARTS_AWAITED: tuple[BottleneckPart, ...] = ("queue_length", "sensitivity")


class BottleneckQuery(BaseModel):
    """The args model of `get_bottleneck`: the window the detectors read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow


class StationLoad(BaseModel):
    """One station as the three detectors scored it over the window.

    `utilization` is the share of the window the station spent running.
    `mean_active_period_s` is the mean length of its unbroken active periods.
    `caused_idle_s` is the time its neighbors stood blocked or starved because
    of it: the blocking and starving detector charges each loss to the neighbor
    that caused it and not to the station that stood idle.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    station: str = Field(min_length=1)
    utilization: Decimal = Field(ge=0, le=1)
    mean_active_period_s: Decimal = Field(ge=0)
    caused_idle_s: Decimal = Field(ge=0)


class DetectorLeader(BaseModel):
    """The station one detector scored highest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    detector: BottleneckDetector
    station: str = Field(min_length=1)


class BottleneckReading(BaseModel):
    """What a `BottleneckSource` hands back for one window.

    `stations` holds every station of the line, in any order: the tool orders
    them. `leaders` holds the station each detector scored highest, and
    `bottleneck` is the one the producer's headline names. `rationale` is the
    producer's sentence for that headline.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    stations: tuple[StationLoad, ...] = Field(min_length=1)
    leaders: tuple[DetectorLeader, ...] = Field(min_length=1)
    bottleneck: str = Field(min_length=1)
    rationale: str = Field(min_length=1)

    @classmethod
    def from_rankings(
        cls,
        *,
        active_period: Sequence[tuple[str, float | Decimal]],
        blocking_starving: Sequence[tuple[str, float | Decimal]],
        utilization: Sequence[tuple[str, float | Decimal]],
        bottleneck: str,
        rationale: str,
    ) -> Self:
        """A reading from a producer that publishes each detector as a ranking.

        Each ranking pairs a station with that detector's score, highest first,
        which is how the twin publishes its detectors. The leader of a detector
        is the first station of its ranking, and every ranking scores every
        station once.
        """
        rankings: dict[BottleneckDetector, Sequence[tuple[str, float | Decimal]]] = {
            "active_period": active_period,
            "blocking_starving": blocking_starving,
            "utilization": utilization,
        }
        scores = {detector: dict(ranking) for detector, ranking in rankings.items()}
        stations = sorted(scores[HEADLINE_DETECTOR])
        if not stations:
            raise ValueError("a ranking with no station names no bottleneck")
        for detector, ranking in rankings.items():
            if sorted(station for station, _ in ranking) != stations:
                raise ValueError(
                    f"the {detector} ranking scores {[station for station, _ in ranking]}, and "
                    f"every detector scores each of {stations} once"
                )
        return cls(
            stations=tuple(
                StationLoad(
                    station=station,
                    utilization=_score(scores["utilization"][station]),
                    mean_active_period_s=_score(scores["active_period"][station]),
                    caused_idle_s=_score(scores["blocking_starving"][station]),
                )
                for station in stations
            ),
            leaders=tuple(
                DetectorLeader(detector=detector, station=rankings[detector][0][0])
                for detector in DETECTOR_SCORES
            ),
            bottleneck=bottleneck,
            rationale=rationale,
        )


def _score(value: float | Decimal) -> Decimal:
    """Through repr for a float, so 0.1 arrives as 0.1 and not as the binary
    approximation Decimal(0.1) would expose."""
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)


class BottleneckResult(BaseModel):
    """The result model of `get_bottleneck`.

    `stations` is ordered by the headline detector's score, highest first with
    a tie broken by the station's name, so the bottleneck is the first row and
    nobody who reads the result ranks anything. `leaders` names each detector's
    highest station, one row per detector. `detectors_naming_bottleneck` of
    `detectors` named the bottleneck, and `detectors_agree` is true when all of
    them did. Detectors that disagree describe a bottleneck that shifts between
    stations, which is a property of the line and not an error.

    Section 5.2 names a queue length and a sensitivity coefficient among this
    result's parts. No detector produces either yet, and `not_reported` says so.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    bottleneck: str = Field(min_length=1)
    headline_detector: BottleneckDetector
    detectors: int = Field(ge=1)
    detectors_naming_bottleneck: int = Field(ge=1)
    detectors_agree: bool
    leaders: tuple[DetectorLeader, ...] = Field(min_length=1)
    stations: tuple[StationLoad, ...] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    not_reported: tuple[BottleneckPart, ...] = ()
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_rows_are_one_ranking(self) -> Self:
        names = [row.station for row in self.stations]
        if len(set(names)) != len(names):
            raise ValueError(f"a station is listed once, and {names} repeats one")
        if list(self.stations) != _by_headline(self.stations):
            raise ValueError(
                f"the stations are ordered by {DETECTOR_SCORES[self.headline_detector]}, "
                f"highest first, and {names} is not"
            )
        if self.bottleneck != names[0]:
            raise ValueError(
                f"the bottleneck is the first station, {names[0]!r}, and the result "
                f"names {self.bottleneck!r}"
            )
        return self

    @model_validator(mode="after")
    def _the_leaders_and_the_counts_agree(self) -> Self:
        if tuple(leader.detector for leader in self.leaders) != tuple(DETECTOR_SCORES):
            raise ValueError(f"leaders holds one row for each of {tuple(DETECTOR_SCORES)}")
        named = sum(leader.station == self.bottleneck for leader in self.leaders)
        if (self.detectors, self.detectors_naming_bottleneck) != (len(self.leaders), named):
            raise ValueError(
                f"{named} of {len(self.leaders)} detectors name {self.bottleneck!r}, and the "
                f"result says {self.detectors_naming_bottleneck} of {self.detectors}"
            )
        if self.detectors_agree != (named == len(self.leaders)):
            raise ValueError("detectors_agree is true when every detector names the bottleneck")
        if len(set(self.not_reported)) != len(self.not_reported):
            raise ValueError(f"not_reported names a part twice in {self.not_reported}")
        return self


@runtime_checkable
class BottleneckSource(Protocol):
    """Where `get_bottleneck` reads the twin's detectors.

    The twin computes the three detectors from the station state spells of one
    run, so the producer is whatever holds that run. It returns a
    `BottleneckReading` payload for the window, and raises `ToolError` for a
    window it holds no states for.
    """

    def bottleneck(self, window: TimeWindow) -> object:
        """The three detectors' scores and leaders over `window`."""


def get_bottleneck(query: BottleneckQuery, *, source: BottleneckSource) -> BottleneckResult:
    """The station that limits the line over a window, from the twin's detectors.

    The tool's own work is ordering, counting, and refusal. It refuses a
    reading that leaves a detector out or names one twice, one whose leader is
    not a station it lists, one whose leader another station outscored, and
    one whose headline is not the headline detector's leader. Any of those is
    a reading that contradicts itself, and an answer built on it would state
    whichever half the composer happened to read.
    """
    reading = BottleneckReading.model_validate(_plain_item(source.bottleneck(query.window)))
    listed = {row.station: row for row in reading.stations}
    if len(listed) != len(reading.stations):
        raise ToolError(
            f"the bottleneck source listed a station twice in "
            f"{[row.station for row in reading.stations]}"
        )
    leaders = {leader.detector: leader.station for leader in reading.leaders}
    if len(leaders) != len(reading.leaders) or set(leaders) != set(DETECTOR_SCORES):
        raise ToolError(
            f"the bottleneck source reported detectors "
            f"{[leader.detector for leader in reading.leaders]}, and the result holds "
            f"one leader for each of {list(DETECTOR_SCORES)}"
        )
    for detector, score in DETECTOR_SCORES.items():
        station = leaders[detector]
        if station not in listed:
            raise ToolError(
                f"the {detector} detector names {station!r}, which is not among the "
                f"stations {sorted(listed)}"
            )
        best = max(getattr(row, score) for row in reading.stations)
        if getattr(listed[station], score) != best:
            raise ToolError(
                f"the {detector} detector names {station!r} with {score} "
                f"{getattr(listed[station], score)}, and another station scored {best}"
            )
    if reading.bottleneck != leaders[HEADLINE_DETECTOR]:
        raise ToolError(
            f"the source names {reading.bottleneck!r} as the bottleneck, and its "
            f"{HEADLINE_DETECTOR} detector names {leaders[HEADLINE_DETECTOR]!r}"
        )
    ordered = _by_headline(reading.stations)
    if ordered[0].station != reading.bottleneck:
        raise ToolError(
            f"{ordered[0].station!r} and {reading.bottleneck!r} tie on "
            f"{DETECTOR_SCORES[HEADLINE_DETECTOR]}. A tie goes to the first name in order, "
            f"and the source names the other"
        )
    named = sum(station == reading.bottleneck for station in leaders.values())
    return BottleneckResult(
        window=query.window,
        bottleneck=reading.bottleneck,
        headline_detector=HEADLINE_DETECTOR,
        detectors=len(leaders),
        detectors_naming_bottleneck=named,
        detectors_agree=named == len(leaders),
        leaders=tuple(
            DetectorLeader(detector=detector, station=leaders[detector])
            for detector in DETECTOR_SCORES
        ),
        stations=tuple(ordered),
        rationale=reading.rationale,
        not_reported=BOTTLENECK_PARTS_AWAITED,
    )


def _by_headline(stations: Iterable[StationLoad]) -> list[StationLoad]:
    """Highest headline score first, a tie broken by the station's name."""
    score = DETECTOR_SCORES[HEADLINE_DETECTOR]
    return sorted(stations, key=lambda row: (-getattr(row, score), row.station))


GET_BOTTLENECK_SPEC = ToolSpec(
    name=GET_BOTTLENECK,
    args_model=BottleneckQuery,
    result_model=BottleneckResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "Name the bottleneck, the station that limits the line, over a sim-time window. "
        "Returns each station's utilization, mean active period, and the idle time it "
        "caused its neighbors, the station each of the three detectors names, and how "
        "many of them agree."
    ),
    since_version="0.4.0",
)


# --------------------------------------------------------------------------
# get_fleet_health
# --------------------------------------------------------------------------
#
# The fleet scores each device from the failure modes active on it, and it
# accounts for how long its detectors take to find an injected fault. Boundary
# rule A1.3 keeps twinflow.fleet out of reach, so the tool reads both through
# `FleetHealthSource`. The tool selects the devices a call asks for, orders
# them, lists the degraded and the failed, and refuses a reading that
# contradicts itself. It scores nothing.

GET_FLEET_HEALTH = "get_fleet_health"

#: The lowest and the highest rating a failure mode's severity, occurrence, or
#: detection takes.
FMEA_RATING_MIN = 1
FMEA_RATING_MAX = 10

#: The two lifecycle states a result lists devices under: the ones a health
#: score moves a device into.
_DEGRADED_STATE = "degraded"
_FAILED_STATE = "failed"

#: The most devices one result lists. A selection that holds more reports its
#: totals and says the list is cut. The devices are ordered lowest score
#: first, so a cut drops the healthiest.
FLEET_HEALTH_LIST_CAP = 200

FleetHealthPart = Literal["time_to_detect"]

#: What a result leaves out when a call narrows the devices. The time to
#: detect is accounted over the whole fleet, and beside a list of one area's
#: devices it would read as that area's.
FLEET_WIDE_PARTS: tuple[FleetHealthPart, ...] = ("time_to_detect",)

#: How far a reported detection rate may stand from the quotient of its two
#: counts. A producer divides in binary floating point.
_RATE_TOLERANCE = Decimal("1e-9")


class FleetHealthQuery(BaseModel):
    """The args model of `get_fleet_health`.

    `area` keeps the devices of one area and `device_type` the devices of one
    type. `min_severity` keeps the devices with an active failure mode whose
    severity rating is at least that, on the scale from 1 to 10.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    area: str | None = Field(default=None, min_length=1)
    device_type: str | None = Field(default=None, min_length=1)
    min_severity: int | None = Field(default=None, ge=FMEA_RATING_MIN, le=FMEA_RATING_MAX)


class FailureModeRating(BaseModel):
    """One failure mode active on a device, as the fleet rated it.

    `severity`, `occurrence`, and `detection` are the three ratings, each from
    1 to 10. `rpn` is the risk priority number, their product. `confidence` is
    the weight the health score gave the mode.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode_id: str = Field(min_length=1)
    detector_id: str = Field(min_length=1)
    severity: int = Field(ge=FMEA_RATING_MIN, le=FMEA_RATING_MAX)
    occurrence: int = Field(ge=FMEA_RATING_MIN, le=FMEA_RATING_MAX)
    detection: int = Field(ge=FMEA_RATING_MIN, le=FMEA_RATING_MAX)
    rpn: int = Field(ge=FMEA_RATING_MIN**3, le=FMEA_RATING_MAX**3)
    confidence: Decimal = Field(gt=0, le=1)


class DeviceHealth(BaseModel):
    """One device as the fleet scored it over the window.

    `health_score` runs from 0 to 100, and a higher score is a healthier
    device. It is None for a device the window holds no score for, and such a
    device lists no failure mode. `lifecycle_state` is the state the fleet's
    registry holds the device in at the end of the window.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    device_id: str = Field(min_length=1)
    device_type: str = Field(min_length=1)
    area: str = Field(min_length=1)
    lifecycle_state: str = Field(min_length=1)
    health_score: Decimal | None = Field(default=None, ge=0, le=100)
    active_modes: tuple[FailureModeRating, ...] = ()


class DetectionTime(BaseModel):
    """How long the fleet's detectors took to find the faults of one class.

    `n_detected` of the `n_injected` faults were found, `detection_rate` is
    that share, and `censored_n` counts the faults nothing had found by the end
    of the window. The five latencies are in seconds over the detected faults,
    and each is None when no fault of the class was detected.
    `mttd_from_onset_mean_s` counts from where the effect of a fault starts,
    and the other four count from the instant that effect can be seen.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    fault_class: str = Field(min_length=1)
    n_injected: int = Field(ge=1)
    n_detected: int = Field(ge=0)
    detection_rate: Decimal = Field(ge=0, le=1)
    censored_n: int = Field(ge=0)
    mttd_from_onset_mean_s: Decimal | None = Field(default=None, ge=0)
    mttd_mean_s: Decimal | None = Field(default=None, ge=0)
    p50_s: Decimal | None = Field(default=None, ge=0)
    p90_s: Decimal | None = Field(default=None, ge=0)
    max_s: Decimal | None = Field(default=None, ge=0)


class FleetHealthReading(BaseModel):
    """What a `FleetHealthSource` hands back for one window.

    `devices` holds every device of the fleet, in any order: the tool selects
    and orders them. `detection` holds one row for each class of fault the
    window injected, and it is empty when the window injected none.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    devices: tuple[DeviceHealth, ...] = Field(min_length=1)
    detection: tuple[DetectionTime, ...] = ()


class FleetHealthResult(BaseModel):
    """The result model of `get_fleet_health`.

    `devices` is ordered lowest health score first with a tie broken by the
    device's id, and a device with no score comes after every scored one, so
    the device in most need of work is the first row and nobody who reads the
    result ranks anything. `devices_selected` of the `devices_in_fleet` matched
    the call. `degraded` and `failed` list the ids of the selected devices in
    those two lifecycle states, in the same order, and each total counts them.
    `truncated` is true when the selection holds more devices than the result
    lists.

    `detection` is the time to detect by fault class, over the whole fleet. A
    call that narrows the devices gets none, and `not_reported` says so.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    area: str | None = None
    device_type: str | None = None
    min_severity: int | None = Field(default=None, ge=FMEA_RATING_MIN, le=FMEA_RATING_MAX)
    devices_in_fleet: int = Field(ge=1)
    devices_selected: int = Field(ge=0)
    devices: tuple[DeviceHealth, ...] = Field(max_length=FLEET_HEALTH_LIST_CAP)
    truncated: bool
    degraded_total: int = Field(ge=0)
    degraded: tuple[str, ...] = Field(max_length=FLEET_HEALTH_LIST_CAP)
    failed_total: int = Field(ge=0)
    failed: tuple[str, ...] = Field(max_length=FLEET_HEALTH_LIST_CAP)
    detection: tuple[DetectionTime, ...] = ()
    not_reported: tuple[FleetHealthPart, ...] = ()
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_rows_are_one_ordered_selection(self) -> Self:
        problem = _fleet_reading_problem(self.devices, self.detection)
        if problem is not None:
            raise ValueError(problem)
        ids = [row.device_id for row in self.devices]
        if list(self.devices) != _neediest_first(self.devices):
            raise ValueError(f"the devices are ordered lowest health score first, and {ids} is not")
        if not len(self.devices) <= self.devices_selected <= self.devices_in_fleet:
            raise ValueError(
                f"the result lists {len(self.devices)} of {self.devices_selected} selected "
                f"devices in a fleet of {self.devices_in_fleet}"
            )
        if self.truncated != (self.devices_selected > len(self.devices)):
            raise ValueError("truncated is true when the selection holds more than the list")
        return self

    @model_validator(mode="after")
    def _the_lists_and_the_parts_agree(self) -> Self:
        for state, listed, total in (
            (_DEGRADED_STATE, self.degraded, self.degraded_total),
            (_FAILED_STATE, self.failed, self.failed_total),
        ):
            held = tuple(row.device_id for row in self.devices if row.lifecycle_state == state)
            if listed != held or total < len(listed) or (not self.truncated and total != len(held)):
                raise ValueError(
                    f"the {state} devices among the rows are {list(held)}, and the result "
                    f"lists {list(listed)} with a total of {total}"
                )
        narrowed = (self.area, self.device_type, self.min_severity) != (None, None, None)
        awaited = FLEET_WIDE_PARTS if narrowed else ()
        if self.not_reported != awaited or (narrowed and self.detection):
            raise ValueError(
                "the time to detect is reported for the whole fleet, and named in "
                "not_reported for a call that narrows the devices"
            )
        if [row.fault_class for row in self.detection] != sorted(
            row.fault_class for row in self.detection
        ):
            raise ValueError("the fault classes are listed in order")
        return self


@runtime_checkable
class FleetHealthSource(Protocol):
    """Where `get_fleet_health` reads the fleet's scores.

    The fleet scores a device each time the failure modes active on it change,
    and it pairs the faults a run injected with the detections that found them.
    The producer is whatever holds those events. It returns a
    `FleetHealthReading` payload for the window: each device with its last
    score inside the window, and the time to detect the faults injected inside
    it.
    """

    def fleet_health(self, window: TimeWindow) -> object:
        """Every device's health over `window`, and the time to detect by fault class."""


def get_fleet_health(query: FleetHealthQuery, *, source: FleetHealthSource) -> FleetHealthResult:
    """The health of the fleet's devices over a window, from the fleet's own scores.

    The tool's own work is selection, ordering, counting, and refusal. It
    refuses a reading that lists a device or a failure mode twice, one whose
    RPN is not the product of its three ratings, one that lists failure modes
    for a device with no score, and one whose detection counts, rate, and
    latencies do not agree. It refuses an area or a device type no device of
    the fleet has and names the ones the fleet holds, because a call for a
    name the fleet lacks would otherwise read as an area with no trouble in it.
    """
    reading = FleetHealthReading.model_validate(_plain_item(source.fleet_health(query.window)))
    problem = _fleet_reading_problem(reading.devices, reading.detection)
    if problem is not None:
        raise ToolError(f"the fleet health source contradicts itself: {problem}")
    selected = list(reading.devices)
    for field, wanted in (("area", query.area), ("device_type", query.device_type)):
        if wanted is None:
            continue
        known = sorted({getattr(row, field) for row in reading.devices})
        if wanted not in known:
            raise ToolError(
                f"no device of the fleet has the {field} {wanted!r}. The fleet holds {known}"
            )
        selected = [row for row in selected if getattr(row, field) == wanted]
    floor = query.min_severity
    if floor is not None:
        selected = [
            row for row in selected if any(mode.severity >= floor for mode in row.active_modes)
        ]
    ordered = _neediest_first(selected)
    listed = ordered[:FLEET_HEALTH_LIST_CAP]
    degraded = [row.device_id for row in ordered if row.lifecycle_state == _DEGRADED_STATE]
    failed = [row.device_id for row in ordered if row.lifecycle_state == _FAILED_STATE]
    shown = {row.device_id for row in listed}
    narrowed = (query.area, query.device_type, query.min_severity) != (None, None, None)
    return FleetHealthResult(
        window=query.window,
        area=query.area,
        device_type=query.device_type,
        min_severity=query.min_severity,
        devices_in_fleet=len(reading.devices),
        devices_selected=len(ordered),
        devices=tuple(listed),
        truncated=len(ordered) > len(listed),
        degraded_total=len(degraded),
        degraded=tuple(device for device in degraded if device in shown),
        failed_total=len(failed),
        failed=tuple(device for device in failed if device in shown),
        detection=()
        if narrowed
        else tuple(sorted(reading.detection, key=lambda row: row.fault_class)),
        not_reported=FLEET_WIDE_PARTS if narrowed else (),
    )


def _neediest_first(devices: Iterable[DeviceHealth]) -> list[DeviceHealth]:
    """Lowest health score first, a tie broken by the device's id, and the
    devices with no score last."""
    return sorted(
        devices,
        key=lambda row: (
            row.health_score is None,
            row.health_score if row.health_score is not None else Decimal(0),
            row.device_id,
        ),
    )


def _fleet_reading_problem(
    devices: Iterable[DeviceHealth], detection: Iterable[DetectionTime]
) -> str | None:
    """The first way a fleet health reading contradicts itself, or None."""
    devices, detection = tuple(devices), tuple(detection)
    for what, names in (
        ("device", [row.device_id for row in devices]),
        ("fault class", [row.fault_class for row in detection]),
    ):
        repeated = sorted(name for name, count in Counter(names).items() if count > 1)
        if repeated:
            return f"a {what} is listed once, and {repeated} is listed more than once"
    for device in devices:
        modes = [mode.mode_id for mode in device.active_modes]
        if len(set(modes)) != len(modes):
            return f"device {device.device_id!r} lists a failure mode twice in {modes}"
        if device.health_score is None and modes:
            return f"device {device.device_id!r} has no health score and lists {modes}"
        for mode in device.active_modes:
            product = mode.severity * mode.occurrence * mode.detection
            if mode.rpn != product:
                return (
                    f"device {device.device_id!r} rates {mode.mode_id!r} {mode.severity} x "
                    f"{mode.occurrence} x {mode.detection}, which is {product}, and reports "
                    f"an RPN of {mode.rpn}"
                )
    for row in detection:
        problem = _detection_problem(row)
        if problem is not None:
            return f"fault class {row.fault_class!r} {problem}"
    return None


def _detection_problem(row: DetectionTime) -> str | None:
    """The first way one fault class's counts, rate, and latencies disagree."""
    if row.n_detected > row.n_injected:
        return f"reports {row.n_detected} detected of {row.n_injected} injected"
    if row.censored_n != row.n_injected - row.n_detected:
        return (
            f"reports {row.censored_n} censored, and {row.n_injected} injected less "
            f"{row.n_detected} detected is {row.n_injected - row.n_detected}"
        )
    share = Decimal(row.n_detected) / Decimal(row.n_injected)
    if abs(row.detection_rate - share) > _RATE_TOLERANCE:
        return (
            f"reports a detection rate of {row.detection_rate}, and {row.n_detected} of "
            f"{row.n_injected} is {share}"
        )
    latencies = (row.mttd_from_onset_mean_s, row.mttd_mean_s, row.p50_s, row.p90_s, row.max_s)
    if row.n_detected == 0:
        if any(value is not None for value in latencies):
            return "detected no fault and reports a time to detect"
        return None
    onset, mean, p50, p90, longest = latencies
    if onset is None or mean is None or p50 is None or p90 is None or longest is None:
        return "detected a fault and leaves a time to detect out"
    if onset < mean:
        return (
            f"reports a mean of {onset} s from the start of the effect, under the {mean} s "
            "from when the effect can be seen"
        )
    if not (p50 <= p90 <= longest and mean <= longest):
        return (
            f"reports a median of {p50} s, a 90th percentile of {p90} s, a mean of {mean} s, "
            f"and a longest of {longest} s, which are out of order"
        )
    return None


GET_FLEET_HEALTH_SPEC = ToolSpec(
    name=GET_FLEET_HEALTH,
    args_model=FleetHealthQuery,
    result_model=FleetHealthResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "Report the health of the fleet's devices, such as sensors and readers, over a "
        "sim-time window. Returns each device's health score from 0 to 100 and its "
        "lifecycle state, the severity, occurrence, detection, and RPN of each failure "
        "mode active on it, the degraded and the failed devices, and how long the "
        "detectors took to find each class of injected fault. Narrow it to one area, "
        "one device type, or the devices with a failure mode of at least a severity."
    ),
    since_version="0.4.0",
)


# --------------------------------------------------------------------------
# get_work_in_process
# --------------------------------------------------------------------------
#
# A governed metric says how much work is in process. This tool says which
# units they are. Section 5.2 adds it to the tools requirement 7 names, because
# a question that asks for the units by id has no other tool to read them from,
# and a planner with no such tool answered from whatever ids another result
# happened to hold.

GET_WORK_IN_PROCESS = "get_work_in_process"

#: The most unit ids one result lists. A line that holds more reports its
#: total and says the list is cut, so a wide plant cannot make a result
#: unbounded.
WORK_IN_PROCESS_LIST_CAP = 500


class WorkInProcessQuery(BaseModel):
    """The args model of `get_work_in_process`.

    The units are the ones in the system at the end of `window`. The start of
    the window does not narrow them: a unit created before it and still
    unfinished at its end is in process.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow


class WorkInProcessResult(BaseModel):
    """The result model of `get_work_in_process`.

    `unit_ids` holds the units in the system at `as_of_sim_ticks`, the one
    created first at the head and a tie broken by id. `total` counts all of
    them. When there are more than the result lists, `truncated` is true and
    the list holds the oldest. A line that holds nothing reports a total of
    zero and an empty list, which is a measurement and not a missing result.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    window: TimeWindow
    as_of_sim_ticks: int = Field(ge=0)
    total: int = Field(ge=0)
    unit_ids: tuple[str, ...] = Field(max_length=WORK_IN_PROCESS_LIST_CAP)
    truncated: bool
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_list_and_the_total_agree(self) -> Self:
        if self.as_of_sim_ticks != self.window.end_sim_ticks:
            raise ValueError("the units are read at the end of the window")
        if len(set(self.unit_ids)) != len(self.unit_ids):
            raise ValueError("a unit is listed once")
        if any(not unit for unit in self.unit_ids):
            raise ValueError("a unit id is not empty")
        if self.truncated != (self.total > len(self.unit_ids)) or self.total < len(self.unit_ids):
            raise ValueError(
                f"the result lists {len(self.unit_ids)} of {self.total} units and says "
                f"truncated is {self.truncated}"
            )
        return self


@runtime_checkable
class WorkInProcessSource(Protocol):
    """Where `get_work_in_process` reads the units in the system.

    The producer is whatever holds the run's tape. It returns the id of every
    unit created at or before `at_sim_ticks` that the last station had not
    completed by then, oldest first, and raises `ToolError` for an instant the
    run does not cover.
    """

    def units_in_system(self, at_sim_ticks: int) -> Iterable[str]:
        """The ids of the units in the system at `at_sim_ticks`, oldest first."""


def get_work_in_process(
    query: WorkInProcessQuery, *, source: WorkInProcessSource
) -> WorkInProcessResult:
    """The units in the system at the end of a window, by id.

    The tool counts and cuts, and keeps the source's order. It refuses a source
    that names a unit twice, since the total would then count one unit as two.
    """
    at = query.window.end_sim_ticks
    units = [str(unit) for unit in source.units_in_system(at)]
    if len(set(units)) != len(units):
        repeated = sorted(unit for unit, count in Counter(units).items() if count > 1)
        raise ToolError(f"the work in process source named {repeated} more than once")
    return WorkInProcessResult(
        window=query.window,
        as_of_sim_ticks=at,
        total=len(units),
        unit_ids=tuple(units[:WORK_IN_PROCESS_LIST_CAP]),
        truncated=len(units) > WORK_IN_PROCESS_LIST_CAP,
    )


GET_WORK_IN_PROCESS_SPEC = ToolSpec(
    name=GET_WORK_IN_PROCESS,
    args_model=WorkInProcessQuery,
    result_model=WorkInProcessResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    sim_budget=None,
    deadline_sim_s=30,
    description=(
        "List by id the units, such as pallets, that are in the system at the end of a "
        "sim-time window: created, and not yet finished at the last station. Returns "
        "the ids, oldest first, and how many there are. For how much work is in "
        "process as a figure, use a metric."
    ),
    since_version="0.4.0",
)


# --------------------------------------------------------------------------
# run_rf_whatif
# --------------------------------------------------------------------------
#
# Section 5.24 of docs/design/iot-fleet.md names four changes to an RFID
# portal that a question may ask about: one more antenna, a new aim, a new
# transmit power, and a new conveyor speed. The RF model that prices a change
# is in twinflow.sensors and the hypothesis test is in twinflow.lss, and
# boundary rule A1.3 keeps both out of reach. So the tool reads one outcome
# through `RfWhatIfRunner`. It holds the outcome to the call and names the
# parts of the design's result that no producer reports yet. It computes
# nothing.

RUN_RF_WHATIF = "run_rf_whatif"

RfChange = Literal["add_antenna", "reaim_antenna", "set_conveyor_speed", "set_power"]

#: The settings each change must carry, beside the portal.
RF_CHANGE_NEEDS: dict[RfChange, tuple[str, ...]] = {
    "add_antenna": (
        "antenna_id",
        "x_m",
        "y_m",
        "z_m",
        "azimuth_deg",
        "elevation_deg",
        "tx_power_dbm",
    ),
    "reaim_antenna": ("antenna_id",),
    "set_conveyor_speed": ("speed_mps",),
    "set_power": ("antenna_id", "tx_power_dbm"),
}

#: The settings a change may carry and need not. A new aim names the angle it
#: changes, and an angle it leaves out stays where the antenna has it.
RF_CHANGE_MAY: dict[RfChange, tuple[str, ...]] = {
    "add_antenna": (),
    "reaim_antenna": ("azimuth_deg", "elevation_deg"),
    "set_conveyor_speed": (),
    "set_power": (),
}

RfWhatIfPart = Literal["downstream_throughput", "hardware_cost"]

#: The parts of section 5.24's result that no producer reports yet: what the
#: change does to the twin's throughput downstream of the portal, and what the
#: hardware costs. A result names them in `not_reported`.
RF_WHATIF_PARTS_AWAITED: tuple[RfWhatIfPart, ...] = ("downstream_throughput", "hardware_cost")


class RfWhatIfRequest(BaseModel):
    """The args model of `run_rf_whatif`: one change to one portal.

    `change` names the change, and each change reads its own settings:

        reaim_antenna       antenna_id, and azimuth_deg or elevation_deg or both
        set_power           antenna_id, tx_power_dbm
        add_antenna         antenna_id of the new antenna, x_m, y_m, z_m,
                            azimuth_deg, elevation_deg, tx_power_dbm
        set_conveyor_speed  speed_mps

    A setting the change does not read is left null. The test runs on
    `replications` read-rate samples of each arm, each the share read of
    `passes` tag passes. Two replications is the least a test can run on.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    portal_id: str = Field(min_length=1)
    change: RfChange
    antenna_id: str | None = Field(default=None, min_length=1)
    x_m: Decimal | None = None
    y_m: Decimal | None = None
    z_m: Decimal | None = None
    azimuth_deg: Decimal | None = Field(default=None, ge=-180, le=180)
    elevation_deg: Decimal | None = Field(default=None, ge=-90, le=90)
    tx_power_dbm: Decimal | None = None
    speed_mps: Decimal | None = Field(default=None, gt=0)
    replications: int = Field(ge=2, le=1000)
    passes: int = Field(ge=1, le=100_000)
    seed: int = Field(ge=0)

    @model_validator(mode="after")
    def _the_change_carries_its_own_settings(self) -> Self:
        needs, may = RF_CHANGE_NEEDS[self.change], RF_CHANGE_MAY[self.change]
        settings = sorted({name for names in RF_CHANGE_NEEDS.values() for name in names})
        missing = [name for name in needs if getattr(self, name) is None]
        if missing:
            raise ValueError(
                f"{self.change} needs {list(needs)}, and the call leaves out {missing}"
            )
        if may and all(getattr(self, name) is None for name in may):
            raise ValueError(f"{self.change} changes one of {list(may)}, and the call names none")
        extra = [
            name
            for name in settings
            if name not in needs and name not in may and getattr(self, name) is not None
        ]
        if extra:
            raise ValueError(
                f"{self.change} reads {[*needs, *may]} and no other setting, and the call "
                f"carries {extra}. Leave them null"
            )
        return self


class RfLevels(BaseModel):
    """One measure of a portal before a change and after it, and the change.

    `delta` is `after` less `before`. A result that holds all three never
    leaves a reader to subtract.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    before: Decimal
    after: Decimal
    delta: Decimal

    @model_validator(mode="after")
    def _the_change_is_the_difference(self) -> Self:
        if self.delta != self.after - self.before:
            raise ValueError(
                f"the change is after less before, {self.after - self.before}, and the "
                f"levels say {self.delta}"
            )
        return self


class RfWhatIfOutcome(BaseModel):
    """What an `RfWhatIfRunner` hands back for one call.

    `read_rate` is the chance a tag is read at its own portal, as the RF model
    computes it, and `cross_read_rate` is the chance a tag is read at a portal
    it is not at. `throughput_cost` is the share of the conveyor's speed the
    setting gives up. `compliant` is true when every antenna of the changed
    portal radiates inside its band's regulatory limit.

    `test` is the hypothesis engine's verdict on the read-rate samples of the
    two arms. It is absent in one case, which `test_note` states: every
    replication read the same share in both arms, so there is no variance for
    a test to run on.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    read_rate: RfLevels
    cross_read_rate: RfLevels
    throughput_cost: RfLevels
    compliant: bool
    test: WhatIfTest | None
    test_note: str | None = None
    replications: int = Field(ge=2)
    passes: int = Field(ge=1)
    seed: int = Field(ge=0)

    @model_validator(mode="after")
    def _a_verdict_or_the_reason_for_none(self) -> Self:
        if (self.test is None) == (self.test_note is None):
            raise ValueError("an RF what-if reports its test verdict, or says why no test ran")
        for name in ("read_rate", "cross_read_rate"):
            levels: RfLevels = getattr(self, name)
            if not (0 <= levels.before <= 1 and 0 <= levels.after <= 1):
                raise ValueError(
                    f"{name} is a share between 0 and 1, and {levels.before} to "
                    f"{levels.after} is not"
                )
        return self


class RfWhatIfResult(RfWhatIfOutcome):
    """The result model of `run_rf_whatif`.

    The outcome of the runner, with the portal and the change it answers, and
    `not_reported` naming the parts of section 5.24's result that are absent.
    Each rate is a ratio: 0.97 is 97 percent.
    """

    portal_id: str = Field(min_length=1)
    change: RfChange
    unit: Literal["ratio"] = "ratio"
    not_reported: tuple[RfWhatIfPart, ...] = ()
    result_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _a_part_is_named_once(self) -> Self:
        if len(set(self.not_reported)) != len(self.not_reported):
            raise ValueError(f"not_reported names a part twice in {self.not_reported}")
        return self


@runtime_checkable
class RfWhatIfRunner(Protocol):
    """The RF model and the hypothesis engine, as `run_rf_whatif` reads them.

    The runner holds a dock scene. It applies the change to a copy of the
    portal, computes the read rate, the cross-read rate, and the throughput
    cost before and after, samples the read rate of both arms on common random
    numbers, hands the samples to the hypothesis engine, and returns an
    `RfWhatIfOutcome` payload. It raises `ToolError` for a portal or an antenna
    the scene does not hold.
    """

    def run(self, request: RfWhatIfRequest) -> object:
        """Price the change `request` names and return the outcome."""


def run_rf_whatif(request: RfWhatIfRequest, *, runner: RfWhatIfRunner) -> RfWhatIfResult:
    """Run one RF what-if through the injected runner and hold it to the call.

    The tool's own work is refusal and completion, never computation. It
    refuses an outcome that answers a different question: another seed, another
    count of replications, or another count of passes. It names the parts of
    the design's result that no producer reports.
    """
    outcome = RfWhatIfOutcome.model_validate(_plain_item(runner.run(request)))
    asked = (request.seed, request.replications, request.passes)
    answered = (outcome.seed, outcome.replications, outcome.passes)
    if answered != asked:
        raise ToolError(
            f"the runner answered seed {outcome.seed} with {outcome.replications} "
            f"replications of {outcome.passes} passes; the call asked for seed "
            f"{request.seed} with {request.replications} of {request.passes}"
        )
    return RfWhatIfResult(
        **{name: getattr(outcome, name) for name in RfWhatIfOutcome.model_fields},
        portal_id=request.portal_id,
        change=request.change,
        not_reported=RF_WHATIF_PARTS_AWAITED,
    )


RUN_RF_WHATIF_SPEC = ToolSpec(
    name=RUN_RF_WHATIF,
    args_model=RfWhatIfRequest,
    result_model=RfWhatIfResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.SIMULATE,
    cost_class=CostClass.SIM,
    sim_budget="per_whatif",
    deadline_sim_s=600,
    description=(
        "Price one change to an RFID portal: one more antenna, a new aim, a new transmit "
        "power, or a new conveyor speed. Returns the read rate, the cross-read rate, and "
        "the share of conveyor speed given up, each before and after the change, whether "
        "the portal stays inside its regulatory limit, and the hypothesis-test verdict on "
        "the read rate."
    ),
    since_version="0.4.0",
)


#: Grain entries that are spans of time. A value belongs to a member of any
#: other entry: a station, a zone, a SKU.
_TIME_GRAINS = ("hour", "shift")


def _metric_line(metric: Mapping[str, Any]) -> str:
    """One metric as a planner reads it, from the governed definition alone.

    A grain with no `facility` entry declares no value for the facility as a
    whole. The line says so, and names what to filter or slice by: a planner
    shown `By station, hour` alone sent a per-station metric no station on its
    first call every time.
    """
    grain = tuple(str(g) for g in metric.get("grain") or ())
    line = (
        f"{metric['id']}: {metric.get('title') or 'untitled'}. Unit {metric.get('unit')}. "
        f"By {', '.join(grain) or 'nothing'}."
    )
    members = [g for g in grain if g != "facility" and g not in _TIME_GRAINS]
    if "facility" not in grain and members:
        one = " or ".join(members)
        line += f" No facility-wide value: filter it to one {one}, or slice it by {one}."
    return line


def build_default_registry(
    *,
    metrics_path: str | Path,
    schemas_root: Path | None = None,
    findings: FindingsSource | None = None,
    incident_memory: IncidentMemory | None = None,
    capability: CapabilityEngine | None = None,
    artifacts: ArtifactSink | None = None,
    whatif: WhatIfRunner | None = None,
    metric_values: MetricValueSource | None = None,
    bottleneck: BottleneckSource | None = None,
    work_in_process: WorkInProcessSource | None = None,
    rf_whatif: RfWhatIfRunner | None = None,
    fleet_health: FleetHealthSource | None = None,
) -> ToolRegistry:
    """The registry the agent runtime, MCP, and REST all start from.

    The registry is loaded once and closed over rather than read per call, so a
    hundred tool calls in one session parse the file once and every call in that
    session sees one version of the governed layer.

    `query_metric` is always registered, and `metric_values` is where it reads
    a value; without one it resolves the definition and reports the value as
    awaiting E26. Each of the other tools is registered
    when its producer is passed and not otherwise: a tool with no producer can
    only refuse, and advertising it would invite a planner to plan a call that
    cannot succeed. `findings` brings `get_findings` and `explain_finding`;
    `incident_memory` fills `explain_finding`'s similar cases and is optional,
    because its absence is a declared status rather than a failure;
    `capability` brings `run_capability_report` and needs `artifacts` to write
    to; `whatif` brings `run_whatif`; `bottleneck` brings `get_bottleneck`;
    `work_in_process` brings `get_work_in_process`; `rf_whatif` brings
    `run_rf_whatif`; `fleet_health` brings `get_fleet_health`.
    """
    document, _diagnostics = load_metrics(metrics_path, schemas_root=schemas_root)
    declared = [m for m in document.get("metrics") or () if m.get("id")]
    registry = ToolRegistry(
        metric_ids=(str(m["id"]) for m in declared),
        metric_lines=(_metric_line(m) for m in declared),
    )
    registry.register(QUERY_METRIC_SPEC, lambda args: _resolve(args, document, metric_values))
    if incident_memory is not None and findings is None:
        raise ToolSpecError("incident memory explains findings, so it needs a findings source")
    if findings is not None:
        source = findings
        registry.register(GET_FINDINGS_SPEC, lambda args: get_findings(args, source=source))
        registry.register(
            EXPLAIN_FINDING_SPEC,
            lambda args: explain_finding(args, source=source, memory=incident_memory),
        )
    if capability is not None:
        if artifacts is None:
            raise ToolSpecError(
                f"{RUN_CAPABILITY_REPORT} returns an artifact path, so it needs an artifact sink"
            )
        engine, sink = capability, artifacts
        registry.register(
            RUN_CAPABILITY_REPORT_SPEC,
            lambda args: _capability_report(args, document, engine, sink),
        )
    if whatif is not None:
        runner = whatif
        units = {str(m["id"]): str(m["unit"]) for m in declared if m.get("unit")}
        registry.register(
            RUN_WHATIF_SPEC, lambda args: run_whatif(args, runner=runner, units=units)
        )
    if bottleneck is not None:
        detectors = bottleneck
        registry.register(GET_BOTTLENECK_SPEC, lambda args: get_bottleneck(args, source=detectors))
    if work_in_process is not None:
        tape = work_in_process
        registry.register(
            GET_WORK_IN_PROCESS_SPEC, lambda args: get_work_in_process(args, source=tape)
        )
    if rf_whatif is not None:
        portals = rf_whatif
        registry.register(RUN_RF_WHATIF_SPEC, lambda args: run_rf_whatif(args, runner=portals))
    if fleet_health is not None:
        fleet = fleet_health
        registry.register(GET_FLEET_HEALTH_SPEC, lambda args: get_fleet_health(args, source=fleet))
    return registry


# --------------------------------------------------------------------------
# internals
# --------------------------------------------------------------------------


def _canonical_sha256(model: BaseModel) -> str:
    """A digest over canonical JSON: sorted keys, no incidental whitespace.

    Sorted rather than declaration-ordered so the value survives a field being
    reordered in the model, which is a change no recorded run should notice.

    `ensure_ascii` is left at its default, which is the spelling every other
    canonical encoding in this repository uses: the determinism hash in
    `twinflow-schemas`, the historian's snapshot hash, and the API's cursor and
    ETag. A tool call carrying a non-ASCII argument would otherwise hash here
    over different bytes than the same value hashes over anywhere else, and one
    system with two canonical forms has none.
    """
    payload = canonical_json(model.model_dump(mode="json"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _repair_prompt(model: type[BaseModel], error: ValidationError) -> str:
    """The feedback an emitter gets after a schema failure.

    It names the fields rather than pasting the whole schema, because the retry
    exists to fix a specific miss and a full schema restates what the emitter
    already had.
    """
    problems = "; ".join(
        f"{'.'.join(str(p) for p in item['loc']) or '<root>'}: {item['msg']}"
        for item in error.errors()
    )
    return f"{model.__name__} rejected that emission: {problems}. Emit {model.__name__} again."


def _plain_item(item: object) -> object:
    """A port's item as plain data. A pydantic model goes through its JSON form
    so an enum member arrives as the string the wire carries."""
    if isinstance(item, BaseModel):
        return item.model_dump(mode="json", by_alias=True)
    return item


def _read_findings(source: FindingsSource, window: TimeWindow | None) -> list[FindingRecord]:
    records = [FindingRecord.model_validate(_plain_item(f)) for f in source.findings(window)]
    ids = sorted(r.finding_id for r in records)
    repeated = sorted({a for a, b in zip(ids, ids[1:], strict=False) if a == b})
    if repeated:
        raise ToolError(
            f"the findings source returned {repeated} more than once. A finding id is a "
            f"content address, so two records under one id are two claims about one finding"
        )
    return records


def _ordered(findings: Iterable[FindingRecord]) -> list[FindingRecord]:
    """Severity descending, then detection time, then evidence start, then id."""

    def key(f: FindingRecord) -> tuple[int, float, int, str]:
        time = f.detected_sim_time
        return (
            -f.severity.ordinal,
            float("inf") if time is None else time,
            f.evidence_window.start_index,
            f.finding_id,
        )

    return sorted(findings, key=key)


def _evidence_refs(finding: FindingRecord) -> tuple[EvidenceRef, ...]:
    refs: list[EvidenceRef] = []
    query_ids = (finding.evidence_window.query_result_id, finding.evidence.get("query_result_id"))
    for rid in dict.fromkeys(q for q in query_ids if q):
        refs.append(EvidenceRef(kind="query_result", id=str(rid)))
    for kind, key in (("chart", "chart_id"), ("fit", "fit_id")):
        value = finding.evidence.get(key)
        if value:
            refs.append(EvidenceRef.model_validate({"kind": kind, "id": str(value)}))
    return tuple(refs)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _digest(finding: FindingRecord) -> FindingDigest:
    evidence = finding.evidence
    return FindingDigest(
        finding_id=finding.finding_id,
        kind=finding.kind,
        severity=finding.severity.level,
        subject=finding.subject,
        producer_id=finding.producer_id,
        detected_sim_time=finding.detected_sim_time,
        evidence_window=finding.evidence_window,
        evidence_refs=_evidence_refs(finding),
        suggested_next_tool=finding.suggested_next_tool,
        state=finding.state,
        rule_id=_text(evidence.get("rule_id")),
        rule_statement=_text(evidence.get("rule_statement")),
        direction=_text(evidence.get("direction")),
        case_ids=tuple(str(case) for case in evidence.get("case_ids") or ()),
    )


def _chart_state(evidence: dict[str, Any]) -> ChartState | None:
    """The chart behind an SPC finding. Other evidence kinds have no chart."""
    chart_id = evidence.get("chart_id")
    if not chart_id:
        return None
    limits = evidence.get("limits") or {}
    return ChartState(
        chart_id=str(chart_id),
        fit_id=None if evidence.get("fit_id") is None else str(evidence["fit_id"]),
        stream=None if evidence.get("stream") is None else str(evidence["stream"]),
        direction=None if evidence.get("direction") is None else str(evidence["direction"]),
        limits={str(k): float(v) for k, v in sorted(limits.items()) if v is not None},
        open=None if evidence.get("open") is None else bool(evidence["open"]),
    )


class _CapabilitySpecPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    metric: str = ""
    lsl: float | None = None
    usl: float | None = None
    target: float | None = None


class _PpmRowPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    total: float


class _PpmPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    observed: _PpmRowPayload


class _CapabilityPayload(BaseModel):
    """The part of `twinflow.lss.CapabilityResult` the headline quotes.

    Inbound, so the fields the headline does not quote are dropped rather than
    refused; the ones it does quote are required.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    spec: _CapabilitySpecPayload
    n: int
    mean: float
    sigma_within: float
    sigma_overall: float
    cp: float | None
    cpk: float
    pp: float | None
    ppk: float
    cpk_ci: CpkBounds
    cpk_target: float
    sigma_level_shifted: float
    ppm: _PpmPayload
    n_required: int | None = None
    stability: Literal["stable", "unstable", "not_checked"]
    verdict: Literal["capable", "unproven", "shortfall"]


def _capability_report(
    request: CapabilityRequest, document: Any, engine: CapabilityEngine, sink: ArtifactSink
) -> CapabilityReport:
    echo = _metric_echo(request.metric, document)
    payload = _CapabilityPayload.model_validate(
        _plain_item(engine.capability(request.metric, request.window, request.spec_limits))
    )
    spec = payload.spec
    if spec.metric and spec.metric != request.metric:
        raise ToolError(
            f"the engine answered for {spec.metric!r}; the call asked for {request.metric!r}"
        )
    asked = request.spec_limits
    if asked is not None and (asked.lsl, asked.usl, asked.target) != (
        spec.lsl,
        spec.usl,
        spec.target,
    ):
        raise ToolError(
            f"the engine studied limits lsl={spec.lsl} usl={spec.usl} target={spec.target}; "
            f"the call supplied lsl={asked.lsl} usl={asked.usl} target={asked.target}"
        )
    headline = CapabilityHeadline(
        n=payload.n,
        mean=payload.mean,
        sigma_within=payload.sigma_within,
        sigma_overall=payload.sigma_overall,
        lsl=spec.lsl,
        usl=spec.usl,
        target=spec.target,
        cp=payload.cp,
        cpk=payload.cpk,
        pp=payload.pp,
        ppk=payload.ppk,
        cpk_ci=payload.cpk_ci,
        cpk_target=payload.cpk_target,
        sigma_level_shifted=payload.sigma_level_shifted,
        ppm_observed_total=payload.ppm.observed.total,
        n_required=payload.n_required,
        stability=payload.stability,
        verdict=payload.verdict,
    )
    content = _render_capability(echo, request, headline).encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()
    suffix = "json" if request.format == "json" else "md"
    path = sink.write(f"capability/{request.metric}/{digest[:16]}.{suffix}", content)
    return CapabilityReport(
        metric=echo,
        window=request.window,
        format=request.format,
        artifact_path=path,
        artifact_sha256=digest,
        headline=headline,
        result_ids=(),
    )


def _render_capability(
    echo: MetricDefinitionEcho, request: CapabilityRequest, headline: CapabilityHeadline
) -> str:
    """The report body, a function of its inputs alone, so its digest is too."""
    if request.format == "json":
        return canonical_json(
            {
                "headline": headline.model_dump(mode="json"),
                "metric": echo.model_dump(mode="json"),
                "tool": RUN_CAPABILITY_REPORT,
                "window": request.window.model_dump(mode="json"),
            }
        )
    rows = [
        f"| {name} | {'' if value is None else value} |"
        for name, value in headline.model_dump(mode="json").items()
        if not isinstance(value, dict)
    ]
    ci = headline.cpk_ci
    return "\n".join(
        [
            f"# Capability: {echo.title}",
            "",
            f"Metric `{echo.id}` in {echo.unit}, sim ticks "
            f"{request.window.start_sim_ticks} to {request.window.end_sim_ticks}.",
            "",
            "| Figure | Value |",
            "|---|---|",
            *rows,
            f"| cpk_ci | {ci.lower} to {ci.upper} at {ci.level} ({ci.method}) |",
            "",
        ]
    )
