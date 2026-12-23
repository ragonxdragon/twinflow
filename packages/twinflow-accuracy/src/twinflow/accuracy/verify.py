"""Execution-based verification (E26c): nothing ships unexecuted.

docs/design/ai-layer.md section 5.1 step 5 and section 5.3.2(c) are the
contract. Every generated query runs before an answer is written. A failure
feeds a structured repair message back to the generator for a bounded number of
attempts. The failure classes are the six the design names: `SqlError`,
`EmptyResult`, `ImplausibleMagnitude`, `Timeout`, `PermissionDenied`, and
`SchemaViolation`. An executor that knows its source does not hold the value
raises `QueryUnanswerable`, and the loop stops there with no retry, because no
corrected query returns a value the source never computed.

Implausible magnitude is decided by a band. A metric's declared domain gives
one directly (a fill rate outside 0 to 1 is rejected outright). For an
unbounded metric the band is the p1 and p99 of the metric's own history, widened
about its midpoint by a configured factor, and it is inert until the history
holds a minimum number of points. An out-of-band value is not discarded. It
drives a repair retry, and if the generator returns the same SQL and the value
is still out of band, the value is reported with a special-cause note rather
than suppressed (open question 13 records why that tradeoff was chosen).

The retry outcome is a value, not a log line
--------------------------------------------
`RepairLoop.run` returns a `VerificationOutcome` that says whether the first
attempt failed and whether a later attempt resolved it. `retry_resolution_rate`
divides one count by the other over any number of outcomes, which is the figure
the eval harness reports against the README marker. The design's signature
returns the result alone; returning the outcome, which carries the result, is
what makes the rate computable without parsing anything.

Every type this module reads from outside is a protocol it declares: the query,
the executor, and the result. The sandbox and the metric layer satisfy them
structurally and are not imported.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Any, Protocol, runtime_checkable

#: The design's bound on the configured retry count (`max_repair_retries: 0..3`).
MAX_REPAIR_RETRIES = 3

#: The default, from section 6.1 and the "bounded at two" of section 5.3.2(c).
DEFAULT_REPAIR_RETRIES = 2


class FailureClass(StrEnum):
    """The six failure classes of section 5.1, spelled as the design spells them."""

    SQL_ERROR = "SqlError"
    EMPTY_RESULT = "EmptyResult"
    IMPLAUSIBLE_MAGNITUDE = "ImplausibleMagnitude"
    TIMEOUT = "Timeout"
    PERMISSION_DENIED = "PermissionDenied"
    SCHEMA_VIOLATION = "SchemaViolation"


class QueryRefused(Exception):
    """Raised by an executor that can name its failure class.

    Any other exception from `run_sql` is classified `SqlError`, which is the
    honest default for an engine error this module cannot see inside.
    """

    failure_class = FailureClass.SQL_ERROR
    #: False when no rewritten query can succeed, so the loop stops at it.
    repairable = True


class QueryTimeout(QueryRefused):
    """The deterministic budget ran out (rows scanned, never wall seconds)."""

    failure_class = FailureClass.TIMEOUT


class QueryPermissionDenied(QueryRefused):
    """The query reached outside the read allowlist."""

    failure_class = FailureClass.PERMISSION_DENIED


class QuerySchemaViolation(QueryRefused):
    """The result did not match the shape the caller declared."""

    failure_class = FailureClass.SCHEMA_VIOLATION


class QueryUnanswerable(QueryRefused):
    """The source does not hold what the query asks for, however it is written.

    The loop stops at it. A repair message asks the generator for a corrected
    query, and no correction returns a value the source never computed.
    """

    failure_class = FailureClass.EMPTY_RESULT
    repairable = False


@runtime_checkable
class QueryLike(Protocol):
    # Read-only properties, so a frozen dataclass or a property-backed
    # object satisfies the protocol without exposing a setter.
    @property
    def sql(self) -> str: ...
    @property
    def metric_refs(self) -> Sequence[str]: ...
    @property
    def tables(self) -> Sequence[str]: ...


@runtime_checkable
class ResultLike(Protocol):
    @property
    def error(self) -> str | None: ...
    @property
    def row_count(self) -> int: ...
    @property
    def scalars(self) -> Mapping[str, Decimal]: ...


@runtime_checkable
class ExecutorLike(Protocol):
    def run_sql(self, sql: str, *, limits: Any) -> ResultLike: ...


@dataclass(frozen=True, slots=True)
class Query:
    """The plain QueryLike, for a caller with no compiled query type of its own."""

    sql: str
    metric_refs: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResultPlausibilityBand:
    """The closed range a metric's value may fall in, and where it came from."""

    low: Decimal | None
    high: Decimal | None
    source: str

    def __post_init__(self) -> None:
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(f"band low {self.low} is above high {self.high}")

    def contains(self, value: Decimal) -> bool:
        if self.low is not None and value < self.low:
            return False
        return not (self.high is not None and value > self.high)

    @classmethod
    def from_domain(
        cls, minimum: Decimal | int | str | None, maximum: Decimal | int | str | None
    ) -> ResultPlausibilityBand:
        """The metric's declared domain, used as is."""
        return cls(
            None if minimum is None else Decimal(str(minimum)),
            None if maximum is None else Decimal(str(maximum)),
            "domain",
        )

    @classmethod
    def from_history(
        cls,
        history: Iterable[Decimal | int | str],
        *,
        widen_factor: Decimal | float | str = Decimal("1.5"),
        min_points: int = 200,
    ) -> ResultPlausibilityBand | None:
        """p1 to p99 of the history, widened about the midpoint, or None.

        None below `min_points`: with too little history the band is inert, as
        the design says, rather than drawn from a handful of values that would
        call the next ordinary reading implausible. The percentiles are
        nearest-rank on the sorted values, so the band is a pure function of the
        multiset of history values and needs no interpolation choice.
        """
        widen = Decimal(str(widen_factor))
        if widen < 1:
            raise ValueError("widen_factor is at least 1; a band never narrows its history")
        values = sorted(Decimal(str(v)) for v in history)
        if len(values) < min_points or not values:
            return None
        p1, p99 = _nearest_rank(values, 1), _nearest_rank(values, 99)
        middle = (p1 + p99) / 2
        half = (p99 - p1) / 2 * widen
        return cls(middle - half, middle + half, "history")


