"""The `filter` of a webhook subscription: a small predicate over an event's payload.

docs/design/foundations.md section 6 calls it a CEL-style predicate over the
payload, and gives one example, `severity >= high`. It gives no grammar, so the
grammar here is this module's own, and it is not CEL:

    any      := all ("||" all)*
    all      := one ("&&" one)*
    one      := "!" one | "(" any ")" | operand [op operand]
    op       := "==" | "!=" | "<" | "<=" | ">" | ">=" | "in"
    operand  := field | "text" | 'text' | number | true | false | null
              | level | "[" operand ("," operand)* "]"
    field    := name ("." name)*
    level    := info | low | medium | high | critical

A field is read from the payload. A level is one of the five finding
severities, lowest first. It compares with the severity record of a finding,
which carries its `level`, and with the plain word in either case.

A filter can meet an event it cannot judge: the field is missing, or the two
sides are of different kinds, such as a number against a word. The answer is
then unknown, and not false. Unknown passes through `!`, and through `&&` and
`||` unless the other side settles the answer. An event with an unknown answer
is not sent, and the dispatcher counts it, because a filter with a misspelled
field would otherwise look like a quiet week.

A filter that does not parse is refused with `TF-C013` and the column of the
failure, counted from 1. A filter can arrive over HTTP, so its length and its
nesting are capped.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Mapping
from typing import Any

#: The finding severities, lowest first, as `finding/v1` orders them.
SEVERITY_LEVELS = ("info", "low", "medium", "high", "critical")

#: The longest filter, in characters, and the deepest nesting.
MAX_FILTER_LENGTH = 1000
MAX_FILTER_DEPTH = 32

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w.]))
      | (?P<text>"[^"]*"|'[^']*')
      | (?P<word>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)
      | (?P<sign>&&|\|\||==|!=|<=|>=|[<>!()\[\],])
    )""",
    re.VERBOSE,
)

_ORDERS: dict[str, Callable[[Any, Any], bool]] = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_CONSTANTS: dict[str, bool | None] = {"true": True, "false": False, "null": None}


class WebhookFilterError(ValueError):
    """A filter that does not parse. `column` is where, counted from 1."""

    def __init__(self, reason: str, column: int) -> None:
        super().__init__(f"TF-C013: filter, column {column}: {reason}")
        self.column = column


class _Level:
    """A severity written in the filter."""

    __slots__ = ("rank",)

    def __init__(self, rank: int) -> None:
        self.rank = rank


class _Missing:
    """What a field the payload does not carry reads as."""


_MISSING = _Missing()

_Operand = Callable[[Mapping[str, Any]], Any]
_Predicate = Callable[[Mapping[str, Any]], bool | None]


class WebhookFilter:
    """One parsed filter. `accepts` answers for one payload."""

    def __init__(self, text: str) -> None:
        if len(text) > MAX_FILTER_LENGTH:
            raise WebhookFilterError(
                f"the filter is {len(text)} characters long, and {MAX_FILTER_LENGTH} is the cap",
                MAX_FILTER_LENGTH + 1,
            )
        self.text = text
        self._predicate = _Parser(text).parse()

    def accepts(self, data: Mapping[str, Any]) -> bool | None:
        """Whether the payload passes. None when the filter cannot judge it."""
        return self._predicate(data)


