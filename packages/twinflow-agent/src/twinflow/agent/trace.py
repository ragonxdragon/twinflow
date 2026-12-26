"""The execution trace: every tool call and query, with a citable result id (E26a).

docs/design/ai-layer.md section 5.3.2(a) says the model may emit a metric
selection or SQL and may not emit a computed number, and that the composer
receives the ledger as the only source of numerals. This module is that ledger
for the agent. Every tool invocation and every executed query is recorded with a
stable result id and the values it returned, so an answer can cite them and the
grounding checker can hold the answer to them.

It satisfies `twinflow.accuracy.LedgerLike`, `IdentifierLedger`, and
`WindowedLedger` structurally. The accuracy brick declares those protocols and
never imports this module, which is what lets a team with its own agent use the
checker without this package (D-09, D-10).

Result ids
----------
An id is `r<seq>-<digest>`: the position of the entry in the trace, zero-padded,
and the first twelve hex digits of a SHA-256 over the canonical JSON of the
entry's kind, name, argument digest, and position. No uuid4, no clock, and no
counter shared across traces, so the same calls in the same order produce the
same ids on every run and every machine, which is what lets an id appear in a
hashed event log (C1). The position is part of the digest so two identical calls
in one trace stay two citable entries, and the digest is part of the id so an id
copied from one trace into another with different calls names nothing there.

What enters the ledger
----------------------
Section 3.1: `result_ids` is a subset of the entries produced by calls that
returned successfully, and a failed tool contributes nothing. A failure is still
recorded, because a transcript that hides a failed call hides why the agent
abstained, but its entry carries no numerals, no identifiers, and no windows, and
`cite` refuses it.

Queries reach the trace through `TracingExecutor`, the wrapper `tracing`
returns. It satisfies `twinflow.accuracy.ExecutorLike`, so the verification
loop of E26c runs through it unchanged and every attempt it makes is recorded.

Determinism. Nothing here reads a clock, draws a random number, or iterates an
unordered collection; every walk over a mapping sorts its keys.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from twinflow.accuracy import ExecutorLike, LedgerNumeral, ResultId, SimTickWindow
from twinflow.agent.tools import (
    BottleneckResult,
    FleetHealthResult,
    MetricQueryResult,
    RfWhatIfResult,
    ToolCall,
    ToolResult,
    WhatIfResult,
)
from twinflow.schemas import canonical_json

if TYPE_CHECKING:
    from twinflow.agent.autonomy import AutonomyTier
    from twinflow.agent.tools import ToolRegistry

#: Fields that hold the citations of a result rather than its values. A result
#: id is a name, and a name entering the ledger as a number would be citable.
_NOT_VALUES = frozenset({"result_ids"})


class EntryKind(StrEnum):
    TOOL = "tool"
    QUERY = "query"


class UnknownResult(KeyError):
    """A result id this trace never issued, or one whose call failed."""


@dataclass(frozen=True, slots=True)
class TraceEntry:
    """One recorded execution. Immutable once the trace issues its id."""

    result_id: ResultId
    seq: int
    kind: EntryKind
    name: str
    args_sha256: str
    ok: bool
    error: str | None = None
    numerals: tuple[LedgerNumeral, ...] = ()
    identifiers: tuple[str, ...] = ()
    windows: tuple[SimTickWindow, ...] = ()
    row_count: int | None = None
    scalars: Mapping[str, Decimal] = field(default_factory=dict)
    value: Any = field(default=None, compare=False, repr=False)

    def as_record(self) -> dict[str, Any]:
        """The JSON-safe form a transcript stores. Excludes `value`, whose
        content is already represented by the numerals and identifiers."""
        return {
            "result_id": self.result_id,
            "seq": self.seq,
            "kind": str(self.kind),
            "name": self.name,
            "args_sha256": self.args_sha256,
            "ok": self.ok,
            "error": self.error,
            "row_count": self.row_count,
            "numerals": [
                {
                    "path": n.path,
                    "value": str(n.value),
                    "unit": n.unit,
                    "magnitude_class": n.magnitude_class,
                }
                for n in self.numerals
            ],
            "identifiers": list(self.identifiers),
            "windows": [[w.start, w.end] for w in self.windows],
        }


class ExecutionTrace:
    """The ordered record of one question's executions, and the ledger over it."""

    def __init__(self) -> None:
        self._entries: list[TraceEntry] = []
        self._by_id: dict[ResultId, TraceEntry] = {}

    # -- recording ---------------------------------------------------------

    def record_tool(
        self, result: ToolResult, *, units: Mapping[str, str] | None = None
    ) -> ResultId:
        """Record a tool result that validated, and every number it carries.

        `units` maps a value path (as `TraceEntry.numerals` spells it) to the
        unit the producer declares. A `query_metric` result declares its own:
        the value is in the governed metric's unit.
        """
        call = result.call
        declared = dict(_declared_units(result.value))
        declared.update(units or {})
        payload = _plain(result.value)
        return self._append(
            EntryKind.TOOL,
            call.tool,
            call.args_sha256,
            ok=True,
            numerals_from=lambda rid: _numerals(rid, payload, declared),
            identifiers=_identifiers(payload),
            windows_from=lambda rid: _windows(rid, _plain(call.args)),
            value=result.value,
        )

    def record_tool_failure(self, call: ToolCall, error: BaseException | str) -> ResultId:
        """Record a call that raised, timed out, or returned an invalid result.

        The entry carries the error text and contributes nothing to the ledger.
        """
        return self._append(
            EntryKind.TOOL, call.tool, call.args_sha256, ok=False, error=_error_text(error)
        )

    def invoke(
        self, registry: ToolRegistry, call: ToolCall, *, tier: AutonomyTier
    ) -> tuple[ToolResult, ResultId]:
        """Run a call through the registry and record what happened.

        A failure is recorded and then re-raised, so the caller sees it exactly
        as it would without the trace, and the transcript still holds it.
        """
        try:
            result = registry.invoke(call, tier=tier)
        except Exception as error:
            self.record_tool_failure(call, error)
            raise
        return result, self.record_tool(result)

    def record_query(
        self,
        sql: str,
        *,
        scalars: Mapping[str, Decimal | int | float] | None = None,
        rows: Sequence[Mapping[str, Any]] = (),
        row_count: int | None = None,
        units: Mapping[str, str] | None = None,
        window: tuple[int, int] | None = None,
        value: Any = None,
    ) -> ResultId:
        """Record an executed query and the values it returned.

        `scalars` are the values the answer may cite, keyed by name, and enter
        the ledger at path `scalars.<name>`. Numeric cells of `rows` enter at
        `rows[<i>].<column>`. `units` maps either path form to a unit, and a
        bare scalar name is accepted for `scalars.<name>`.
        """
        normalized = {str(k): _decimal(v) for k, v in sorted((scalars or {}).items())}
        declared = {
            (k if k.startswith(("scalars.", "rows[")) else f"scalars.{k}"): u
            for k, u in sorted((units or {}).items())
        }
        payload: dict[str, Any] = {"scalars": normalized, "rows": [dict(r) for r in rows]}
        count = row_count if row_count is not None else len(rows)
        return self._append(
            EntryKind.QUERY,
            "sql",
            _sha256(canonical_json({"sql": sql})),
            ok=True,
            numerals_from=lambda rid: _numerals(rid, payload, declared),
            identifiers=_identifiers({"rows": payload["rows"]}),
            windows_from=lambda rid: (SimTickWindow(rid, *window),) if window else (),
            row_count=count,
            scalars=normalized,
            value=value,
        )

    def record_query_failure(self, sql: str, error: BaseException | str) -> ResultId:
        return self._append(
            EntryKind.QUERY,
            "sql",
            _sha256(canonical_json({"sql": sql})),
            ok=False,
            error=_error_text(error),
        )

    def tracing(self, executor: ExecutorLike) -> TracingExecutor:
        """Wrap an executor so every query it runs is recorded here.

        Pass the wrapper to `twinflow.accuracy.RepairLoop.run`, and every
        attempt the loop makes, including the ones it repairs, enters the trace.
        """
        return TracingExecutor(executor, self)

    # -- the ledger --------------------------------------------------------

    def numerals(self) -> Iterator[LedgerNumeral]:
        """Every value a successful execution returned, in trace order."""
        for entry in self._entries:
            yield from entry.numerals

    def identifiers(self) -> Iterator[tuple[ResultId, str]]:
        for entry in self._entries:
            for text in entry.identifiers:
                yield entry.result_id, text

    def windows(self) -> Iterator[SimTickWindow]:
        for entry in self._entries:
            yield from entry.windows

    def get(self, rid: ResultId) -> TraceEntry:
        try:
            return self._by_id[rid]
        except KeyError:
            raise UnknownResult(f"no entry {rid!r} in this trace") from None

    def entries(self) -> tuple[TraceEntry, ...]:
        return tuple(self._entries)

    def result_ids(self, *, include_failed: bool = False) -> tuple[ResultId, ...]:
        """The ids an answer may cite, in trace order."""
        return tuple(e.result_id for e in self._entries if include_failed or e.ok)

    def cite(self, rids: Iterable[ResultId]) -> tuple[ResultId, ...]:
        """Validate a citation list against this trace and return it sorted.

        An id the trace never issued, or one whose call failed, is refused: a
        citation of nothing is the failure the ledger exists to make impossible.
        """
        cited = sorted(set(rids))
        for rid in cited:
            entry = self.get(rid)
            if not entry.ok:
                raise UnknownResult(f"{rid!r} records a failed call and supports no number")
        return tuple(cited)

    def digest(self) -> str:
        """SHA-256 over the canonical form of every entry, in order. Two traces
        of the same calls with the same results have the same digest."""
        return _sha256(canonical_json([e.as_record() for e in self._entries]))

    def __len__(self) -> int:
        return len(self._entries)

    # -- internals ---------------------------------------------------------

    def _append(
        self,
        kind: EntryKind,
        name: str,
        args_sha256: str,
        *,
        ok: bool,
        error: str | None = None,
        numerals_from: Any = None,
        identifiers: Iterable[str] = (),
        windows_from: Any = None,
        row_count: int | None = None,
        scalars: Mapping[str, Decimal] | None = None,
        value: Any = None,
    ) -> ResultId:
        seq = len(self._entries)
        rid = result_id_for(kind, name, args_sha256, seq)
        entry = TraceEntry(
            result_id=rid,
            seq=seq,
            kind=kind,
            name=name,
            args_sha256=args_sha256,
            ok=ok,
            error=error,
            numerals=tuple(numerals_from(rid)) if ok and numerals_from else (),
            identifiers=tuple(identifiers) if ok else (),
            windows=tuple(windows_from(rid)) if ok and windows_from else (),
            row_count=row_count if ok else None,
            scalars=dict(scalars or {}) if ok else {},
            value=value if ok else None,
        )
        self._entries.append(entry)
        self._by_id[rid] = entry
        return rid


