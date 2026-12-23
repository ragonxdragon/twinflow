"""Detectors: find private text in a string and say what class it is.

Each detector is a regular expression plus, where the class has one, the check
that rules out a lookalike: Luhn for a payment card, ISO 13616 mod 97 for an
IBAN, the SSA's never-issued ranges for a US social security number. A string
of digits that fails the check is not reported, so a sixteen-digit sim tick or
an order id is not a card.

The detectors are deliberately conservative about people. A name with no label
around it is not something a regular expression can find without flagging every
capitalized pair of words, so a name is found when a label introduces it
("Operator Dana Whitfield", "Name: ...", "Dear ...") and otherwise only when the
caller declares it (`Boundary.declare`). A directory of employee names is the
usual declaration.

Spans are returned in text order with overlaps resolved: a longer span beats a
shorter one that starts inside it, so a card number is not also reported as a
phone number.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum


class DataClass(StrEnum):
    """What kind of private text a span is. The placeholder carries the name."""

    EMAIL = "EMAIL"
    PHONE = "PHONE"
    CARD = "CARD"
    SSN = "SSN"
    IBAN = "IBAN"
    CREDENTIAL = "CREDENTIAL"
    PERSON = "PERSON"
    ADDRESS = "ADDRESS"
    DATE_OF_BIRTH = "DATE_OF_BIRTH"
    SECRET = "SECRET"


@dataclass(frozen=True, slots=True)
class Detection:
    """One detection: where it is, what it is, and which detector found it."""

    start: int
    end: int
    cls: DataClass
    detector: str

    def text(self, source: str) -> str:
        return source[self.start : self.end]


@dataclass(frozen=True, slots=True)
class Detector:
    """A named pattern. `group` picks the private part of a labeled match, so
    "password: hunter22" reports "hunter22" and leaves the label in place."""

    name: str
    cls: DataClass
    pattern: re.Pattern[str]
    group: int = 0
    accept: Callable[[str], bool] | None = None

    def find(self, text: str) -> Iterable[Detection]:
        for m in self.pattern.finditer(text):
            start, end = m.span(self.group)
            if start < 0 or end <= start:
                continue
            if self.accept is not None and not self.accept(text[start:end]):
                continue
            yield Detection(start, end, self.cls, self.name)


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def luhn_valid(value: str) -> bool:
    """ISO/IEC 7812-1 Annex B. True for a 13 to 19 digit string whose check
    digit matches, and False for a run of one repeated digit."""
    digits = _digits(value)
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def card_valid(value: str) -> bool:
    """Luhn, and a first digit in 2 to 6, the major industry identifiers card
    networks issue under (ISO/IEC 7812-1). A run of digits that starts with 0,
    1, 7, 8, or 9 is an ISBN, a timestamp, or a fraction, not a card.

    The pattern that feeds this takes a card the way people write one: 15 or
    16 digits unbroken, groups of four, or the 4-6-5 Amex grouping. An
    unbroken run of 17 to 19 digits is far more often a 64-bit integer, which
    passes Luhn one time in ten, than a card."""
    digits = _digits(value)
    return bool(digits) and digits[0] in "23456" and luhn_valid(digits)


def secret_like(value: str) -> bool:
    """Whether the text after a label such as `password:` is a value rather
    than a word or a line of code. A value carries a digit; a word does not,
    and code carries brackets or quotes."""
    if any(ch in value for ch in "()[]{}`$"):
        return False
    return any(ch.isdigit() for ch in value)


#: Capitalized words that follow a label without naming a person.
_NOT_NAMES = frozenset(
    (  # noqa: SIM905 - a word list reads as words
        "Team Group Department Desk Dock Station Line Service Services Support Office Center "
        "Centre "  # spell-ok Centre a UK site label the detector has to skip
        "Portal Manager Admin Dashboard Update Install Setup Run Build Test Check Rust "
        "Python Safety Receiving Putaway Shipping Operations Ops Quality"
    ).split()
)


def name_like(value: str) -> bool:
    return not any(part in _NOT_NAMES for part in re.split(r"[ '-]", value))


def iban_valid(value: str) -> bool:
    """ISO 13616: move the first four characters to the end, map letters to
    10 to 35, and the number is 1 modulo 97."""
    compact = value.replace(" ", "").upper()
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    try:
        number = "".join(str(int(ch, 36)) for ch in rearranged)
    except ValueError:
        return False
    return int(number) % 97 == 1


def ssn_valid(value: str) -> bool:
    """The SSA never issues area 000, 666, or 900 to 999, group 00, or
    serial 0000. A number in any of those ranges is a placeholder, not an SSN."""
    digits = _digits(value)
    if len(digits) != 9:
        return False
    area, group, serial = digits[:3], digits[3:5], digits[5:]
    return area not in {"000", "666"} and area[0] != "9" and group != "00" and serial != "0000"


_NAME = r"[A-Z][a-z]+(?:[ '-][A-Z][a-z]+){1,2}"
_HONORIFIC = r"(?:Mr|Mrs|Ms|Mx|Dr)"
_ROLE = (
    r"(?:Name:|[Cc]ustomer|[Cc]ontact|[Ee]mployee|[Oo]perator|[Tt]echnician|[Pp]atient"
    r"|[Ss]hift [Ll]ead|[Ss]upervisor|[Dd]river|[Rr]equester|[Aa]ssignee|[Cc]ardholder)"
)

DEFAULT_DETECTORS: tuple[Detector, ...] = (
    Detector(
        "pem_private_key",
        DataClass.CREDENTIAL,
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"),
    ),
    Detector("aws_access_key", DataClass.CREDENTIAL, re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    Detector(
        "github_token",
        DataClass.CREDENTIAL,
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{60,255})\b"),
    ),
    Detector("slack_token", DataClass.CREDENTIAL, re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    Detector(
        "provider_api_key",
        DataClass.CREDENTIAL,
        re.compile(
            r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,})"
        ),
    ),
    Detector(
        "jwt",
        DataClass.CREDENTIAL,
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    Detector(
        "bearer_token",
        DataClass.CREDENTIAL,
        re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/-]{16,}=*)"),
        group=1,
    ),
    Detector(
        "labeled_secret",
        DataClass.SECRET,
        re.compile(
            r"(?i)\b(?:password|passwd|passcode|pwd|pin|secret|api[_ -]?key|access[_ -]?key"
            r"|client[_ -]?secret|token|door code|gate code)\b\s*(?:is|[:=])\s*[\"']?"
            r"([^\s\"',;<>]{3,}[^\s\"',;<>.!?:)])"
        ),
        group=1,
        accept=secret_like,
    ),
    Detector(
        "email",
        DataClass.EMAIL,
        re.compile(
            r"(?<![\w.+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
            r"\.[A-Za-z]{2,24}(?![\w-])"
        ),
    ),
    Detector(
        "iban",
        DataClass.IBAN,
        re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b"),
        accept=iban_valid,
    ),
    Detector(
        "card",
        DataClass.CARD,
        re.compile(
            r"(?<![\w.,-])(?:\d{15,16}|\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,3})?"
            r"|\d{4}[ -]\d{6}[ -]\d{5})(?![\w-]|[.,]\d)"
        ),
        accept=card_valid,
    ),
    Detector(
        "ssn",
        DataClass.SSN,
        re.compile(r"(?<![\d-])\d{3}[- ]\d{2}[- ]\d{4}(?![\d-])"),
        accept=ssn_valid,
    ),
    Detector(
        "ssn_labeled",
        DataClass.SSN,
        re.compile(r"(?i)\b(?:ssn|social security(?: number)?)\D{0,6}(\d{9})\b"),
        group=1,
        accept=ssn_valid,
    ),
    Detector(
        "phone_nanp",
        DataClass.PHONE,
        re.compile(
            r"(?<![\w+])(?:\+?1[ .-]?)?(?:\([2-9]\d{2}\)\s?|[2-9]\d{2}[ .-])\d{3}[ .-]\d{4}(?!\d)"
        ),
    ),
    Detector(
        "phone_intl", DataClass.PHONE, re.compile(r"(?<![\w+])\+[2-9](?:[ .-]?\d){7,13}(?!\d)")
    ),
    Detector(
        "date_of_birth",
        DataClass.DATE_OF_BIRTH,
        re.compile(
            r"(?i)\b(?:dob|d\.o\.b\.|date of birth|born(?: on)?)\s*[:=]?\s*"
            r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})"
        ),
        group=1,
    ),
    Detector(
        "street_address",
        DataClass.ADDRESS,
        re.compile(
            r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd"
            r"|Lane|Ln|Drive|Dr|Way|Court|Ct|Place|Pl|Terrace|Circle|Cir|Parkway|Pkwy)\b\.?"
            r"(?:,?\s+(?:Apt|Suite|Unit|#)\s*[\w-]+)?"
        ),
    ),
    Detector(
        "person_labeled",
        DataClass.PERSON,
        re.compile(rf"\b{_ROLE}\s*(?:[:=]|is)?\s+({_NAME})\b"),
        group=1,
        accept=name_like,
    ),
    Detector(
        "person_honorific",
        DataClass.PERSON,
        re.compile(
            rf"\b(?:Dear\s+)?(?:{_HONORIFIC}\.?\s+|Dear\s+)(?!{_HONORIFIC}\b)"
            rf"([A-Z][a-z]+(?:[ '-][A-Z][a-z]+){{0,2}})\b"
        ),
        group=1,
        accept=name_like,
    ),
)


def detect(text: str, detectors: Sequence[Detector] = DEFAULT_DETECTORS) -> tuple[Detection, ...]:
    """Every private span in `text`, in order, with overlaps resolved.

    Longer spans win; at equal length the earlier detector in the sequence wins,
    which is why credentials are listed first.
    """
    found: list[tuple[int, int, Detection]] = []
    for rank, detector in enumerate(detectors):
        for span in detector.find(text):
            found.append((rank, span.start, span))
    found.sort(key=lambda item: (-(item[2].end - item[2].start), item[0], item[1]))
    taken: list[Detection] = []
    for _, _, span in found:
        if all(span.end <= t.start or span.start >= t.end for t in taken):
            taken.append(span)
    return tuple(sorted(taken, key=lambda s: s.start))
