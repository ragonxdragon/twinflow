"""Tokens and modeled cost per answered question (E45, WP-P2-09).

docs/design/ai-layer.md section 5.13 asks for "cost per answered question" as a
derived unit economic, and section 3.7 names the record it is derived from. This
module is the counter under both: a `CostMeter` opened for one question records
every model call and every tool call, and closes into a `QuestionCost` whose
total is the exact sum of its records.

The price book is configuration, not code
-----------------------------------------
No price is written in this module. Prices come from `configs/model_prices.yaml`
(section 6.3), where each entry carries the date its source page was read and
the URL it was read from. A cost computed here is therefore `usd_modeled`: what
the quoted tariff says the tokens cost, never what an invoice said. `usd_actual`
stays None until a live billing source exists to fill it, which is the section
3.7 invariant ("null in replay").

Refusals rather than guesses
----------------------------
A model id missing from the book raises `PriceUnknown`. So does a token class
the entry quotes no price for: a cache write priced against an entry that quotes
no cache write price is refused rather than priced at the input rate, because
a plausible number is the failure this module exists to prevent. A local model
is priced at zero only when its entry says `basis: local_inference`, so zero is
a recorded decision rather than a missing row.

Arithmetic
----------
Everything is `Decimal`, and nothing is rounded until it is displayed. The total
of a question is the sum of its records exactly, so the section 3.1 invariant
("to the cent") holds with room to spare, and `QuestionCost.usd_cents` is the
one place a rounding rule is chosen (half-even, the banker's rule, so a long
sum of half cents does not drift upward).

What the token fields mean
--------------------------
`input_tokens` counts uncached input only. `cached_input_tokens` counts input
read from a provider prompt cache, and `cache_write_input_tokens` counts input
written to one. The three are disjoint, which matches how the Anthropic Messages
API reports `usage` (`input_tokens`, `cache_read_input_tokens`,
`cache_creation_input_tokens`), so a hosted adapter copies the fields across
without subtracting anything.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any

from twinflow.config import parse

#: Prices are quoted per million tokens.
TOKENS_PER_PRICE_UNIT = 1_000_000

#: Where the shipped price book lives, relative to the repository root.
DEFAULT_PRICE_BOOK = "configs/model_prices.yaml"

_CENT = Decimal("0.01")


class PriceUnknown(LookupError):
    """The book has no price for this model, or for this class of token."""


class PriceBookError(ValueError):
    """The price book file does not describe a usable tariff."""


class PriceBasis(StrEnum):
    """Why an entry carries the prices it does."""

    #: A vendor's published price, read on `quoted_on` from `source_url`.
    VENDOR_TARIFF = "vendor_tariff"
    #: A model run on this machine. Priced at zero, and the entry has to say so.
    LOCAL_INFERENCE = "local_inference"


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Tokens one model call consumed. The three input classes are disjoint."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0

    def __post_init__(self) -> None:
        for name in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} is a token count, got {type(value).__name__}")
            if value < 0:
                raise ValueError(f"{name} cannot be negative, got {value}")

    def __add__(self, other: TokenUsage) -> TokenUsage:
        if not isinstance(other, TokenUsage):
            return NotImplemented
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            cache_write_input_tokens=(
                self.cache_write_input_tokens + other.cache_write_input_tokens
            ),
        )

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cached_input_tokens
            + self.cache_write_input_tokens
        )


@dataclass(frozen=True, slots=True)
class PriceEntry:
    """One model's quoted prices, in US dollars per million tokens."""

    model_id: str
    basis: PriceBasis
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    quoted_on: date | None = None
    source_url: str | None = None

    def __post_init__(self) -> None:
        if not self.model_id:
            raise PriceBookError("a price entry needs a model id")
        for name in (
            "input_per_mtok",
            "output_per_mtok",
            "cached_input_per_mtok",
            "cache_write_per_mtok",
        ):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, Decimal) or not value.is_finite():
                raise PriceBookError(f"{self.model_id}: {name} must be a finite Decimal")
            if value < 0:
                raise PriceBookError(f"{self.model_id}: {name} cannot be negative, got {value}")
            if self.basis is PriceBasis.LOCAL_INFERENCE and value != 0:
                raise PriceBookError(
                    f"{self.model_id}: a local_inference entry is priced at zero, and "
                    f"{name} is {value}. Quote it as a vendor_tariff with a source instead"
                )
        if self.basis is PriceBasis.VENDOR_TARIFF:
            if self.quoted_on is None or not self.source_url:
                raise PriceBookError(
                    f"{self.model_id}: a vendor_tariff entry names the day it was quoted "
                    f"(quoted_on) and the page it was read from (source_url), so a reader "
                    f"can check it and see how old it is"
                )
            if not self.source_url.startswith("https://"):
                raise PriceBookError(f"{self.model_id}: source_url must be an https URL")

    def usd(self, usage: TokenUsage) -> Decimal:
        """The modeled dollars for `usage`, exact. Raises on an unpriced class."""
        total = usage.input_tokens * self.input_per_mtok
        total += usage.output_tokens * self.output_per_mtok
        total += self._priced(
            usage.cached_input_tokens, self.cached_input_per_mtok, "cached_input_per_mtok"
        )
        total += self._priced(
            usage.cache_write_input_tokens, self.cache_write_per_mtok, "cache_write_per_mtok"
        )
        return total / TOKENS_PER_PRICE_UNIT

    def _priced(self, tokens: int, price: Decimal | None, name: str) -> Decimal:
        if tokens == 0:
            return Decimal(0)
        if price is None:
            raise PriceUnknown(
                f"{self.model_id} used {tokens} tokens priced by {name}, and the price "
                f"book quotes none for this model. Add the quoted price rather than "
                f"letting another rate stand in for it"
            )
        return tokens * price


