"""Execution-based verification (E26c), and the rate the eval harness reports.

Each test names the loop it rules out: one that ships an unexecuted query, one
that retries forever, one that discards an out-of-band value, one whose repair
message omits what the generator needs, and one whose retry rate turns "nothing
needed a retry" into a perfect score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from twinflow.accuracy import (
    DEFAULT_REPAIR_RETRIES,
    FailureClass,
    Query,
    QueryPermissionDenied,
    QuerySchemaViolation,
    QueryTimeout,
    QueryUnanswerable,
    RepairLoop,
    RepairMessage,
    ResultPlausibilityBand,
    VerificationStatus,
    retry_resolution_rate,
)


@dataclass
class Result:
    row_count: int = 1
    scalars: dict[str, Decimal] = field(default_factory=lambda: {"v": Decimal("0.97")})
    error: str | None = None


class ScriptedExecutor:
    """Answers each SQL string from a script; an exception is raised instead."""

    def __init__(self, script: dict[str, object]) -> None:
        self.script = script
        self.ran: list[str] = []
        self.limits: list[object] = []

    def run_sql(self, sql: str, *, limits: object) -> Result:
        self.ran.append(sql)
        self.limits.append(limits)
        answer = self.script[sql]
        if isinstance(answer, Exception):
            raise answer
        assert isinstance(answer, Result)
        return answer


class ScriptedGenerator:
    """Emits queries in order and records every repair message it was given."""

    def __init__(self, *sqls: str, metric: str = "fill_rate") -> None:
        self.sqls = list(sqls)
        self.repairs: list[RepairMessage | None] = []
        self.metric = metric

    def __call__(self, repair: RepairMessage | None) -> Query:
        self.repairs.append(repair)
        sql = self.sqls[min(len(self.repairs) - 1, len(self.sqls) - 1)]
        return Query(sql, (self.metric,), ("orders",))


FILL = {"fill_rate": ResultPlausibilityBand.from_domain(0, 1)}


def run(gen, executor, *, bands=FILL, retries=DEFAULT_REPAIR_RETRIES, context=None):
    return RepairLoop(bands=bands, context=context).run(gen, executor, retries, limits="L")


# --------------------------------------------------------------------------
# Execute before shipping, classify, and repair
# --------------------------------------------------------------------------


def test_a_query_that_runs_clean_is_verified_on_the_first_attempt():
    executor = ScriptedExecutor({"q1": Result()})
    outcome = run(ScriptedGenerator("q1"), executor)
    assert outcome.status is VerificationStatus.VERIFIED
    assert executor.ran == ["q1"] and executor.limits == ["L"]
    assert not outcome.needed_retry and outcome.retries == 0
    assert outcome.result.scalars == {"v": Decimal("0.97")}


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        (RuntimeError("Binder Error: column dwel not found"), FailureClass.SQL_ERROR),
        (Result(error="Parser Error: syntax error at FROM"), FailureClass.SQL_ERROR),
        (Result(row_count=0, scalars={}), FailureClass.EMPTY_RESULT),
        (Result(scalars={"v": Decimal("1.4")}), FailureClass.IMPLAUSIBLE_MAGNITUDE),
        (QueryTimeout("50000000 rows scanned"), FailureClass.TIMEOUT),
        (QueryPermissionDenied("table credentials is denied"), FailureClass.PERMISSION_DENIED),
        (QuerySchemaViolation("column v is text"), FailureClass.SCHEMA_VIOLATION),
    ],
)
def test_each_failure_class_is_named_and_fed_back(answer, failure):
    """The six classes of section 5.1, each reaching the generator by name.
    Rules out a loop that retries blind, with no idea what went wrong."""
    gen = ScriptedGenerator("bad", "good")
    outcome = run(gen, ScriptedExecutor({"bad": answer, "good": Result()}))
    assert outcome.status is VerificationStatus.RESOLVED_AFTER_RETRY
    assert outcome.attempts[0].failure is failure
    assert gen.repairs[0] is None
    assert gen.repairs[1] is not None and gen.repairs[1].failure is failure


def test_the_repair_message_carries_the_error_the_sql_the_schema_and_the_definition():
    """Section 5.3.2(c) names all four. A message missing the schema snippet
    asks the generator to guess column names it was never shown."""
    gen = ScriptedGenerator("select dwel from t", "select dwell from t")
    executor = ScriptedExecutor(
        {
            "select dwel from t": RuntimeError("column dwel not found"),
            "select dwell from t": Result(),
        }
    )
    run(gen, executor, context=lambda q: ("t(dwell DOUBLE)", "fill_rate = shipped / ordered"))
    message = gen.repairs[1]
    assert message is not None and message.attempt == 0
    rendered = message.render()
    for part in (
        "column dwel not found",
        "select dwel from t",
        "t(dwell DOUBLE)",
        "shipped / ordered",
    ):
        assert part in rendered


def test_retries_stop_at_the_bound_and_nothing_ships():
    """Rules out an unbounded loop. Two retries is three attempts, then the
    pipeline abstains with no result."""
    executor = ScriptedExecutor({"bad": RuntimeError("no")})
    outcome = run(ScriptedGenerator("bad"), executor)
    assert outcome.status is VerificationStatus.EXHAUSTED
    assert len(executor.ran) == 3 and outcome.retries == 2
    assert outcome.result is None and not outcome.shippable


@pytest.mark.parametrize("bound", [-1, 4])
def test_the_retry_bound_is_the_configured_range(bound):
    with pytest.raises(ValueError, match="0 to 3"):
        run(ScriptedGenerator("q"), ScriptedExecutor({"q": Result()}), retries=bound)


def test_zero_retries_means_one_attempt():
    executor = ScriptedExecutor({"bad": RuntimeError("no")})
    outcome = run(ScriptedGenerator("bad"), executor, retries=0)
    assert outcome.status is VerificationStatus.EXHAUSTED and executor.ran == ["bad"]
    assert outcome.needed_retry


def test_a_refusal_no_rewrite_can_repair_is_not_retried():
    """Rules out a loop that asks for a corrected query when the source does
    not hold the value. The first attempt failed, so the outcome still counts
    in the retry rate's denominator, and nothing resolved it."""
    executor = ScriptedExecutor({"oee": QueryUnanswerable("the run computes no OEE")})
    generator = ScriptedGenerator("oee", "other")
    outcome = run(generator, executor)
    assert outcome.status is VerificationStatus.EXHAUSTED and outcome.unanswerable
    assert executor.ran == ["oee"] and generator.repairs == [None]
    assert outcome.attempts[0].failure is FailureClass.EMPTY_RESULT
    tally = retry_resolution_rate([outcome])
    assert (tally.resolved, tally.needed) == (0, 1)


