"""The execution trace (E26a): what an answer may cite, and nothing else.

Each test names the trace it rules out. The two that matter most: a trace whose
ids come from a clock or a uuid, which cannot appear in a hashed event log, and
a trace that lets a failed call contribute a number, which section 3.1 forbids.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from twinflow.accuracy import (
    GroundingChecker,
    GroundingPolicy,
    IdentifierLedger,
    LedgerLike,
    Query,
    RepairLoop,
    VerificationStatus,
    WindowedLedger,
)
from twinflow.agent.autonomy import AutonomyTier
from twinflow.agent.tools import (
    QUERY_METRIC,
    CostClass,
    MetricQueryResult,
    SideEffect,
    TimeWindow,
    ToolError,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    build_default_registry,
)
from twinflow.agent.trace import EntryKind, ExecutionTrace, UnknownResult, result_id_for

METRICS = "profiles/starter_dc.metrics.yaml"


class DockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dock: str
    time_window: TimeWindow


class DockResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dock: str
    station_id: int
    dwell_s: Decimal
    utilization: float
    blocked: bool
    result_ids: tuple[str, ...] = ()


DOCK_SPEC = ToolSpec(
    name="get_dock",
    args_model=DockArgs,
    result_model=DockResult,
    tier=AutonomyTier.L1,
    side_effects=SideEffect.NONE,
    cost_class=CostClass.CHEAP,
    deadline_sim_s=5,
    description="A dock reading, for these tests.",
    since_version="0.1.0",
)

ARGS = {"dock": "D1", "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 3600}}


def dock_registry(fail: bool = False) -> ToolRegistry:
    def run(args: DockArgs) -> dict:
        if fail:
            raise ToolError("the historian is unreachable")
        return {
            "dock": args.dock,
            "station_id": 4,
            "dwell_s": Decimal("9000"),
            "utilization": 0.1,
            "blocked": True,
            "result_ids": ("x",),
        }

    registry = ToolRegistry()
    registry.register(DOCK_SPEC, run)
    return registry


def traced(*args: dict) -> ExecutionTrace:
    registry = dock_registry()
    trace = ExecutionTrace()
    for raw in args:
        trace.invoke(registry, registry.bind("get_dock", raw), tier=AutonomyTier.L1)
    return trace


# --------------------------------------------------------------------------
# Ids
# --------------------------------------------------------------------------


def test_the_same_calls_in_the_same_order_get_the_same_ids():
    """Rules out an id from uuid4 or a clock: two runs of one seed would write
    two different logs, and the C1 hash would differ on the first event."""
    other = {**ARGS, "dock": "D2"}
    first, second = traced(ARGS, other), traced(ARGS, other)
    assert first.result_ids() == second.result_ids()
    assert first.digest() == second.digest()


def test_an_id_depends_on_the_arguments_and_on_the_position():
    """Two identical calls stay two citable entries, and a different argument
    is a different id even at the same position."""
    twice = traced(ARGS, ARGS)
    assert len(set(twice.result_ids())) == 2
    assert traced(ARGS).result_ids() != traced({**ARGS, "dock": "D9"}).result_ids()


def test_an_id_is_its_position_and_a_digest_anyone_can_recompute():
    trace = traced(ARGS)
    entry = trace.entries()[0]
    assert entry.result_id.startswith("r0000-")
    assert entry.result_id == result_id_for(entry.kind, entry.name, entry.args_sha256, entry.seq)


def test_the_module_reads_no_clock_and_mints_no_uuid():
    """The id rule held by the source, not by a run: an import of uuid, time,
    random, or datetime would fail here rather than in a later replay."""
    import twinflow.agent.trace as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imported.isdisjoint({"uuid", "time", "random", "datetime", "secrets"})


# --------------------------------------------------------------------------
# What enters the ledger
# --------------------------------------------------------------------------


def test_every_number_a_tool_returned_enters_the_ledger_with_its_path():
    trace = traced(ARGS)
    rid = trace.result_ids()[0]
    numerals = {n.path: n.value for n in trace.numerals()}
    assert numerals == {
        "dwell_s": Decimal("9000"),
        "station_id": Decimal(4),
        "utilization": Decimal("0.1"),
    }
    assert {n.result_id for n in trace.numerals()} == {rid}


def test_a_float_enters_as_its_shortest_repr_not_its_binary_expansion():
    """Decimal(0.1) is 0.1000000000000000055511151231257827. A ledger holding
    that would refuse an answer saying 0.1 under a tight tolerance."""
    assert Decimal("0.1") in {n.value for n in traced(ARGS).numerals()}


def test_booleans_and_result_ids_are_not_values():
    """True is 1 to Python. A ledger that admitted it would ground any "1"."""
    paths = {n.path for n in traced(ARGS).numerals()}
    assert "blocked" not in paths
    assert not any(p.startswith("result_ids") for p in paths)


def test_a_failed_call_is_recorded_and_contributes_nothing():
    """Section 3.1. The failure stays in the transcript, so an abstention can
    name the tool, and it supports no number and no citation."""
    registry = dock_registry(fail=True)
    trace = ExecutionTrace()
    with pytest.raises(ToolError, match="historian"):
        trace.invoke(registry, registry.bind("get_dock", ARGS), tier=AutonomyTier.L1)
    (entry,) = trace.entries()
    assert not entry.ok and "historian is unreachable" in (entry.error or "")
    assert list(trace.numerals()) == [] and list(trace.windows()) == []
    assert trace.result_ids() == () and trace.result_ids(include_failed=True) == (entry.result_id,)
    with pytest.raises(UnknownResult, match="failed call"):
        trace.cite([entry.result_id])


def test_a_citation_of_an_id_never_issued_is_refused():
    trace = traced(ARGS)
    with pytest.raises(UnknownResult):
        trace.cite(["r0000-000000000000"])
    assert trace.cite(reversed(trace.result_ids())) == tuple(sorted(trace.result_ids()))


def test_the_window_a_call_asked_about_is_declared():
    (window,) = traced(ARGS).windows()
    assert (window.start, window.end) == (0, 3600)


def test_identifier_strings_and_id_keyed_integers_are_offered():
    identifiers = [text for _rid, text in traced(ARGS).identifiers()]
    assert identifiers == ["D1", "4"]


def test_an_executed_query_records_scalars_cells_units_and_row_count():
    trace = ExecutionTrace()
    rid = trace.record_query(
        "select avg(dwell_s) from dock_events",
        scalars={"avg_dwell": Decimal("9000")},
        rows=[{"dock": "D1", "n": 12}],
        units={"avg_dwell": "s"},
        window=(0, 3600),
    )
    entry = trace.get(rid)
    assert entry.kind is EntryKind.QUERY and entry.row_count == 1
    assert [(n.path, n.value, n.unit) for n in trace.numerals()] == [
        ("rows[0].n", Decimal(12), None),
        ("scalars.avg_dwell", Decimal(9000), "s"),
    ]
    assert entry.scalars == {"avg_dwell": Decimal(9000)}


def test_a_query_metric_result_declares_its_value_in_the_governed_unit():
    """The unit comes from the metrics registry, so `412 per hour` against a
    `1/hour` metric compares through the metric's own declaration."""
    registry = build_default_registry(metrics_path=METRICS)
    call = registry.bind(
        QUERY_METRIC,
        {
            "metric": "twin.throughput.units_per_hour",
            "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 10},
        },
    )
    measured = MetricQueryResult.model_validate(
        {
            **registry.invoke(call, tier=AutonomyTier.L1).value.model_dump(),
            "status": "measured",
            "required_by": None,
            "value": Decimal("412.5"),
        }
    )
    trace = ExecutionTrace()
    trace.record_tool(ToolResult(call, measured.model_dump()))
    value = next(n for n in trace.numerals() if n.path == "value")
    assert (value.value, value.unit) == (Decimal("412.5"), measured.metric.unit)