class _Parser:
    def __init__(self, text: str) -> None:
        self._tokens: list[tuple[str, str, int]] = []
        at, end = 0, len(text.rstrip())
        while at < end:
            match = _TOKEN.match(text, at)
            if match is None:
                column = at + len(text[at:]) - len(text[at:].lstrip()) + 1
                raise WebhookFilterError(f"{text[column - 1]!r} starts nothing", column)
            kind = str(match.lastgroup)
            self._tokens.append((kind, match[kind], match.start(kind) + 1))
            at = match.end()
        self._tokens.append(("end", "the end", end + 1))
        self._at = 0
        self._depth = 0

    def parse(self) -> _Predicate:
        predicate = self._any()
        kind, value, column = self._tokens[self._at]
        if kind != "end":
            raise WebhookFilterError(f"{value!r} follows a complete filter", column)
        return predicate

    def _take(self, *signs: str) -> str | None:
        kind, value, _ = self._tokens[self._at]
        if value in signs and kind in ("sign", "word"):
            self._at += 1
            return value
        return None

    def _expect(self, sign: str) -> None:
        if self._take(sign) is None:
            _, value, column = self._tokens[self._at]
            raise WebhookFilterError(f"{sign!r} is missing before {value!r}", column)

    def _deeper(self) -> None:
        self._depth += 1
        if self._depth > MAX_FILTER_DEPTH:
            raise WebhookFilterError(
                f"nested deeper than {MAX_FILTER_DEPTH}", self._tokens[self._at][2]
            )

    def _any(self) -> _Predicate:
        parts = [self._all()]
        while self._take("||"):
            parts.append(self._all())
        return _joined(parts, settles=True)

    def _all(self) -> _Predicate:
        parts = [self._one()]
        while self._take("&&"):
            parts.append(self._one())
        return _joined(parts, settles=False)

    def _one(self) -> _Predicate:
        if self._take("!"):
            self._deeper()
            inner = self._one()
            self._depth -= 1
            return lambda data: None if (answer := inner(data)) is None else not answer
        if self._take("("):
            self._deeper()
            inner = self._any()
            self._depth -= 1
            self._expect(")")
            return inner
        left = self._operand()
        sign = self._take("==", "!=", "<", "<=", ">", ">=", "in")
        if sign is None:
            return lambda data: value if isinstance(value := left(data), bool) else None
        right = self._operand()
        return lambda data: _compare(left(data), sign, right(data))

    def _operand(self) -> _Operand:
        kind, value, column = self._tokens[self._at]
        if self._take("["):
            self._deeper()
            items = [self._operand()]
            while self._take(","):
                items.append(self._operand())
            self._depth -= 1
            self._expect("]")
            return lambda data: [item(data) for item in items]
        if kind in ("end", "sign") or value == "in":
            raise WebhookFilterError(f"{value!r} stands where a value belongs", column)
        self._at += 1
        if kind == "text":
            return _constant(value[1:-1])
        if kind == "number":
            return _constant(float(value) if re.search(r"[.eE]", value) else int(value))
        if value in _CONSTANTS:
            return _constant(_CONSTANTS[value])
        if value in SEVERITY_LEVELS:
            return _constant(_Level(SEVERITY_LEVELS.index(value)))
        names = value.split(".")
        return lambda data: _read(data, names)


def _constant(value: Any) -> _Operand:
    return lambda _: value


def _joined(parts: list[_Predicate], *, settles: bool) -> _Predicate:
    """`||` when `settles` is True, `&&` when it is False. One such answer decides."""
    if len(parts) == 1:
        return parts[0]

    def answer(data: Mapping[str, Any]) -> bool | None:
        answers = [part(data) for part in parts]
        if settles in answers:
            return settles
        return None if None in answers else not settles

    return answer


def _read(data: Mapping[str, Any], names: list[str]) -> Any:
    value: Any = data
    for name in names:
        if not isinstance(value, Mapping) or name not in value:
            return _MISSING
        value = value[name]
    return value


def _rank(value: Any) -> int | None:
    """The severity rank of a level, a severity record, or a plain word."""
    if isinstance(value, _Level):
        return value.rank
    if isinstance(value, Mapping):
        value = value.get("level")
    if isinstance(value, str) and value.lower() in SEVERITY_LEVELS:
        return SEVERITY_LEVELS.index(value.lower())
    return None


def _kind(value: Any) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    return "text" if isinstance(value, str) else None


def _compare(left: Any, sign: str, right: Any) -> bool | None:
    if left is _MISSING or right is _MISSING:
        return None
    if sign == "in":
        if not isinstance(right, list):
            return None
        answers = [_compare(left, "==", item) for item in right]
        if True in answers:
            return True
        return None if None in answers else False
    if isinstance(left, _Level) or isinstance(right, _Level):
        left, right = _rank(left), _rank(right)
        if left is None or right is None:
            return None
    kinds = {_kind(left), _kind(right)}
    if None in kinds:
        return None
    if sign in ("==", "!="):
        # Null compares with any kind, so `field == null` asks one question.
        if len(kinds) > 1 and "null" not in kinds:
            return None
        return (left == right) is (sign == "==")
    if len(kinds) > 1 or not kinds <= {"number", "text"}:
        return None
    return _ORDERS[sign](left, right)


__all__ = [
    "MAX_FILTER_DEPTH",
    "MAX_FILTER_LENGTH",
    "SEVERITY_LEVELS",
    "WebhookFilter",
    "WebhookFilterError",
]