@dataclass(frozen=True, slots=True)
class PriceBook:
    """A versioned set of `PriceEntry`, keyed by model id."""

    version: str
    entries: Mapping[str, PriceEntry]

    def __post_init__(self) -> None:
        if not self.version:
            raise PriceBookError("a price book carries a version, which every cost record names")
        for model_id, entry in self.entries.items():
            if entry.model_id != model_id:
                raise PriceBookError(f"entry {model_id!r} describes model {entry.model_id!r}")

    def price(self, model_id: str) -> PriceEntry:
        try:
            return self.entries[model_id]
        except KeyError:
            known = ", ".join(sorted(self.entries)) or "none"
            raise PriceUnknown(
                f"the price book {self.version} has no entry for {model_id!r} (it prices "
                f"{known}). Add one with its quoted_on date and source_url"
            ) from None

    def check_quotes(self, *, as_of: date) -> None:
        """Refuse an entry quoted after `as_of`, which section 6.3 forbids.

        The day is a parameter rather than a clock read, so a replay checks the
        book against the day it was recorded and two runs agree.
        """
        for entry in self.entries.values():
            if entry.quoted_on is not None and entry.quoted_on > as_of:
                raise PriceBookError(
                    f"{entry.model_id} is quoted on {entry.quoted_on}, after {as_of}. "
                    f"quoted_on is the day the source was read, so it cannot be in the future"
                )

    @classmethod
    def from_mapping(cls, document: Mapping[str, Any]) -> PriceBook:
        """Build a book from the parsed YAML document (`version`, `models`)."""
        if not isinstance(document, Mapping):
            raise PriceBookError("a price book is a mapping with `version` and `models`")
        unknown = set(document) - {"version", "models"}
        if unknown:
            raise PriceBookError(f"unknown top-level keys: {', '.join(sorted(unknown))}")
        version = document.get("version")
        models = document.get("models")
        if not isinstance(version, str):
            raise PriceBookError("`version` is a string, so 1.10 and 1.1 stay distinct")
        if not isinstance(models, Mapping):
            raise PriceBookError("`models` maps a model id to its prices")
        entries = {str(mid): _entry(str(mid), raw) for mid, raw in models.items()}
        return cls(version=version, entries=entries)

    @classmethod
    def load(cls, path: str | Path, *, as_of: date | None = None) -> PriceBook:
        """Read a price book file. With `as_of`, also refuse a future quote."""
        text = Path(path).read_text(encoding="utf-8")
        document, diagnostics = parse(text, str(path))
        if diagnostics:
            raise PriceBookError("; ".join(d.message for d in diagnostics))
        book = cls.from_mapping(document)
        if as_of is not None:
            book.check_quotes(as_of=as_of)
        return book


