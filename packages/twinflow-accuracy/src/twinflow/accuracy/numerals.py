"""Sentence segmentation and numeral extraction for the grounding checker (E26f).

docs/design/ai-layer.md section 5.3.2(f) fixes what counts: digits, decimals,
thousands separators, percentages, currency symbols and codes, ranges
(`12 to 15`), scientific notation, and spelled-out integers up to twenty. Each
numeral is normalized to a value, a unit, and a magnitude class using the unit
tokens around it, so `97.3%`, `97.3 percent`, and a ledger ratio of 0.973 are one
number, and `2.5 hours` and a ledger 9000 seconds are one number.

The same section names four kinds of numeral that are not quantity claims and
may pass unmatched behind a flag: a numeral echoed from the question, a list
index, a sim-time timestamp inside a result's window, and an identifier. So the
extractor does not throw those away. It classifies them, and the checker decides
what each class is allowed to do under the policy in force.

What is not a numeral at all
----------------------------
A token that fuses letters and digits into one word is a name, not a quantity:
`WP-P2-07`, `v0.3.0`, `E26`, `L1`, `SCN-F1`, `ST-04`, `PCG64`. Grounding checks
numbers, and none of these states one, so they are reported in
`Extraction.skipped` with the reason rather than dropped in silence. The same
goes for a bare dotted triple such as `0.3.0` and for a URL. A fused token whose
tail is a known unit, scale, or ordinal suffix (`12kg`, `5ms`, `12k`, `3rd`,
`12-hour`) is a quantity and is extracted as one.

A number that follows an identifier noun (`station 4`, `clause 4.2.1`,
`finding #1187`) is extracted as an identifier numeral. It states which thing,
not how much, and the checker admits it unmatched only behind
`allow_identifier_match`, which the design leaves off by default.

Calendar dates and clock times are one timestamp token each, so `2026-12-16` is
never read as the three quantities 2026, 12, and 16. A year after a temporal
preposition (`in 2026`) is a timestamp too. Spelled ordinals (`first`,
`second`) are not extracted: the design lists spelled cardinals only, and
`second` is also a unit of time.

Everything here is a pure function of the text. No clock, no locale, no model.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

# --------------------------------------------------------------------------
# Units
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Unit:
    """A unit token, normalized: its canonical spelling, its base, and the
    factor that converts a value in this unit to a value in the base."""

    canonical: str
    base: str
    magnitude_class: str
    factor: Decimal


def _u(canonical: str, base: str, cls: str, factor: str) -> Unit:
    return Unit(canonical, base, cls, Decimal(factor))


_PERCENT = _u("%", "ratio", "ratio", "0.01")
_RATIO = _u("ratio", "ratio", "ratio", "1")

#: Case-sensitive spellings first: `M` is a scale and `m` a meter, `t` a tonne
#: and `T` nothing at all.
_EXACT_UNITS: dict[str, Unit] = {
    "%": _PERCENT,
    "ms": _u("ms", "s", "duration", "0.001"),
    "us": _u("us", "s", "duration", "0.000001"),
    "µs": _u("us", "s", "duration", "0.000001"),
    "s": _u("s", "s", "duration", "1"),
    "min": _u("min", "s", "duration", "60"),
    "h": _u("h", "s", "duration", "3600"),
    "g": _u("g", "kg", "mass", "0.001"),
    "kg": _u("kg", "kg", "mass", "1"),
    "t": _u("t", "kg", "mass", "1000"),
    "lb": _u("lb", "kg", "mass", "0.45359237"),
    "lbs": _u("lb", "kg", "mass", "0.45359237"),
    "mm": _u("mm", "m", "distance", "0.001"),
    "cm": _u("cm", "m", "distance", "0.01"),
    "m": _u("m", "m", "distance", "1"),
    "km": _u("km", "m", "distance", "1000"),
    "ft": _u("ft", "m", "distance", "0.3048"),
    "mi": _u("mi", "m", "distance", "1609.344"),
    "Wh": _u("Wh", "kWh", "energy", "0.001"),
    "kWh": _u("kWh", "kWh", "energy", "1"),
    "MWh": _u("MWh", "kWh", "energy", "1000"),
    "J": _u("J", "kWh", "energy", str(Decimal(1) / Decimal(3600000))),
    "kJ": _u("kJ", "kWh", "energy", str(Decimal(1) / Decimal(3600))),
    "MJ": _u("MJ", "kWh", "energy", str(Decimal(1) / Decimal("3.6"))),
    "°C": _u("degC", "degC", "temperature", "1"),
    "°F": _u("degF", "degF", "temperature", "1"),
    "x": _u("x", "x", "ratio", "1"),
    "×": _u("x", "x", "ratio", "1"),
    "$": _u("USD", "USD", "currency", "1"),
    "€": _u("EUR", "EUR", "currency", "1"),
    "£": _u("GBP", "GBP", "currency", "1"),
    "¥": _u("JPY", "JPY", "currency", "1"),
}

_CURRENCY_CODES = ("USD", "EUR", "GBP", "JPY", "CAD", "AUD", "CHF", "CNY", "INR")
for _code in _CURRENCY_CODES:
    _EXACT_UNITS[_code] = _u(_code, _code, "currency", "1")

#: Word spellings, matched without regard to case.
_WORD_UNITS: dict[str, Unit] = {
    "percent": _PERCENT,
    "pct": _PERCENT,
    "ratio": _RATIO,
    "fraction": _RATIO,
    "millisecond": _EXACT_UNITS["ms"],
    "milliseconds": _EXACT_UNITS["ms"],
    "msec": _EXACT_UNITS["ms"],
    "microsecond": _EXACT_UNITS["us"],
    "microseconds": _EXACT_UNITS["us"],
    "sec": _EXACT_UNITS["s"],
    "secs": _EXACT_UNITS["s"],
    "second": _EXACT_UNITS["s"],
    "seconds": _EXACT_UNITS["s"],
    "mins": _EXACT_UNITS["min"],
    "minute": _EXACT_UNITS["min"],
    "minutes": _EXACT_UNITS["min"],
    "hr": _EXACT_UNITS["h"],
    "hrs": _EXACT_UNITS["h"],
    "hour": _EXACT_UNITS["h"],
    "hours": _EXACT_UNITS["h"],
    "day": _u("d", "s", "duration", "86400"),
    "days": _u("d", "s", "duration", "86400"),
    "week": _u("wk", "s", "duration", "604800"),
    "weeks": _u("wk", "s", "duration", "604800"),
    "gram": _EXACT_UNITS["g"],
    "grams": _EXACT_UNITS["g"],
    "kilogram": _EXACT_UNITS["kg"],
    "kilograms": _EXACT_UNITS["kg"],
    "tonne": _EXACT_UNITS["t"],
    "tonnes": _EXACT_UNITS["t"],
    "pound": _EXACT_UNITS["lb"],
    "pounds": _EXACT_UNITS["lb"],
    "meter": _EXACT_UNITS["m"],
    "meters": _EXACT_UNITS["m"],
    "metre": _EXACT_UNITS["m"],  # spell-ok metre a spelling an answer may contain
    "metres": _EXACT_UNITS["m"],  # spell-ok metres a spelling an answer may contain
    "kilometer": _EXACT_UNITS["km"],
    "kilometers": _EXACT_UNITS["km"],
    "feet": _EXACT_UNITS["ft"],
    "foot": _EXACT_UNITS["ft"],
    "mile": _EXACT_UNITS["mi"],
    "miles": _EXACT_UNITS["mi"],
    "degc": _EXACT_UNITS["°C"],
    "celsius": _EXACT_UNITS["°C"],
    "degf": _EXACT_UNITS["°F"],
    "fahrenheit": _EXACT_UNITS["°F"],
    "times": _EXACT_UNITS["x"],
    "dollar": _EXACT_UNITS["$"],
    "dollars": _EXACT_UNITS["$"],
    "euro": _EXACT_UNITS["€"],
    "euros": _EXACT_UNITS["€"],
}

#: A scale word or suffix multiplies the value and leaves the unit alone.
_SCALES: dict[str, Decimal] = {
    "k": Decimal(1000),
    "K": Decimal(1000),
    "M": Decimal(1000000),
    "B": Decimal(1000000000),
    "bn": Decimal(1000000000),
    "thousand": Decimal(1000),
    "million": Decimal(1000000),
    "billion": Decimal(1000000000),
}

_ORDINAL_SUFFIXES = ("st", "nd", "rd", "th")


def lookup_unit(token: str | None) -> Unit | None:
    """The unit a token names, or None when it names no unit this table knows.

    Used for both sides of a match: a unit word in an answer, and the unit a
    ledger producer declared. An unknown unit is not an error. It means the
    value is compared as a bare number.
    """
    if token is None:
        return None
    token = token.strip()
    if token in _EXACT_UNITS:
        return _EXACT_UNITS[token]
    return _WORD_UNITS.get(token.lower())


# --------------------------------------------------------------------------
# The extracted record
# --------------------------------------------------------------------------


class NumeralKind(StrEnum):
    """What a numeral is, which decides what it may do unmatched."""

    QUANTITY = "quantity"
    RANK = "rank"
    LIST_INDEX = "list_index"
    TIMESTAMP = "timestamp"
    SIM_TIME = "sim_time"
    IDENTIFIER = "identifier"


@dataclass(frozen=True, slots=True)
class Sentence:
    index: int
    start: int
    end: int
    text: str


@dataclass(frozen=True, slots=True)
class Numeral:
    """One numeral found in a text, with its offsets so a sentence can be cut.

    `value` is in the unit as written; `base_value` converts it to the unit's
    base. A timestamp carries `moment` (a closed calendar interval as wide as
    the precision written) or `clock` (a time of day with no date), and no value.
    """

    text: str
    start: int
    end: int
    sentence: int
    kind: NumeralKind
    value: Decimal | None = None
    unit: Unit | None = None
    signed: bool = False
    noun: str | None = None
    moment: tuple[datetime, datetime] | None = None
    clock: time | None = None

    @property
    def magnitude_class(self) -> str | None:
        return self.unit.magnitude_class if self.unit else None


@dataclass(frozen=True, slots=True)
class Skipped:
    """A token that looks numeric and is not a numeral, with the reason."""

    text: str
    start: int
    end: int
    reason: str


@dataclass(frozen=True, slots=True)
class Extraction:
    sentences: tuple[Sentence, ...]
    numerals: tuple[Numeral, ...]
    skipped: tuple[Skipped, ...]


# --------------------------------------------------------------------------
# Patterns
# --------------------------------------------------------------------------

_URL = re.compile(r"\b(?:https?|ftp)://[^\s<>()\"']+")

_ISO = re.compile(
    r"(?<![\w.])\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?(?![\w])"
)

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + ")"
_DAY_MONTH_YEAR = re.compile(
    rf"(?<![\w.])(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m>{_MONTH})\.?,?\s+(?P<y>\d{{4}})(?!\w)",
    re.IGNORECASE,
)
_MONTH_DAY_YEAR = re.compile(
    rf"(?<![\w.])(?P<m>{_MONTH})\.?\s+(?P<d>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y>\d{{4}})(?!\w)",
    re.IGNORECASE,
)
_MONTH_YEAR = re.compile(rf"(?<![\w.])(?P<m>{_MONTH})\.?\s+(?P<y>\d{{4}})(?!\w)", re.IGNORECASE)
_CLOCK = re.compile(
    r"(?<![\w.:])(?P<h>[01]?\d|2[0-3]):(?P<mi>[0-5]\d)(?::(?P<s>[0-5]\d))?"
    r"(?:\s?(?P<ampm>[AaPp])\.?[Mm]\.?)?(?![\w:])"
)
_YEAR = re.compile(
    r"\b(?:in|since|during|until|through|from|before|after)\s+(?P<y>(?:19|20)\d{2})(?![\w.,]\d|\w)",
    re.IGNORECASE,
)

_SIM_TIME = re.compile(
    r"\b(?:(?:sim(?:ulation)?[- ]time|sim[- ]tick|tick)\s*[=:]?\s*|t\s*=\s*)"
    r"(?P<n>\d+)(?![\w.,]\d|\w)",
    re.IGNORECASE,
)

_LIST_MARKER = re.compile(r"^[ \t]*(?:[-*•][ \t]+)?\(?(?P<n>\d{1,3})[.)](?=[ \t]+\S)", re.MULTILINE)

#: Nouns after which a number names a thing rather than measuring one.
_ID_NOUNS = (
    "aisle",
    "bay",
    "case",
    "chapter",
    "clause",
    "conveyor",
    "device",
    "dock",
    "door",
    "figure",
    "finding",
    "id",
    "lane",
    "layer",
    "line",
    "no",
    "number",
    "order",
    "page",
    "phase",
    "requirement",
    "rule",
    "run",
    "scenario",
    "section",
    "seed",
    "sensor",
    "shift",
    "sop",
    "station",
    "step",
    "table",
    "ticket",
    "tier",
    "version",
    "zone",
)
_ID_REF = re.compile(
    r"(?:\b(?P<noun>" + "|".join(_ID_NOUNS) + r")\.?\s*#?\s*|(?P<hash>#))"
    r"(?P<n>\d+(?:\.\d+)*)(?![\w]|[.,]\d)",
    re.IGNORECASE,
)

_FUSED = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_\-./]*[A-Za-z0-9_%]|[A-Za-z0-9_]")
_NUMERIC_CORE = r"[-+−]?[$€£¥]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?"
_FUSED_QUANTITY = re.compile(
    rf"^{_NUMERIC_CORE}(?:-?(?P<suffix>[A-Za-zµ°%]+))?(?P<per>/[A-Za-z]+)?$"
)

_DOTTED = re.compile(r"(?<![\w.])\d+(?:\.\d+){2,}(?![\w]|\.\d)")

_NUMBER = re.compile(
    r"(?<![\w.])"
    r"(?P<cur>[$€£¥])?(?P<sign>[-+−])?(?P<cur2>[$€£¥])?"
    r"(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    r"(?P<exp>[eE][-+]?\d+)?"
    r"(?![\d])"
)

_SPELLED = {
    word: n
    for n, word in enumerate(
        (
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        )
    )
}
_SPELLED_RE = re.compile(
    r"\b(?P<w>" + "|".join(sorted(_SPELLED, key=len, reverse=True)) + r")\b", re.IGNORECASE
)
#: `one` is a pronoun more often than a count. These frames read as the pronoun.
_ONE_BEFORE = re.compile(r"\b(?:no|the|this|that|which|each|any|every|another)\s+$", re.IGNORECASE)
_ONE_AFTER = re.compile(r"^\s+(?:of|another|or\s+more|by\s+one)\b", re.IGNORECASE)

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9$€£¥−-])")


# --------------------------------------------------------------------------
# Segmentation
# --------------------------------------------------------------------------


def segment(text: str) -> tuple[Sentence, ...]:
    """Split text into sentences, keeping offsets into the original.

    A line break always ends a sentence, so each list item is its own sentence.
    Within a line, a sentence ends at terminal punctuation followed by space and
    a capital or a digit. A decimal point is never a break, because it has no
    space after it, and a list marker at the start of a line is never one either.
    """
    sentences: list[Sentence] = []
    for line in re.finditer(r"[^\n]+", text):
        body_start = line.start()
        marker = _LIST_MARKER.match(text, line.start(), line.end())
        cursor = line.start()
        # The marker's own dot is not a sentence end, so the search starts past it.
        search_from = marker.end() + 1 if marker else body_start
        for brk in _SENTENCE_BREAK.finditer(text, search_from, line.end()):
            _append(sentences, text, cursor, brk.start())
            cursor = brk.end()
        _append(sentences, text, cursor, line.end())
    return tuple(sentences)


def _append(sentences: list[Sentence], text: str, start: int, end: int) -> None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if end > start:
        sentences.append(Sentence(len(sentences), start, end, text[start:end]))


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------


class _Claims:
    """Spans already taken, so a later, looser pattern never re-reads them."""

    def __init__(self, size: int) -> None:
        self._taken = bytearray(size)

    def free(self, start: int, end: int) -> bool:
        return not any(self._taken[start:end])

    def take(self, start: int, end: int) -> None:
        self._taken[start:end] = b"\x01" * (end - start)


def extract(text: str) -> Extraction:
    """Every numeral in `text`, classified, plus every numeric-looking token
    that is not one, with the reason it was set aside."""
    sentences = segment(text)
    claims = _Claims(len(text))
    found: list[Numeral] = []
    skipped: list[Skipped] = []

    def sentence_of(offset: int) -> int:
        for s in sentences:
            if s.start <= offset < s.end:
                return s.index
        return sentences[-1].index if sentences else 0

    def add(start: int, end: int, kind: NumeralKind, **fields: Any) -> None:
        claims.take(start, end)
        found.append(Numeral(text[start:end], start, end, sentence_of(start), kind, **fields))

    def skip(start: int, end: int, reason: str) -> None:
        claims.take(start, end)
        skipped.append(Skipped(text[start:end], start, end, reason))

    for m in _URL.finditer(text):
        skip(m.start(), m.end(), "url")

    for start, end, moment, clock in _timestamps(text, claims):
        add(start, end, NumeralKind.TIMESTAMP, moment=moment, clock=clock)

    for m in _SIM_TIME.finditer(text):
        if claims.free(m.start(), m.end()):
            add(m.start(), m.end(), NumeralKind.SIM_TIME, value=Decimal(m.group("n")))

    for m in _LIST_MARKER.finditer(text):
        if claims.free(m.start("n"), m.end("n")):
            add(m.start("n"), m.end("n"), NumeralKind.LIST_INDEX, value=Decimal(m.group("n")))
            # The bracket and the dot belong to the marker, not to a later number.
            claims.take(m.start(), m.end())

    for m in _ID_REF.finditer(text):
        if not claims.free(m.start("n"), m.end("n")):
            continue
        digits = m.group("n")
        value = Decimal(digits) if "." not in digits else None
        noun = (m.group("noun") or "#").lower()
        add(m.start("n"), m.end("n"), NumeralKind.IDENTIFIER, value=value, noun=noun)

    for m in _FUSED.finditer(text):
        token = m.group()
        if not (any(c.isalpha() for c in token) and any(c.isdigit() for c in token)):
            continue
        start, end = m.start(), m.end()
        stripped = token.rstrip(".")
        end -= len(token) - len(stripped)
        if not claims.free(start, end):
            continue
        quantity = _FUSED_QUANTITY.match(stripped)
        suffix = quantity.group("suffix") if quantity else None
        if quantity and (suffix is None or _known_suffix(suffix)):
            continue
        skip(start, end, "identifier_token")

    for m in _DOTTED.finditer(text):
        if claims.free(m.start(), m.end()):
            skip(m.start(), m.end(), "dotted_identifier")

    for m in _NUMBER.finditer(text):
        start = m.start()
        if not claims.free(start, m.end()):
            continue
        numeral = _quantity(text, m, start, sentence_of(start))
        if numeral is not None:
            claims.take(numeral.start, numeral.end)
            found.append(numeral)

    for m in _SPELLED_RE.finditer(text):
        if not claims.free(m.start(), m.end()):
            continue
        word = m.group("w").lower()
        if word == "one" and (
            _ONE_BEFORE.search(text[: m.start()]) or _ONE_AFTER.match(text[m.end() :])
        ):
            continue
        unit, end = _unit_after(text, m.end())
        add(m.start(), end, NumeralKind.QUANTITY, value=Decimal(_SPELLED[word]), unit=unit)

    found.sort(key=lambda n: (n.start, n.end))
    skipped.sort(key=lambda s: (s.start, s.end))
    return Extraction(sentences, tuple(found), tuple(skipped))


def identifier_tokens(text: str) -> frozenset[str]:
    """The ids `text` writes, lowercased: each token that fuses letters with
    digits and is not a quantity with its unit, as `extract` sets them aside."""
    return frozenset(
        token.text.lower() for token in extract(text).skipped if token.reason == "identifier_token"
    )


def _known_suffix(suffix: str) -> bool:
    return (
        suffix in _SCALES
        or suffix.lower() in _ORDINAL_SUFFIXES
        or lookup_unit(suffix) is not None
        or (len(suffix) > 1 and suffix[0] in _SCALES and lookup_unit(suffix[1:]) is not None)
    )


def _quantity(text: str, m: re.Match[str], start: int, sentence: int) -> Numeral | None:
    """One quantity, with its sign, scale, and unit resolved from the text around it."""
    raw = m.group("num").replace(",", "") + (m.group("exp") or "")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    sign = m.group("sign")
    signed = sign is not None
    if sign in ("-", "−"):
        value = -value
    currency_symbol = m.group("cur") or m.group("cur2")
    unit = lookup_unit(currency_symbol) if currency_symbol else None
    end = m.end()

    # A currency code written before the number: `USD 1,234`.
    if unit is None:
        before = re.search(r"\b(" + "|".join(_CURRENCY_CODES) + r")\s?$", text[:start])
        if before:
            unit = lookup_unit(before.group(1))
            start = before.start()

    fused = re.match(r"-?([A-Za-zµ°%]+)", text[end:])
    if fused:
        suffix = fused.group(1)
        if suffix.lower() in _ORDINAL_SUFFIXES and "." not in raw and "e" not in raw.lower():
            return Numeral(
                text[start : end + len(fused.group())],
                start,
                end + len(fused.group()),
                sentence,
                NumeralKind.RANK,
                value=value,
                signed=signed,
            )
        # A whole unit first, so `12kg` is twelve kilograms and not twelve
        # thousand grams.
        if lookup_unit(suffix):
            unit = unit or lookup_unit(suffix)
            end += len(fused.group())
        elif suffix in _SCALES:
            value *= _SCALES[suffix]
            end += len(fused.group())
        elif len(suffix) > 1 and suffix[0] in _SCALES and lookup_unit(suffix[1:]):
            value *= _SCALES[suffix[0]]
            unit = unit or lookup_unit(suffix[1:])
            end += len(fused.group())
        else:
            return None
    else:
        scale = re.match(r"\s+(thousand|million|billion|bn)\b", text[end:])
        if scale:
            value *= _SCALES[scale.group(1)]
            end += len(scale.group())

    if unit is None or unit.magnitude_class == "currency":
        following, new_end = _unit_after(text, end)
        if following is not None and (unit is None or following.magnitude_class == "currency"):
            unit = following
            end = new_end

    return Numeral(
        text[start:end],
        start,
        end,
        sentence,
        NumeralKind.QUANTITY,
        value=value,
        unit=unit,
        signed=signed,
    )


def _unit_after(text: str, end: int) -> tuple[Unit | None, int]:
    """The unit token directly after a number, if it is one this table knows."""
    rest = text[end:]
    percent = re.match(r"\s?%", rest)
    if percent:
        return _PERCENT, end + percent.end()
    per_cent = re.match(r"\s+per\s+cent\b", rest, re.IGNORECASE)
    if per_cent:
        return _PERCENT, end + per_cent.end()
    degree = re.match(r"\s?(°[CF])", rest)
    if degree:
        return lookup_unit(degree.group(1)), end + degree.end()
    word = re.match(r"\s+([A-Za-zµ$€£¥]+)(?![\w/])", rest)
    if word:
        unit = lookup_unit(word.group(1))
        if unit is not None:
            return unit, end + word.end()
    return None, end


# --------------------------------------------------------------------------
# Timestamps
# --------------------------------------------------------------------------


def _timestamps(
    text: str, claims: _Claims
) -> Iterator[tuple[int, int, tuple[datetime, datetime] | None, time | None]]:
    """Calendar dates, date-times, clock times, and years after a preposition.

    Each is yielded once, widest pattern first, and its span is claimed so the
    number pass never reads `2026-12-16` as three quantities.
    """
    for m in _ISO.finditer(text):
        claims.take(m.start(), m.end())
        yield m.start(), m.end(), _iso_interval(m.group()), None

    for pattern in (_DAY_MONTH_YEAR, _MONTH_DAY_YEAR):
        for m in pattern.finditer(text):
            if not claims.free(m.start(), m.end()):
                continue
            claims.take(m.start(), m.end())
            yield m.start(), m.end(), _day_interval(m.group("y"), m.group("m"), m.group("d")), None

    for m in _MONTH_YEAR.finditer(text):
        if not claims.free(m.start(), m.end()):
            continue
        claims.take(m.start(), m.end())
        year, month = int(m.group("y")), _MONTHS[m.group("m").lower()]
        first = datetime(year, month, 1, tzinfo=UTC)
        nxt = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=UTC)
        yield m.start(), m.end(), (first, nxt - timedelta(microseconds=1)), None

    for m in _CLOCK.finditer(text):
        if not claims.free(m.start(), m.end()):
            continue
        hour = int(m.group("h"))
        if m.group("ampm"):
            if hour > 12 or hour == 0:
                continue
            hour = hour % 12 + (12 if m.group("ampm").lower() == "p" else 0)
        claims.take(m.start(), m.end())
        yield m.start(), m.end(), None, time(hour, int(m.group("mi")), int(m.group("s") or 0))

    for m in _YEAR.finditer(text):
        if not claims.free(m.start("y"), m.end("y")):
            continue
        claims.take(m.start("y"), m.end("y"))
        year = int(m.group("y"))
        first = datetime(year, 1, 1, tzinfo=UTC)
        yield (
            m.start("y"),
            m.end("y"),
            (first, datetime(year + 1, 1, 1, tzinfo=UTC) - timedelta(microseconds=1)),
            None,
        )


def _iso_interval(token: str) -> tuple[datetime, datetime] | None:
    """The closed interval an ISO token names: one instant, or one whole day."""
    try:
        if len(token) == 10:
            day = date.fromisoformat(token)
            start = datetime(day.year, day.month, day.day, tzinfo=UTC)
            return start, start + timedelta(days=1) - timedelta(microseconds=1)
        moment = datetime.fromisoformat(token.replace(" ", "T"))
    except ValueError:
        return None
    moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return moment, moment


def _day_interval(year: str, month: str, day: str) -> tuple[datetime, datetime] | None:
    try:
        start = datetime(int(year), _MONTHS[month.lower()], int(day), tzinfo=UTC)
    except ValueError:
        return None
    return start, start + timedelta(days=1) - timedelta(microseconds=1)