def test_a_retry_that_meets_an_unanswerable_refusal_stops_there():
    executor = ScriptedExecutor(
        {"bad": RuntimeError("no"), "oee": QueryUnanswerable("the run computes no OEE")}
    )
    outcome = run(ScriptedGenerator("bad", "oee", "bad"), executor)
    assert executor.ran == ["bad", "oee"] and outcome.unanswerable
    assert outcome.status is VerificationStatus.EXHAUSTED


def test_a_refusal_that_ran_out_of_retries_is_not_unanswerable():
    outcome = run(ScriptedGenerator("bad"), ScriptedExecutor({"bad": RuntimeError("no")}))
    assert not outcome.unanswerable


# --------------------------------------------------------------------------
# Implausible magnitude
# --------------------------------------------------------------------------


def test_an_out_of_band_value_that_holds_on_re_execution_is_reported_not_discarded():
    """The design's rule: one repair retry, and an unchanged query reports the
    value with a special-cause note. Rules out a loop that drops it."""
    executor = ScriptedExecutor({"q": Result(scalars={"v": Decimal("1.4")})})
    outcome = run(ScriptedGenerator("q"), executor)
    assert outcome.status is VerificationStatus.SPECIAL_CAUSE
    assert executor.ran == ["q", "q"]
    assert outcome.result.scalars == {"v": Decimal("1.4")}
    assert outcome.note and "special cause" in outcome.note and "finding" in outcome.note
    assert outcome.shippable and not outcome.resolved_after_retry


def test_a_metric_with_no_band_is_never_implausible():
    executor = ScriptedExecutor({"q": Result(scalars={"v": Decimal("1e9")})})
    assert run(ScriptedGenerator("q", metric="throughput"), executor).status is (
        VerificationStatus.VERIFIED
    )


def test_a_history_band_is_inert_below_the_minimum_and_widened_above_it():
    assert ResultPlausibilityBand.from_history(range(199), min_points=200) is None
    band = ResultPlausibilityBand.from_history(range(1, 101), widen_factor="1.5", min_points=100)
    assert band is not None and band.source == "history"
    # p1 = 1, p99 = 99, midpoint 50, half-width 49 widened to 73.5.
    assert (band.low, band.high) == (Decimal("-23.5"), Decimal("123.5"))
    assert band.contains(Decimal(120)) and not band.contains(Decimal(124))


def test_a_band_never_narrows_its_history():
    with pytest.raises(ValueError, match="at least 1"):
        ResultPlausibilityBand.from_history(range(300), widen_factor="0.9")


# --------------------------------------------------------------------------
# The rate
# --------------------------------------------------------------------------


def test_retry_resolution_rate_counts_resolved_over_needed():
    clean = run(ScriptedGenerator("ok"), ScriptedExecutor({"ok": Result()}))
    resolved = run(
        ScriptedGenerator("bad", "ok"),
        ScriptedExecutor({"bad": RuntimeError("x"), "ok": Result()}),
    )
    exhausted = run(ScriptedGenerator("bad"), ScriptedExecutor({"bad": RuntimeError("x")}))
    special = run(
        ScriptedGenerator("hi"), ScriptedExecutor({"hi": Result(scalars={"v": Decimal(2)})})
    )
    tally = retry_resolution_rate([clean, resolved, exhausted, special])
    assert (tally.resolved, tally.needed) == (1, 3)
    assert tally.rate is not None and float(tally.rate) == pytest.approx(1 / 3)


def test_the_rate_is_none_when_nothing_needed_a_retry():
    """A run where every query was clean did not measure the repair loop. A
    rate of 1.0 there would claim a result nobody observed."""
    clean = run(ScriptedGenerator("ok"), ScriptedExecutor({"ok": Result()}))
    assert retry_resolution_rate([clean, clean]).rate is None
    assert retry_resolution_rate([]).rate is None