_ENTRY_KEYS = frozenset(
    {
        "basis",
        "input_per_mtok",
        "output_per_mtok",
        "cached_input_per_mtok",
        "cache_write_per_mtok",
        "quoted_on",
        "source_url",
    }
)


def _entry(model_id: str, raw: object) -> PriceEntry:
    if not isinstance(raw, Mapping):
        raise PriceBookError(f"{model_id}: an entry is a mapping of prices")
    unknown = set(raw) - _ENTRY_KEYS
    if unknown:
        raise PriceBookError(f"{model_id}: unknown keys {', '.join(sorted(map(str, unknown)))}")
    try:
        basis = PriceBasis(raw.get("basis"))
    except ValueError:
        allowed = ", ".join(b.value for b in PriceBasis)
        raise PriceBookError(f"{model_id}: basis is one of {allowed}") from None
    quoted_on = raw.get("quoted_on")
    return PriceEntry(
        model_id=model_id,
        basis=basis,
        input_per_mtok=_required_price(model_id, "input_per_mtok", raw.get("input_per_mtok")),
        output_per_mtok=_required_price(model_id, "output_per_mtok", raw.get("output_per_mtok")),
        cached_input_per_mtok=_price(
            model_id, "cached_input_per_mtok", raw.get("cached_input_per_mtok"), False
        ),
        cache_write_per_mtok=_price(
            model_id, "cache_write_per_mtok", raw.get("cache_write_per_mtok"), False
        ),
        quoted_on=_date(model_id, quoted_on) if quoted_on is not None else None,
        source_url=None if raw.get("source_url") is None else str(raw.get("source_url")),
    )


def _required_price(model_id: str, name: str, raw: object) -> Decimal:
    price = _price(model_id, name, raw, True)
    if price is None:
        raise PriceBookError(f"{model_id}: {name} is required")
    return price


def _price(model_id: str, name: str, raw: object, required: bool) -> Decimal | None:
    if raw is None:
        if required:
            raise PriceBookError(f"{model_id}: {name} is required")
        return None
    if not isinstance(raw, str):
        # A YAML float such as 0.1 has already lost its exact value by the time
        # it reaches here, so a price is written as a quoted string.
        raise PriceBookError(f"{model_id}: write {name} as a quoted string, got {raw!r}")
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise PriceBookError(f"{model_id}: {name} {raw!r} is not a number") from None


def _date(model_id: str, raw: object) -> date:
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise PriceBookError(f"{model_id}: quoted_on {raw!r} is not an ISO date") from None


@dataclass(frozen=True, slots=True)
class CostRecord:
    """One priced event (section 3.7). A model call, or a tool call."""

    question_id: str
    seq: int
    subsystem: str
    tool: str | None
    model_id: str | None
    usage: TokenUsage
    usd_modeled: Decimal
    price_book_version: str
    usd_actual: Decimal | None = None

    @property
    def input_tokens(self) -> int:
        return self.usage.input_tokens

    @property
    def output_tokens(self) -> int:
        return self.usage.output_tokens

    @property
    def cached_input_tokens(self) -> int:
        return self.usage.cached_input_tokens

    def as_record(self) -> dict[str, Any]:
        """A JSON-ready dict, with dollars as strings so no float touches them."""
        return {
            "question_id": self.question_id,
            "seq": self.seq,
            "subsystem": self.subsystem,
            "tool": self.tool,
            "model_id": self.model_id,
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "cached_input_tokens": self.usage.cached_input_tokens,
            "cache_write_input_tokens": self.usage.cache_write_input_tokens,
            "usd_modeled": str(self.usd_modeled),
            "usd_actual": None if self.usd_actual is None else str(self.usd_actual),
            "price_book_version": self.price_book_version,
        }


@dataclass(frozen=True, slots=True)
class QuestionCost:
    """Everything one question spent, and whether it ended in an answer."""

    question_id: str
    answered: bool
    records: tuple[CostRecord, ...]
    price_book_version: str

    @property
    def usage(self) -> TokenUsage:
        total = TokenUsage()
        for record in self.records:
            total = total + record.usage
        return total

    @property
    def usd_modeled(self) -> Decimal:
        """The exact sum of every record. Never rounded."""
        return sum((r.usd_modeled for r in self.records), Decimal(0))

    @property
    def model_usd(self) -> Decimal:
        return sum((r.usd_modeled for r in self.records if r.model_id is not None), Decimal(0))

    @property
    def tool_usd(self) -> Decimal:
        return sum((r.usd_modeled for r in self.records if r.model_id is None), Decimal(0))

    @property
    def model_calls(self) -> int:
        return sum(1 for r in self.records if r.model_id is not None)

    def usd_cents(self) -> Decimal:
        """The total rounded to the cent, half-even. For display only."""
        return self.usd_modeled.quantize(_CENT, rounding=ROUND_HALF_EVEN)


