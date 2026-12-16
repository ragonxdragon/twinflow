"""The protocols this package reaches a result ledger through (E26a, D-09, D-10).

docs/design/ai-layer.md section 2 says `twinflow-accuracy` depends on pydantic
and on nothing else at run time, and that it reaches the ledger, the sandbox,
and the compiled query through protocols it declares itself. This module is
those declarations. A team that already has an agent satisfies them with its own
classes; twinflow's execution trace satisfies them structurally and is never
imported here.

`LedgerNumeral` is the one concrete record, and it lives here because this is
the package that reads it. Doctrine D-09 gives every public symbol exactly one
owner, so the producer (the agent's execution trace, and later the semantics
layer) imports it from here rather than declaring a second spelling.

Two optional capabilities sit beside the required protocol. A ledger that can
list the identifier strings its results carried satisfies `IdentifierLedger`,
and one that can list the windows its results cover satisfies `WindowedLedger`.
The grounding checker uses each only when the matching allowance is on, so a
minimal ledger with numerals alone is a complete ledger.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

#: A result id is an opaque string. The ledger that allocates it decides its
#: grammar; everything in this package compares ids for equality and sorts them.
ResultId = str

#: The magnitude classes of section 3.2. A numeral in an answer and a value in
#: the ledger are comparable only when their classes agree or one is unknown.
MAGNITUDE_CLASSES = (
    "count",
    "ratio",
    "currency",
    "duration",
    "rate",
    "temperature",
    "mass",
    "distance",
    "energy",
)


@dataclass(frozen=True, slots=True)
class LedgerNumeral:
    """One value a successful execution returned, addressable by result id.

    `path` names where the value sat in the result (a scalar key or a
    `rows[i].column` cell), so a reviewer can find the number an answer cited.
    `unit` is the unit the producer declared, or None when it declared none.
    """

    result_id: ResultId
    path: str
    value: Decimal
    unit: str | None = None
    magnitude_class: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.value, Decimal):
            raise TypeError(
                f"a ledger value is a Decimal so a cited number compares exactly; "
                f"{self.path!r} carries {type(self.value).__name__}"
            )
        if not self.value.is_finite():
            raise ValueError(f"{self.path!r} carries {self.value}, which no answer can cite")
        if self.magnitude_class is not None and self.magnitude_class not in MAGNITUDE_CLASSES:
            raise ValueError(
                f"{self.magnitude_class!r} is not a magnitude class. Known: {MAGNITUDE_CLASSES}"
            )


@dataclass(frozen=True, slots=True)
class SimTickWindow:
    """A half-open window in sim ticks that one result covers."""

    result_id: ResultId
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"window ends at {self.end} and starts at {self.start}")

    def covers(self, tick: int) -> bool:
        return self.start <= tick < self.end


@dataclass(frozen=True, slots=True)
class CalendarWindow:
    """A closed window in calendar time that one result covers.

    The twin maps sim time onto the calendar through the scenario epoch, and a
    producer that has done that mapping declares the window here so an answer
    may name a date the result covers.
    """

    result_id: ResultId
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if _utc(self.end) < _utc(self.start):
            raise ValueError(f"window ends at {self.end} and starts at {self.start}")


LedgerWindow = SimTickWindow | CalendarWindow


@runtime_checkable
class LedgerLike(Protocol):
    """The ledger the grounding checker matches an answer against."""

    def numerals(self) -> Iterator[LedgerNumeral]:
        """Every value a successful execution returned, in ledger order."""
        ...

    def get(self, rid: ResultId) -> object:
        """The result behind one id. Raises KeyError for an id never issued."""
        ...


@runtime_checkable
class IdentifierLedger(Protocol):
    """A ledger that can list the identifier strings its results carried."""

    def identifiers(self) -> Iterator[tuple[ResultId, str]]: ...


@runtime_checkable
class WindowedLedger(Protocol):
    """A ledger that can list the windows its results cover."""

    def windows(self) -> Iterator[LedgerWindow]: ...


@dataclass(frozen=True)
class StaticLedger:
    """A ledger held in memory, for an adopter with no ledger of its own.

    It satisfies all three protocols. An agent that already records its tool
    results somewhere passes that object instead; this one exists so the
    checker is usable on day one and so the tests do not need an agent.
    """

    entries: tuple[LedgerNumeral, ...] = ()
    identifier_entries: tuple[tuple[ResultId, str], ...] = ()
    window_entries: tuple[LedgerWindow, ...] = ()
    results: Mapping[ResultId, object] = field(default_factory=dict)

    @classmethod
    def of(
        cls,
        numerals: Iterable[LedgerNumeral] = (),
        *,
        identifiers: Iterable[tuple[ResultId, str]] = (),
        windows: Iterable[LedgerWindow] = (),
    ) -> StaticLedger:
        return cls(tuple(numerals), tuple(identifiers), tuple(windows))

    def numerals(self) -> Iterator[LedgerNumeral]:
        return iter(self.entries)

    def identifiers(self) -> Iterator[tuple[ResultId, str]]:
        return iter(self.identifier_entries)

    def windows(self) -> Iterator[LedgerWindow]:
        return iter(self.window_entries)

    def get(self, rid: ResultId) -> object:
        if rid in self.results:
            return self.results[rid]
        found = [n for n in self.entries if n.result_id == rid]
        if not found:
            raise KeyError(rid)
        return tuple(found)


def _utc(moment: datetime) -> datetime:
    """Compare a naive and an aware datetime by reading the naive one as UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