def _nearest_rank(ordered: Sequence[Decimal], percentile: int) -> Decimal:
    rank = -(-percentile * len(ordered) // 100)  # ceil without a float
    return ordered[max(rank, 1) - 1]


@dataclass(frozen=True, slots=True)
class RepairMessage:
    """What the generator is told after a failed attempt.

    Section 5.3.2(c): the exception text, the failing SQL, the relevant schema
    snippet, and the metric definition.
    """

    failure: FailureClass
    detail: str
    sql: str
    schema_snippet: str
    metric_definition: str
    attempt: int

    def render(self) -> str:
        parts = [
            f"Attempt {self.attempt} failed with {self.failure}: {self.detail}",
            f"Failing SQL:\n{self.sql}",
        ]
        if self.schema_snippet:
            parts.append(f"Relevant schema:\n{self.schema_snippet}")
        if self.metric_definition:
            parts.append(f"Metric definition:\n{self.metric_definition}")
        parts.append("Emit a corrected query.")
        return "\n\n".join(parts)


class QueryGenerator(Protocol):
    """Called with None first and with the repair message on each retry."""

    def __call__(self, repair: RepairMessage | None, /) -> QueryLike: ...


@dataclass(frozen=True, slots=True)
class Attempt:
    number: int
    sql: str
    failure: FailureClass | None
    detail: str | None
    result: Any = field(default=None, compare=False, repr=False)
    #: False when the executor said no rewritten query can succeed.
    repairable: bool = True


class VerificationStatus(StrEnum):
    VERIFIED = "verified"
    RESOLVED_AFTER_RETRY = "resolved_after_retry"
    SPECIAL_CAUSE = "special_cause"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True, slots=True)
class VerificationOutcome:
    """What the loop decided, and every attempt that led there.

    `result` is the result that may be written into an answer: the verified
    one, or, under `SPECIAL_CAUSE`, the out-of-band one with `note` attached.
    Under `EXHAUSTED` it is None and the pipeline abstains.
    """

    status: VerificationStatus
    attempts: tuple[Attempt, ...]
    result: Any = field(default=None, compare=False)
    note: str | None = None

    @property
    def shippable(self) -> bool:
        return self.status is not VerificationStatus.EXHAUSTED

    @property
    def retries(self) -> int:
        return len(self.attempts) - 1

    @property
    def needed_retry(self) -> bool:
        """The first attempt failed, whether or not a retry was allowed."""
        return self.attempts[0].failure is not None

    @property
    def resolved_after_retry(self) -> bool:
        return self.status is VerificationStatus.RESOLVED_AFTER_RETRY

    @property
    def unanswerable(self) -> bool:
        """The loop stopped at a refusal no rewritten query can repair."""
        return not self.attempts[-1].repairable