@dataclass(frozen=True, slots=True)
class TracedResult:
    """An executor's result with the result id the trace gave it.

    It satisfies `twinflow.accuracy.ResultLike`, so the verification loop
    reads it exactly as it would read the result underneath.
    """

    result_id: ResultId
    inner: Any = field(repr=False)

    @property
    def error(self) -> str | None:
        return self.inner.error

    @property
    def row_count(self) -> int:
        return self.inner.row_count

    @property
    def scalars(self) -> Mapping[str, Decimal]:
        return self.inner.scalars


class TracingExecutor:
    """An executor that records every query it runs in an `ExecutionTrace`.

    A query that raises, or returns with `error` set, is recorded as a failure
    and contributes nothing to the ledger. One that returns rows is recorded
    with its scalars and its rows, whatever the verification loop later decides
    about it: the trace records what executed, and the loop decides what ships.
    """

    def __init__(self, executor: ExecutorLike, trace: ExecutionTrace) -> None:
        self._executor = executor
        self._trace = trace

    def run_sql(self, sql: str, *, limits: Any) -> TracedResult:
        try:
            result = self._executor.run_sql(sql, limits=limits)
        except Exception as error:
            self._trace.record_query_failure(sql, error)
            raise
        if result.error is not None:
            return TracedResult(self._trace.record_query_failure(sql, result.error), result)
        rid = self._trace.record_query(
            sql,
            scalars=result.scalars,
            rows=tuple(getattr(result, "rows", ()) or ()),
            row_count=result.row_count,
            units=getattr(result, "units", None),
            value=result,
        )
        return TracedResult(rid, result)