# --------------------------------------------------------------------------
# The trace is the grounding checker's ledger
# --------------------------------------------------------------------------


def test_the_trace_satisfies_the_accuracy_protocols_without_being_imported_there():
    trace = ExecutionTrace()
    assert isinstance(trace, LedgerLike)
    assert isinstance(trace, IdentifierLedger)
    assert isinstance(trace, WindowedLedger)


def test_an_answer_grounded_in_the_trace_passes_and_cites_the_entry():
    trace = traced(ARGS)
    checker = GroundingChecker(trace)
    verdict = checker.check("Dock D1 dwell was 2.5 hours at 10% utilization.")
    assert verdict.passed
    assert verdict.cited_result_ids == trace.result_ids()
    assert trace.cite(verdict.cited_result_ids) == trace.result_ids()


def test_an_answer_citing_a_failed_call_refuses():
    registry = dock_registry(fail=True)
    trace = ExecutionTrace()
    with pytest.raises(ToolError):
        trace.invoke(registry, registry.bind("get_dock", ARGS), tier=AutonomyTier.L1)
    assert not GroundingChecker(trace).check("Dwell was 9000 seconds.").passed


def test_the_identifier_allowance_reads_what_the_trace_recorded():
    trace = traced(ARGS)
    on = GroundingChecker(trace, GroundingPolicy(allow_identifier_match=True))
    assert on.check("Station 4 starved.").passed
    assert not on.check("Station 5 starved.").passed