@dataclass
class CostMeter:
    """The counter for one question. Open, record, close.

    Records are numbered in the order they arrive, so two runs of one seed
    produce the same sequence and the same totals. A closed meter refuses more
    records, because a cost added after the answer was reported would make the
    reported total wrong without anyone seeing it change.
    """

    price_book: PriceBook
    question_id: str
    _records: list[CostRecord] = field(default_factory=list, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.question_id:
            raise ValueError("a cost meter belongs to one question, so it needs its id")

    def record_model_call(
        self,
        model_id: str,
        usage: TokenUsage,
        *,
        subsystem: str = "agent",
        tool: str | None = None,
    ) -> CostRecord:
        """Price one model call from the book and keep the record."""
        entry = self.price_book.price(model_id)
        return self._append(
            subsystem=subsystem,
            tool=tool,
            model_id=model_id,
            usage=usage,
            usd=entry.usd(usage),
        )

    def record_tool_call(
        self,
        tool: str,
        *,
        usd_modeled: Decimal = Decimal(0),
        subsystem: str = "agent",
    ) -> CostRecord:
        """Keep a tool call. Its cost is what the tool itself models, often zero."""
        if not isinstance(usd_modeled, Decimal) or not usd_modeled.is_finite():
            raise TypeError("usd_modeled is a finite Decimal, so the total stays exact")
        if usd_modeled < 0:
            raise ValueError(f"a tool call cannot cost {usd_modeled}")
        return self._append(
            subsystem=subsystem,
            tool=tool,
            model_id=None,
            usage=TokenUsage(),
            usd=usd_modeled,
        )

    def records(self) -> tuple[CostRecord, ...]:
        return tuple(self._records)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self, *, answered: bool) -> QuestionCost:
        """Freeze the meter into a `QuestionCost`. `answered` is the outcome.

        A refused or abstained question is closed with `answered=False`. Its
        spend still counts toward `cost_per_answered_question`, because the
        tokens were paid for whether or not an answer shipped.
        """
        if self._closed:
            raise RuntimeError(f"the meter for {self.question_id!r} is already closed")
        self._closed = True
        return QuestionCost(
            question_id=self.question_id,
            answered=answered,
            records=tuple(self._records),
            price_book_version=self.price_book.version,
        )

    def _append(
        self,
        *,
        subsystem: str,
        tool: str | None,
        model_id: str | None,
        usage: TokenUsage,
        usd: Decimal,
    ) -> CostRecord:
        if self._closed:
            raise RuntimeError(
                f"the meter for {self.question_id!r} is closed, so its total has been "
                f"reported. Open a new meter for a new question"
            )
        record = CostRecord(
            question_id=self.question_id,
            seq=len(self._records),
            subsystem=subsystem,
            tool=tool,
            model_id=model_id,
            usage=usage,
            usd_modeled=usd,
            price_book_version=self.price_book.version,
        )
        self._records.append(record)
        return record


def cost_per_answered_question(costs: Iterable[QuestionCost]) -> Decimal | None:
    """Total modeled spend over the number of questions that got an answer.

    Unanswered questions add to the numerator and not to the denominator: the
    unit economic is what it costs to get one answer out, including the
    attempts that produced none. None when nothing was answered, because a
    ratio over zero is not a cost and zero would read as free.
    """
    spend = Decimal(0)
    answered = 0
    books: set[str] = set()
    for cost in costs:
        spend += cost.usd_modeled
        answered += 1 if cost.answered else 0
        books.add(cost.price_book_version)
    if len(books) > 1:
        raise ValueError(
            f"these costs were priced from {len(books)} price books "
            f"({', '.join(sorted(books))}), so their sum mixes two tariffs"
        )
    if answered == 0:
        return None
    return spend / answered