def result_id_for(kind: EntryKind | str, name: str, args_sha256: str, seq: int) -> ResultId:
    """The id an entry gets: its position, and a digest over what it was.

    Public so a reader of a recorded transcript can recompute an id from the
    entry and confirm nobody edited it.
    """
    if seq < 0:
        raise ValueError("a trace position is never negative")
    digest = _sha256(
        canonical_json({"kind": str(kind), "name": name, "args_sha256": args_sha256, "seq": seq})
    )
    return f"r{seq:04d}-{digest[:12]}"


# --------------------------------------------------------------------------
# Walking a result
# --------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """A pydantic model as plain Python, Decimals kept as Decimals."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="python")
    return value


def _declared_units(value: Any) -> Iterator[tuple[str, str]]:
    """The units a result model declares about itself."""
    if isinstance(value, MetricQueryResult):
        yield "value", value.metric.unit
        for index in range(len(value.rows)):
            yield f"rows[{index}].value", value.metric.unit
    if isinstance(value, WhatIfResult):
        for index, delta in enumerate(value.kpi_deltas):
            if delta.unit is None:
                continue
            for part in _KPI_QUANTITIES:
                yield f"kpi_deltas[{index}].{part}", delta.unit
    if isinstance(value, BottleneckResult):
        for index in range(len(value.stations)):
            for part, unit in _STATION_LOAD_UNITS:
                yield f"stations[{index}].{part}", unit
    if isinstance(value, RfWhatIfResult):
        for measure in _RF_SHARES:
            for part in ("before", "after", "delta"):
                yield f"{measure}.{part}", value.unit
    if isinstance(value, FleetHealthResult):
        for index in range(len(value.detection)):
            for part, unit in _DETECTION_TIME_UNITS:
                yield f"detection[{index}].{part}", unit