@dataclass(frozen=True, slots=True)
class RetryResolution:
    """Resolved-after-retry over needed-retry, kept as two counts."""

    resolved: int
    needed: int

    @property
    def rate(self) -> Fraction | None:
        """None when nothing needed a retry: a rate over nothing is not 0 or 1."""
        return None if self.needed == 0 else Fraction(self.resolved, self.needed)


def retry_resolution_rate(outcomes: Iterable[VerificationOutcome]) -> RetryResolution:
    """The `retry_resolution_rate` metric over a set of verification outcomes.

    The denominator counts every outcome whose first attempt failed, including
    one run with no retries allowed, one stopped at a refusal no rewrite can
    repair, and one reported as special cause. The
    numerator counts only those a later attempt verified. A special-cause
    report ships a value, but no retry resolved it, so it is not counted as
    resolved.
    """
    needed = resolved = 0
    for outcome in outcomes:
        if outcome.needed_retry:
            needed += 1
            resolved += outcome.resolved_after_retry
    return RetryResolution(resolved, needed)


#: Supplies the schema snippet and the metric definition a repair message
#: carries, for one query. The metric layer is the natural implementation.
RepairContext = Callable[[QueryLike], tuple[str, str]]


class RepairLoop:
    """Execute, classify, repair, and stop within a fixed number of retries."""

    def __init__(
        self,
        *,
        bands: Mapping[str, ResultPlausibilityBand] | None = None,
        context: RepairContext | None = None,
    ) -> None:
        self._bands = dict(bands or {})
        self._context = context

    def run(
        self,
        gen: QueryGenerator,
        executor: ExecutorLike,
        max_retries: int = DEFAULT_REPAIR_RETRIES,
        *,
        limits: Any = None,
    ) -> VerificationOutcome:
        if not 0 <= max_retries <= MAX_REPAIR_RETRIES:
            raise ValueError(
                f"max_retries is {max_retries}; the design bounds it at 0 to {MAX_REPAIR_RETRIES}"
            )
        attempts: list[Attempt] = []
        repair: RepairMessage | None = None
        implausible_sql: str | None = None

        for number in range(max_retries + 1):
            query = gen(repair)
            failure, detail, result, repairable = self._execute(query, executor, limits)
            attempts.append(Attempt(number, query.sql, failure, detail, result, repairable))

            if failure is None:
                status = (
                    VerificationStatus.VERIFIED
                    if number == 0
                    else VerificationStatus.RESOLVED_AFTER_RETRY
                )
                return VerificationOutcome(status, tuple(attempts), result)

            if failure is FailureClass.IMPLAUSIBLE_MAGNITUDE and (
                query.sql == implausible_sql or number == max_retries
            ):
                why = (
                    "the generator returned the same query and the value held on re-execution"
                    if query.sql == implausible_sql
                    else "the retry bound was reached with the value still out of band"
                )
                return VerificationOutcome(
                    VerificationStatus.SPECIAL_CAUSE,
                    tuple(attempts),
                    result,
                    note=(
                        f"special cause: {detail}; {why}. The value is reported rather "
                        f"than suppressed, and a finding is due"
                    ),
                )
            if number == max_retries or not repairable:
                break

            implausible_sql = query.sql if failure is FailureClass.IMPLAUSIBLE_MAGNITUDE else None
            schema, definition = self._context(query) if self._context else ("", "")
            repair = RepairMessage(failure, detail or "", query.sql, schema, definition, number)

        return VerificationOutcome(VerificationStatus.EXHAUSTED, tuple(attempts), None)

    def _execute(
        self, query: QueryLike, executor: ExecutorLike, limits: Any
    ) -> tuple[FailureClass | None, str | None, Any, bool]:
        """The failure class, its detail, the result, and whether a rewritten
        query could repair the failure."""
        try:
            result = executor.run_sql(query.sql, limits=limits)
        except QueryRefused as error:
            detail = f"{type(error).__name__}: {error}"
            return error.failure_class, detail, None, error.repairable
        except Exception as error:
            return FailureClass.SQL_ERROR, f"{type(error).__name__}: {error}", None, True
        if result.error is not None:
            return FailureClass.SQL_ERROR, result.error, result, True
        if result.row_count == 0:
            return FailureClass.EMPTY_RESULT, "the query returned no rows", result, True
        for metric in sorted(set(query.metric_refs)):
            band = self._bands.get(metric)
            if band is None:
                continue
            for key in sorted(result.scalars):
                value = Decimal(str(result.scalars[key]))
                if not band.contains(value):
                    return (
                        FailureClass.IMPLAUSIBLE_MAGNITUDE,
                        f"{key} = {value} is outside the {band.source} band "
                        f"[{band.low}, {band.high}] of {metric}",
                        result,
                        True,
                    )
        return None, None, result, True
