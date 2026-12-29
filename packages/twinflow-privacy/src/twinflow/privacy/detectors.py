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

Detection reads two views of the text. The first folds letters borrowed from
another script onto the Latin letter they look like, one character for one, so
a Cyrillic "a" in a key does not hide it. The second joins text split by a plus
sign, so `"sk_live_" + "abc"` is read as one key. Offsets always point into the
text that was passed in.

Spans are returned in text order with overlaps resolved: a longer span beats a
shorter one that starts inside it, so a card number is not also reported as a
phone number.
"""

from __future__ import annotations

import ipaddress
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
    NATIONAL_ID = "NATIONAL_ID"
    IP_ADDRESS = "IP_ADDRESS"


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


#: A value that opens like code: a variable, a bracket, a call, or an index.
_CODE = re.compile(r"[$({\[`]|[A-Za-z_][\w.]*[(\[]|https?://")

#: What people write where a secret would go. "your-api-key-here" is not a key.
_STAND_IN = re.compile(
    r"(?i)(?:your|the)[ _-]|x{3,}|redacted|placeholder"
    r"|(?:none|null|true|false|str|string|required|optional|password|secret|token)$"
)


def _is_value(value: str) -> bool:
    if not any(ch.isalnum() for ch in value):
        return False
    return not (_CODE.match(value) or _STAND_IN.match(value))


def secret_like(value: str) -> bool:
    """Whether the text after a label such as `password:` is a value rather
    than a word or a line of code. A value carries a digit, or a symbol no word
    has, or at least four words joined by hyphens or underscores the way a
    passphrase is. "required" and "case-sensitive" are none of those."""
    if not _is_value(value):
        return False
    if any(ch.isdigit() for ch in value):
        return True
    return any(ch in "!@#%^&*~" for ch in value) or len(re.findall(r"\w[_-](?=\w)", value)) >= 3


def password_like(value: str) -> bool:
    """The looser test for `password=...` and `"password": "..."`, where the
    punctuation already says a value follows. An attribute or a variable named
    after the password is code."""
    return _is_value(value) and not re.fullmatch(r"(?i)[a-z_]\w*\.[\w.]+|\w*pass(?:word|wd)", value)


def key_like(value: str) -> bool:
    """For a bare `key` or `session`, which names a dictionary key or a meeting
    far more often than a secret, and for a password with no punctuation after
    the label: letters and digits both."""
    return _is_value(value) and any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def id_like(value: str) -> bool:
    return len(_digits(value)) >= 5


#: Local parts that stand for "an address goes here".
_STAND_IN_LOCAL = frozenset(
    {"user", "username", "name", "you", "yourname", "your.name", "your_name", "someone", "email"}
)


def email_private(value: str) -> bool:
    """False for a stand-in at a domain RFC 2606 reserves for
    documentation, such as user@example.com. A person's name at the same domain
    is still an address. `git@host` is the login every git server shares."""
    local, _, domain = value.rpartition("@")
    if local.lower() == "git":
        return False
    reserved = domain.lower() in {"example.com", "example.net", "example.org"}
    return not (reserved and local.lower() in _STAND_IN_LOCAL)


#: Ranges that name no host: RFC 5737 and RFC 3849 documentation prefixes.
_DOCUMENTATION = tuple(
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)


def ip_private(value: str) -> bool:
    """A parseable address that could name a host. Loopback, the unspecified and
    broadcast addresses, and the documentation ranges name none."""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified or value == "255.255.255.255":
        return False
    if ip.version == 6 and len(value.split(":")[0]) != 4:
        return False  # every routed, private, and link-local prefix is four digits
    return not any(ip.version == net.version and ip in net for net in _DOCUMENTATION)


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
    compact = re.sub(r"[ -]", "", value).upper()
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

#: Not inside a longer word. An underscore may come before, so a key is found in
#: DB_PASSWORD=... and in prefix_sk_live_..., where a word boundary is not.
_START = r"(?<![A-Za-z0-9])"
_ASSIGN = r"\\?[\"']?\s*(?:\bis\b|[:=]>?)\s*\\?[\"']?"
_VALUE = r"([^\s\"',;<>]{3,}[^\s\"',;<>.!?:)\\])"
_LABEL_PREFIX = r"(?:(?:access|refresh|auth|id|csrf|db|user|admin|root|client|master)[_ -]?)?"
_SECRET_LABEL = (
    rf"{_LABEL_PREFIX}(?:password|passwd|passcode|pass[_ -]?phrase|pwd|pin|secret|token)"
    r"|api[_ -]?key|(?:secret[_ -]?)?access[_ -]?key(?:[_ -]?id)?"
    r"|(?:client|private|secret|signing|encryption)[_ -]?(?:secret|key)"
    r"|session[_ -]?(?:id|key|token)|otp|(?:door|gate|access|verification) code"
)

DEFAULT_DETECTORS: tuple[Detector, ...] = (
    Detector(
        "pem_private_key",
        DataClass.CREDENTIAL,
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
        ),
    ),
    Detector(
        "aws_access_key",
        DataClass.CREDENTIAL,
        re.compile(rf"{_START}(?:AKIA|ASIA)[A-Z0-9]{{16}}\b"),
    ),
    Detector(
        "github_token",
        DataClass.CREDENTIAL,
        re.compile(
            rf"{_START}(?:gh[pousr]_[A-Za-z0-9]{{36,255}}|github_pat_[A-Za-z0-9_]{{60,255}})\b"
        ),
    ),
    Detector(
        "slack_token",
        DataClass.CREDENTIAL,
        re.compile(rf"{_START}xox[baprs]-[A-Za-z0-9-]{{10,}}\b"),
    ),
    Detector(
        "provider_api_key",
        DataClass.CREDENTIAL,
        re.compile(
            rf"{_START}(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{{20,}}"
            r"|(?:[A-Za-z0-9]{1,16}_)?[sprw]k_(?:live|test)_[A-Za-z0-9_]{3,}"
            r"|AIza[A-Za-z0-9_-]{35}|glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{36}"
            r"|hf_[A-Za-z0-9]{30,}|whsec_[A-Za-z0-9]{16,})"
        ),
    ),
    Detector(
        "jwt",
        DataClass.CREDENTIAL,
        re.compile(
            rf"{_START}eyJ[A-Za-z0-9_-]{{8,}}\.(?:eyJ[A-Za-z0-9_-]{{4,}}(?:\.[A-Za-z0-9_-]*)?"
            r"|[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
        ),
    ),
    Detector(
        "bearer_token",
        DataClass.CREDENTIAL,
        re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/-]{16,}=*)"),
        group=1,
    ),
    Detector(
        "authorization_header",
        DataClass.CREDENTIAL,
        re.compile(
            r"(?i)\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+([^\s\"',;<>]{6,})"
        ),
        group=1,
        accept=_is_value,
    ),
    Detector(
        "url_password",
        DataClass.CREDENTIAL,
        re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{0,64}:([^\s/@]{1,128})@"),
        group=1,
        accept=_is_value,
    ),
    Detector(
        "labeled_secret",
        DataClass.SECRET,
        re.compile(rf"(?i){_START}(?:{_SECRET_LABEL}){_ASSIGN}{_VALUE}"),
        group=1,
        accept=secret_like,
    ),
    Detector(
        "assigned_password",
        DataClass.SECRET,
        re.compile(
            rf"(?i){_START}(?:password|passwd|pass[_-]?phrase|pwd)(?:=|\\?[\"']?\s*[:=]\s*(?=\\?[\"']))"
            rf"\\?[\"']?{_VALUE}"
        ),
        group=1,
        accept=password_like,
    ),
    Detector(
        "spoken_password",
        DataClass.SECRET,
        re.compile(
            r"(?i)\bpass(?:word|code|phrase)(?:\s+(?:for|to|of)\s+(?:the\s+)?[^\s:=]{1,40})?"
            rf"\s+(?:is\s+|[:=]\s*)?[\"']?{_VALUE}"
        ),
        group=1,
        accept=key_like,
    ),
    Detector(
        "card_security_code",
        DataClass.SECRET,
        re.compile(r"(?i)\b(?:cvv2?|cvc2?)\b\D{0,4}(\d{3,4})\b"),
        group=1,
    ),
    Detector(
        "assigned_key",
        DataClass.SECRET,
        re.compile(
            r"(?i)(?<![\w.-])(?:key|session)[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_+-]{16,})(?![\w./])"
        ),
        group=1,
        accept=key_like,
    ),
    Detector(
        "email",
        DataClass.EMAIL,
        re.compile(r"(?<![\w.+-])[\w.%+-]{1,64}@[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,24}(?![\w-])"),
        accept=email_private,
    ),
    Detector(
        "email_spelled_out",
        DataClass.EMAIL,
        re.compile(
            r"(?i)(?<![\w.+-])[\w.%+-]{1,64}(?: dot [\w-]{1,64}){0,3}"
            r"(?:\s?[\[({<]\s?(?:at|@)\s?[\])}>]\s?[\w-]+(?:\s?[\[({<]\s?(?:dot|\.)\s?[\])}>]\s?[\w-]+|\.[\w-]+)+"
            r"| at [\w-]+(?: dot [\w-]+)+)"
        ),
    ),
    Detector(
        "iban",
        DataClass.IBAN,
        re.compile(r"(?i)\b[A-Z]{2}\d{2}(?:[ -]?[A-Z0-9]{4}){2,7}(?:[ -]?[A-Z0-9]{1,4})?\b"),
        accept=iban_valid,
    ),
    Detector(
        "card",
        DataClass.CARD,
        re.compile(
            r"(?<![\w.,-])(?:\d{15,16}|\d{4}(?:[ ._-]{1,2}\d{4}){2,3}(?:[ -]\d{1,3})?"
            r"|\d{4}[ .-]\d{6}[ .-]\d{5}|\d(?:[ .-]\d){12,18})(?![\w-]|[.,]\d)"
        ),
        accept=card_valid,
    ),
    Detector(
        "card_labeled",
        DataClass.CARD,
        re.compile(
            r"(?i)\b(?:card|pan|visa|mastercard|amex)\b(?:\s*(?:number|no\.?|#))?\s*(?:is|[:=])?\s*"
            r"(\d(?:[ ._-]?\d){12,18})(?!\d)"
        ),
        group=1,
        accept=card_valid,
    ),
    Detector(
        "ssn",
        DataClass.SSN,
        re.compile(r"(?<![\d.-])\d{3}[- .]\d{2}[- .]\d{4}(?![\d-]|\.\d)"),
        accept=ssn_valid,
    ),
    Detector(
        "ssn_labeled",
        DataClass.SSN,
        re.compile(r"(?i)\b(?:ssn|social security(?: number)?)\D{0,6}(\d(?:[ .-]?\d){8})(?!\d)"),
        group=1,
        accept=ssn_valid,
    ),
    Detector(
        "national_id_labeled",
        DataClass.NATIONAL_ID,
        re.compile(
            r"(?i)\b(?:passport|national (?:id|identity|insurance)|nino|itin|tax id"
            r"|driver'?s? licen[cs]e)\b(?:\s+(?:card|number|no\.?|#))*\s*(?:is|[:=#])?\s*"
            r"([A-Z]{0,3} ?\d[A-Z0-9]*(?:[ -]\d[A-Z0-9]*){0,4}(?: [A-D]\b)?)"
        ),
        group=1,
        accept=id_like,
    ),
    Detector(
        "uk_national_insurance",
        DataClass.NATIONAL_ID,
        re.compile(r"\b[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z] \d{2} \d{2} \d{2} [A-D]\b"),
    ),
    Detector(
        "phone_nanp",
        DataClass.PHONE,
        re.compile(
            r"(?<![\w+])(?:\+?1[ .-]?)?(?:\([2-9]\d{2}\)\s?|[2-9]\d{2}[ .-])\d{3}[ .-]\d{4}(?!\d)"
        ),
    ),
    Detector(
        "phone_intl",
        DataClass.PHONE,
        re.compile(r"(?<![\w+])\+(?:1(?:[ .()-]{0,2}\d){10}|[2-9](?:[ .()-]{0,2}\d){7,13})(?!\d)"),
    ),
    Detector(
        "phone_labeled",
        DataClass.PHONE,
        re.compile(
            r"(?i)\b(?:phone|tel|telephone|mobile|cell|fax|whatsapp|sms|call(?:back)?)\b\.?"
            r"(?:\s*(?:number|no\.?|#))?\s*(?:is|at|to|[:=])?\s*"
            r"(\+?\(?\d(?:[ .()/-]{0,2}\d){8,13})(?!\d)"
        ),
        group=1,
    ),
    Detector(
        "date_of_birth",
        DataClass.DATE_OF_BIRTH,
        re.compile(
            r"(?i)\b(?:dob|d\.o\.b\.|date of birth|birth ?date|born(?: on)?)[\"']?"
            r"\s*(?:is|[:=])?\s*[\"']?"
            r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}"
            r"|\d{1,2} [a-z]{3,9} \d{4}|[a-z]{3,9} \d{1,2},? \d{4})"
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


_VERSION_WORD = (
    r"\b(?:version|semver|ver|release|build|firmware|rev|revision|tag|section|clause|chapter|oid)\b"
)

#: IP addresses. Not in the defaults, because in an operations tool an address is
#: usually the subject of the question. Pass `DEFAULT_DETECTORS +
#: NETWORK_DETECTORS` where an address identifies a person or a private host.
NETWORK_DETECTORS: tuple[Detector, ...] = (
    Detector(
        "ipv4",
        DataClass.IP_ADDRESS,
        # The first branch eats a dotted version so the second cannot see it.
        re.compile(
            rf"(?i){_VERSION_WORD}[\s:=#]*v?\d+(?:\.\d+)+"
            r"|(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?!\w|\.\d)"
        ),
        group=1,
        accept=ip_private,
    ),
    Detector(
        "ipv6",
        DataClass.IP_ADDRESS,
        re.compile(
            r"(?<![\w:.])((?:[0-9A-Fa-f]{0,4}:){2,7}(?:[0-9A-Fa-f]{1,4}|(?:\d{1,3}\.){3}\d{1,3})?)(?![\w:])"
        ),
        group=1,
        accept=ip_private,
    ),
)

#: Letters of other scripts drawn like a Latin one, and dashes drawn like a
#: hyphen. NFKC leaves these alone because they are different letters.
_LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u04bb\u0501\u051b\u0261"
    "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0425\u0406\u0408\u0405"
    "\u03bf\u03b1\u03bd\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1"
    "\u03a4\u03a5\u03a7\u2010\u2011\u2012\u2013\u2014\u2212",
    "aeopcyxijshdqgABEKMHOPCTXIJSoavABEZHIKMNOPTYX------",
)

_PLUS = re.compile(r"(?<=[\w.@\"'-])[ \t]*\+[ \t]*[\"']?(?=[\w.@-])")


def _joined(text: str) -> tuple[str, list[int]] | None:
    """`text` with every plus-sign join taken out, and where each kept
    character came from. None when there is no join."""
    kept: list[int] = []
    cursor = 0
    for m in _PLUS.finditer(text):
        start = m.start() - (text[m.start() - 1] in "\"'")
        kept.extend(range(cursor, start))
        cursor = m.end()
    if not cursor:
        return None
    kept.extend(range(cursor, len(text)))
    return "".join(text[i] for i in kept), kept


def detect(text: str, detectors: Sequence[Detector] = DEFAULT_DETECTORS) -> tuple[Detection, ...]:
    """Every private span in `text`, in order, with overlaps resolved.

    Longer spans win; at equal length the earlier detector in the sequence wins,
    which is why credentials are listed first.
    """
    folded = text.translate(_LOOKALIKES)
    joined = _joined(folded)
    found: list[tuple[int, int, Detection]] = []
    for rank, detector in enumerate(detectors):
        for span in detector.find(folded):
            found.append((rank, span.start, span))
        if joined is not None:
            view, where = joined
            for hit in detector.find(view):
                start, end = where[hit.start], where[hit.end - 1] + 1
                if end - start > hit.end - hit.start:  # it crosses a join
                    found.append((rank, start, Detection(start, end, hit.cls, hit.detector)))
    found.sort(key=lambda item: (-(item[2].end - item[2].start), item[0], item[1]))
    taken: list[Detection] = []
    for _, _, span in found:
        if all(span.end <= t.start or span.start >= t.end for t in taken):
            taken.append(span)
    return tuple(sorted(taken, key=lambda s: s.start))