#: The parts of one what-if KPI that are quantities in the KPI's unit: the
#: change, its interval, and the four levels.
_KPI_QUANTITIES = (
    "value",
    "interval.lower",
    "interval.upper",
    "baseline_mean",
    "variant_mean",
    "baseline_at_seed",
    "variant_at_seed",
)


#: The scores of one station in a bottleneck result, each with its unit. The
#: share of a window is spelled `ratio`, as the governed utilization metric
#: spells it.
_STATION_LOAD_UNITS = (
    ("utilization", "ratio"),
    ("mean_active_period_s", "s"),
    ("caused_idle_s", "s"),
)


#: The quantities of one fault class in a fleet health result, each with its
#: unit: the share of the injected faults that were found, and the five
#: latencies. A health score and a rating are numbers with no unit.
_DETECTION_TIME_UNITS = (
    ("detection_rate", "ratio"),
    ("mttd_from_onset_mean_s", "s"),
    ("mttd_mean_s", "s"),
    ("p50_s", "s"),
    ("p90_s", "s"),
    ("max_s", "s"),
)


#: The measures of an RF what-if, each a share: of the tag passes that were
#: read, of the tags read at a portal they were not at, and of the conveyor's
#: speed.
_RF_SHARES = ("read_rate", "cross_read_rate", "throughput_cost")


def _leaves(payload: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Every leaf under a payload with its path, mappings walked in key order."""
    if isinstance(payload, Mapping):
        for key in sorted(payload, key=str):
            if str(key) in _NOT_VALUES:
                continue
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _leaves(payload[key], path)
    elif isinstance(payload, (list, tuple)):
        for index, item in enumerate(payload):
            yield from _leaves(item, f"{prefix}[{index}]")
    else:
        yield prefix, payload


def _numerals(rid: ResultId, payload: Any, units: Mapping[str, str]) -> Iterator[LedgerNumeral]:
    for path, leaf in _leaves(payload):
        if isinstance(leaf, bool) or not isinstance(leaf, (int, float, Decimal)):
            continue
        number = _decimal(leaf)
        if not number.is_finite():
            continue
        yield LedgerNumeral(rid, path, number, units.get(path))


def _identifiers(payload: Any) -> tuple[str, ...]:
    """String leaves, and integer leaves whose key names an id.

    The identifier allowance matches a reference such as `station 4` against a
    string a result carried, so an integer `station_id: 4` is offered as the
    string `4` as well as entering the ledger as a value.
    """
    found: list[str] = []
    for path, leaf in _leaves(payload):
        key = path.rsplit(".", 1)[-1]
        if isinstance(leaf, str):
            found.append(leaf)
        elif (
            isinstance(leaf, int)
            and not isinstance(leaf, bool)
            and (key == "id" or key.endswith("_id"))
        ):
            found.append(str(leaf))
    return tuple(found)


def _windows(rid: ResultId, args: Any) -> Iterator[SimTickWindow]:
    """Every sim-tick window the arguments asked about."""
    if isinstance(args, Mapping):
        if "start_sim_ticks" in args and "end_sim_ticks" in args:
            yield SimTickWindow(rid, int(args["start_sim_ticks"]), int(args["end_sim_ticks"]))
            return
        for key in sorted(args, key=str):
            yield from _windows(rid, args[key])
    elif isinstance(args, (list, tuple)):
        for item in args:
            yield from _windows(rid, item)


def _decimal(value: Decimal | int | float) -> Decimal:
    """Through str for a float, so 0.1 enters the ledger as 0.1 and not as the
    binary approximation Decimal(0.1) would expose."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(value)


def _error_text(error: BaseException | str) -> str:
    if isinstance(error, str):
        return error
    return f"{type(error).__name__}: {error}"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