def test_the_transcript_record_is_json_safe_and_carries_no_value_object():
    record = traced(ARGS).entries()[0].as_record()
    assert set(record) == {
        "result_id",
        "seq",
        "kind",
        "name",
        "args_sha256",
        "ok",
        "error",
        "row_count",
        "numerals",
        "identifiers",
        "windows",
    }
    assert record["numerals"][0]["value"] == "9000"


# --------------------------------------------------------------------------
# Every query the verification loop runs enters the trace
# --------------------------------------------------------------------------


class _Rows:
    def __init__(self, scalars, *, error=None, rows=()):
        self.scalars = scalars
        self.error = error
        self.rows = rows
        self.row_count = len(rows) if rows else (1 if scalars else 0)
        self.units = {"fill": "ratio"}


class _Sandbox:
    def __init__(self, answers):
        self.answers = answers

    def run_sql(self, sql, *, limits):
        answer = self.answers[sql]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_every_attempt_of_the_repair_loop_is_recorded_and_only_the_clean_one_cites():
    """WP-P2-05 and WP-P2-06 together: the loop runs through the trace, the
    failed attempt is in the transcript, and the answer can cite only the
    attempt that verified."""
    sandbox = _Sandbox(
        {
            "select fil from t": RuntimeError("column fil not found"),
            "select fill from t": _Rows({"fill": Decimal("0.973")}),
        }
    )
    trace = ExecutionTrace()
    queries = iter(["select fil from t", "select fill from t"])
    outcome = RepairLoop().run(
        lambda _repair: Query(next(queries), ("fill_rate",)), trace.tracing(sandbox)
    )
    assert outcome.status is VerificationStatus.RESOLVED_AFTER_RETRY
    failed, clean = trace.entries()
    assert (failed.ok, clean.ok) == (False, True)
    assert outcome.result.result_id == clean.result_id
    assert trace.result_ids() == (clean.result_id,)
    verdict = GroundingChecker(trace).check("Fill rate was 97.3%.")
    assert verdict.passed and verdict.cited_result_ids == (clean.result_id,)


def test_a_query_returning_an_error_is_recorded_as_a_failure():
    trace = ExecutionTrace()
    executor = trace.tracing(_Sandbox({"q": _Rows({}, error="Parser Error")}))
    traced = executor.run_sql("q", limits=None)
    assert traced.error == "Parser Error"
    assert not trace.get(traced.result_id).ok and list(trace.numerals()) == []
