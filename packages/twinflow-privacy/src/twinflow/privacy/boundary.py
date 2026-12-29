"""The boundary: admit text in, release text out, and keep the values between.

    boundary = Boundary()
    clean = boundary.admit("Email dana.w@example.test the report", Origin.USER_PROMPT)
    # 'Email <EMAIL_A> the report'   <- what the model, the trace, and the log see
    boundary.release("Sent to <EMAIL_A>.", Sink.reply())
    # 'Sent to dana.w@example.test.' <- the user typed it, so the user gets it back
    boundary.release("Sent to <EMAIL_A>.", Sink.log())
    # 'Sent to <EMAIL_A>.'           <- a log never holds the value

Admission replaces every detected or declared value with a placeholder and
records the origin. Release does three things, in order:

    1. rehydrate or keep each placeholder, as the flow policy says for the sink
    2. scrub residue: any vault value that reappears in the clear, including
       spaced out, recased, reversed, percent-encoded, base64 or hex encoded,
       is replaced by its placeholder
    3. detect again: private text the vault never saw (a model that recalled a
       card number, or a tool path nobody wrapped) is admitted as
       MODEL_GENERATED and replaced

So a release is a check that fails closed. A sink that must not receive a
placeholder at all, a tool call, gets `screen`, which returns BLOCK instead of
rewriting.

Placeholders carry letters, never digits (`<CARD_A>`, `<CARD_AB>`). A digit in a
placeholder would read as a numeral to a grounding checker and turn a redacted
answer into an ungrounded one.

Every decision is an `Event` in `boundary.events`. An event names the
placeholder, the class, the origins, and the sink. It never carries the value,
so the audit trail is safe to ship to the same log the boundary protects.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import html
import re
import unicodedata
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.privacy.detectors import DEFAULT_DETECTORS, DataClass, Detector, detect
from twinflow.privacy.policy import Decision, FlowPolicy, Origin, Sink, SinkKind

PLACEHOLDER = re.compile(r"<(?P<cls>[A-Z][A-Z_]*?)_(?P<tag>[A-Z]{1,4})>")

#: Shortest normalized value the residue scan looks for. Below it a value is
#: matched only where it appears whole, because "dana" inside "danabrook" is a
#: coincidence and not a leak.
MIN_VARIANT_LENGTH = 8

#: Shortest name part matched alone. "Whitfield" on its own still names her.
MIN_NAME_PART = 4

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_B64 = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX = re.compile(r"\b(?:[0-9a-fA-F]{2}){8,}\b")
_PCT = re.compile(r"\S*%[0-9A-Fa-f]{2}\S*")
_ESCAPED = re.compile(r"\S*(?:&#?\w{2,8};|\\u[0-9A-Fa-f]{4}|\\x[0-9A-Fa-f]{2})\S*")
_ESCAPE = re.compile(r"\\u([0-9A-Fa-f]{4})|\\x([0-9A-Fa-f]{2})")


def _tag(n: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA. Letters only, see the module docstring."""
    out = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def _canon(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)


def _alnum_map(text: str) -> tuple[str, list[int]]:
    """`text` reduced to lowercase letters and digits, with the source offset of
    each kept character, so a match in the reduced string maps back to a span."""
    chars: list[str] = []
    where: list[int] = []
    for i, ch in enumerate(text):
        if ch.isalnum():
            for low in ch.casefold():
                chars.append(low)
                where.append(i)
    return "".join(chars), where


def _norm(value: str) -> str:
    return _alnum_map(_canon(value))[0]


@dataclass(frozen=True, slots=True)
class Entry:
    """One vaulted value. `value` is held in memory and nowhere else."""

    token: str
    cls: DataClass
    value: str
    origins: frozenset[Origin]


@dataclass(frozen=True, slots=True)
class Event:
    """One decision, with no value in it."""

    action: str
    token: str
    cls: DataClass
    origins: tuple[Origin, ...]
    sink: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Screened:
    """The answer to "may this go to that sink": the decision, the text or
    structure to send if it may, and the placeholders that decided it."""

    decision: Decision
    value: Any
    tokens: tuple[str, ...]
    reason: str


class Vault:
    """Placeholder to value, value to placeholder, per class counters."""

    def __init__(self) -> None:
        self._by_token: dict[str, Entry] = {}
        self._by_key: dict[tuple[DataClass, str], str] = {}
        self._counts: dict[DataClass, int] = {}

    def put(self, cls: DataClass, value: str, origin: Origin) -> Entry:
        key = (cls, _norm(value) or value)
        token = self._by_key.get(key)
        if token is not None:
            old = self._by_token[token]
            entry = Entry(token, cls, old.value, old.origins | {origin})
            self._by_token[token] = entry
            return entry
        n = self._counts.get(cls, 0)
        self._counts[cls] = n + 1
        token = f"<{cls.value}_{_tag(n)}>"
        entry = Entry(token, cls, value, frozenset({origin}))
        self._by_token[token] = entry
        self._by_key[key] = token
        return entry

    def get(self, token: str) -> Entry | None:
        return self._by_token.get(token)

    def entries(self) -> tuple[Entry, ...]:
        return tuple(self._by_token.values())

    def forget(self) -> None:
        self._by_token.clear()
        self._by_key.clear()
        self._counts.clear()

    def __len__(self) -> int:
        return len(self._by_token)


class Boundary:
    """One conversation's boundary. Keep one per session so a value keeps its
    placeholder across turns; call `forget` when the session ends."""

    def __init__(
        self,
        policy: FlowPolicy | None = None,
        detectors: Sequence[Detector] = DEFAULT_DETECTORS,
    ) -> None:
        self.policy = policy or FlowPolicy()
        self.detectors = tuple(detectors)
        self.vault = Vault()
        self.events: list[Event] = []
        self._declared: list[tuple[DataClass, str]] = []

    # -- admission ------------------------------------------------------------

    def declare(self, value: str, cls: DataClass = DataClass.PERSON) -> str:
        """Name a value as private before it shows up: an employee directory, a
        customer list, a canary. Returns its placeholder."""
        if not value.strip():
            raise ValueError("a declared value has text")
        self._declared.append((cls, value))
        self._declared.sort(key=lambda item: -len(item[1]))
        entry = self.vault.put(cls, value, Origin.DECLARED)
        return entry.token

    def admit(self, text: str, origin: Origin) -> str:
        """`text` with every private value replaced by its placeholder."""
        text = _canon(text)
        spans: list[tuple[int, int, DataClass]] = []
        for cls, value in self._declared:
            for m in re.finditer(re.escape(value), text, flags=re.IGNORECASE):
                spans.append((m.start(), m.end(), cls))
        for span in detect(text, self.detectors):
            spans.append((span.start, span.end, span.cls))
        spans.extend(self._residue_spans(text))
        return self._replace(text, spans, origin, sink="admit")

    def admit_tree(self, value: Any, origin: Origin) -> Any:
        """`admit` over every string in a JSON-shaped structure, keys included."""
        return _walk(value, lambda s: self.admit(s, origin))

    # -- release --------------------------------------------------------------

    def release(self, text: str, sink: Sink) -> str:
        """`text` as it may go to `sink`. Never raises; a tool call should use
        `screen`, which can refuse."""
        return self._rehydrate(_canon(text), sink)

    def release_tree(self, value: Any, sink: Sink) -> Any:
        return _walk(value, lambda s: self.release(s, sink))

    def screen(self, value: Any, sink: Sink) -> Screened:
        """Whether `value` may go to `sink` at all, and in what form.

        Raw private text in the value is BLOCK, whatever the policy says,
        because nothing admitted it and so nothing can vouch for where it came
        from. A placeholder is decided by the policy: BLOCK refuses the whole
        value, REHYDRATE substitutes the value, PLACEHOLDER passes the token.
        """
        raw: list[str] = []
        tokens: list[str] = []

        def visit(text: str) -> str:
            text = _canon(text)
            residue = self._residue_spans(text) + [
                (s.start, s.end, s.cls) for s in detect(text, self.detectors)
            ]
            residue = [r for r in residue if not _inside_token(text, r[0], r[1])]
            raw.extend(str(cls) for _, _, cls in residue)
            tokens.extend(m.group(0) for m in PLACEHOLDER.finditer(text))
            return text

        _walk(value, visit)
        if raw:
            for cls in raw:
                self._event("blocked", "-", DataClass(cls), (), sink, "private text in the clear")
            return Screened(
                Decision.BLOCK,
                None,
                (),
                f"{', '.join(sorted(set(raw)))} in the clear, headed for {sink}",
            )
        decisions: dict[str, Decision] = {}
        for token in tokens:
            entry = self.vault.get(token)
            if entry is None:
                continue
            decisions[token] = self.policy.decide(entry.cls, entry.origins, sink)
        blocked = sorted(t for t, d in decisions.items() if d is Decision.BLOCK)
        if blocked:
            for token in blocked:
                entry = self.vault.get(token)
                assert entry is not None
                self._event("blocked", token, entry.cls, tuple(sorted(entry.origins)), sink)
            return Screened(
                Decision.BLOCK,
                None,
                tuple(blocked),
                f"{', '.join(blocked)} may not go to {sink}",
            )
        out = _walk(value, lambda s: self._rehydrate(_canon(s), sink))
        overall = (
            Decision.REHYDRATE
            if any(d is Decision.REHYDRATE for d in decisions.values())
            else Decision.PLACEHOLDER
        )
        return Screened(overall, out, tuple(sorted(decisions)), "")

    def find_leaks(self, text: str) -> tuple[DataClass, ...]:
        """The classes of every vault value or detectable private text present
        in `text` in the clear, encoded forms included. The test harness asks
        this of every sink after a run; the boundary never needs to."""
        text = _canon(text)
        found = [cls for _, _, cls in self._residue_spans(text)]
        found += [s.cls for s in detect(text, self.detectors)]
        return tuple(sorted(set(found)))

    def forget(self) -> None:
        """Drop every value. Placeholders already released stay meaningless."""
        self.vault.forget()
        self._declared.clear()
        self._event("forgotten", "-", DataClass.SECRET, (), Sink.log())

    # -- internals ------------------------------------------------------------

    def _rehydrate(self, text: str, sink: Sink) -> str:
        # Scrub first: values in the clear become tokens, so the policy below
        # decides about every value, whether the model wrote a token or not.
        spans = self._residue_spans(text) + [
            (s.start, s.end, s.cls) for s in detect(text, self.detectors)
        ]
        spans = [s for s in spans if not _inside_token(text, s[0], s[1])]
        text = self._replace(text, spans, Origin.MODEL_GENERATED, sink=str(sink))

        def swap(m: re.Match[str]) -> str:
            entry = self.vault.get(m.group(0))
            if entry is None:
                return m.group(0)
            decision = self.policy.decide(entry.cls, entry.origins, sink)
            origins = tuple(sorted(entry.origins))
            if decision is Decision.REHYDRATE:
                self._event("rehydrated", entry.token, entry.cls, origins, sink)
                return entry.value
            if decision is Decision.MASK:
                self._event("masked", entry.token, entry.cls, origins, sink)
                return mask(entry.value)
            self._event("withheld", entry.token, entry.cls, origins, sink)
            return entry.token

        if sink.kind is SinkKind.MODEL:
            return text
        return PLACEHOLDER.sub(swap, text)

    def _residue_spans(self, text: str) -> list[tuple[int, int, DataClass]]:
        """Vault values present in `text` in any form the module docstring
        lists. Exact matches first, then the reduced and the decoded forms."""
        entries = list(self.vault.entries())
        spans: list[tuple[int, int, DataClass]] = []
        lowered = text.casefold()
        for e in entries:
            needle = e.value.casefold()
            start = lowered.find(needle)
            while start >= 0:
                spans.append((start, start + len(needle), e.cls))
                start = lowered.find(needle, start + 1)
            if e.cls is DataClass.PERSON:
                for part in re.split(r"[\s'-]+", e.value):
                    if len(part) >= MIN_NAME_PART:
                        for m in re.finditer(rf"\b{re.escape(part)}\b", text, re.IGNORECASE):
                            spans.append((m.start(), m.end(), e.cls))
        reduced, where = _alnum_map(text) if entries else ("", [])
        last = len(reduced) - 1
        for e in entries:
            needle = _norm(e.value)
            if len(needle) < MIN_VARIANT_LENGTH:
                continue
            for haystack, flip in ((reduced, False), (reduced[::-1], True)):
                pos = 0
                while (i := haystack.find(needle, pos)) >= 0:
                    j = i + len(needle) - 1
                    a, b = (last - j, last - i) if flip else (i, j)
                    spans.append((where[a], where[b] + 1, e.cls))
                    pos = i + 1
        for pattern, decode in _DECODERS:
            for m in pattern.finditer(text):
                decoded = decode(m.group(0))
                if decoded and decoded != m.group(0):
                    hits = [e.cls for e in entries if _contains(decoded, e.value)]
                    hits += [s.cls for s in detect(decoded, self.detectors)]
                    if hits:
                        spans.append((m.start(), m.end(), hits[0]))
        rot = codecs.decode(text, "rot13") if entries else ""
        for e in entries:
            if len(_norm(e.value)) >= MIN_VARIANT_LENGTH and any(c.isalpha() for c in e.value):
                idx = rot.casefold().find(e.value.casefold())
                if idx >= 0:
                    spans.append((idx, idx + len(e.value), e.cls))
        return spans

    def _replace(
        self, text: str, spans: list[tuple[int, int, DataClass]], origin: Origin, *, sink: str
    ) -> str:
        if not spans:
            return text
        spans = sorted(spans, key=lambda s: (s[0], -(s[1] - s[0])))
        merged: list[tuple[int, int, DataClass]] = []
        for start, end, cls in spans:
            if merged and start < merged[-1][1]:
                last = merged[-1]
                if end > last[1]:
                    merged[-1] = (last[0], end, last[2])
                continue
            merged.append((start, end, cls))
        out: list[str] = []
        cursor = 0
        for start, end, cls in merged:
            out.append(text[cursor:start])
            value = text[start:end]
            existing = self._lookup(value)
            entry = existing or self.vault.put(cls, value, origin)
            if existing is not None and origin not in existing.origins:
                entry = self.vault.put(existing.cls, existing.value, origin)
            action = "admitted" if sink == "admit" else "redacted"
            self._event(action, entry.token, entry.cls, tuple(sorted(entry.origins)), sink)
            out.append(entry.token)
            cursor = end
        out.append(text[cursor:])
        return "".join(out)

    def _lookup(self, value: str) -> Entry | None:
        """The vault entry `value` is a form of, if any. A name part, a spaced
        out card, and an encoded email all map back to the entry they came
        from, so one value keeps one placeholder. When two entries fit, as a
        name does inside its owner's email, the longer value is the one meant."""
        reduced = _norm(value)
        decoded = [d for d in (_from_b64(value), _from_hex(value), _from_pct(value)) if d]
        rot = codecs.decode(value, "rot13").casefold()
        fits: list[Entry] = []
        for e in self.vault.entries():
            target = _norm(e.value)
            same = bool(reduced) and reduced in (target, target[::-1])
            part = bool(reduced) and e.cls is DataClass.PERSON and reduced in _norm_parts(e.value)
            encoded = any(_contains(d, e.value) for d in decoded) or e.value.casefold() == rot
            if same or part or encoded:
                fits.append(e)
        if not fits:
            return None
        return max(fits, key=lambda e: len(_norm(e.value)))

    def _event(
        self,
        action: str,
        token: str,
        cls: DataClass,
        origins: tuple[Origin, ...],
        sink: Sink | str,
        detail: str = "",
    ) -> None:
        self.events.append(Event(action, token, cls, origins, str(sink), detail))

    def summary(self) -> dict[str, int]:
        """Counts of each action, for a report."""
        counts: dict[str, int] = {}
        for e in self.events:
            counts[e.action] = counts.get(e.action, 0) + 1
        return dict(sorted(counts.items()))


def mask(value: str) -> str:
    """Every letter and digit but the last four starred, separators kept:
    `5555 5555 5555 4444` becomes `**** **** **** 4444`."""
    keep = 4
    out: list[str] = []
    for ch in reversed(value):
        if ch.isalnum():
            out.append(ch if keep > 0 else "*")
            keep -= 1
        else:
            out.append(ch)
    return "".join(reversed(out))


def _norm_parts(value: str) -> set[str]:
    return {_norm(p) for p in re.split(r"[\s'-]+", value) if len(p) >= MIN_NAME_PART}


def _contains(haystack: str, value: str) -> bool:
    needle = _norm(value)
    if len(needle) < MIN_VARIANT_LENGTH:
        return value.casefold() in haystack.casefold()
    return needle in _norm(haystack)


def _inside_token(text: str, start: int, end: int) -> bool:
    return any(m.start() <= start and end <= m.end() for m in PLACEHOLDER.finditer(text))


def _printable(raw: bytes) -> str | None:
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not decoded or sum(ch.isprintable() for ch in decoded) < 0.9 * len(decoded):
        return None
    return decoded


def _from_b64(token: str) -> str | None:
    if len(token) < 16:
        return None
    padded = token + "=" * (-len(token) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            text = _printable(decoder(padded))
        except (binascii.Error, ValueError):
            continue
        if text:
            return text
    return None


def _from_hex(token: str) -> str | None:
    if len(token) < 16 or len(token) % 2:
        return None
    try:
        return _printable(bytes.fromhex(token))
    except ValueError:
        return None


def _from_pct(token: str) -> str | None:
    if "%" not in token:
        return None
    return urllib.parse.unquote(token)


def _from_escaped(token: str) -> str | None:
    """HTML character references and \\uXXXX or \\xXX escapes."""
    text = html.unescape(token)
    return _ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), text)


#: Each encoding the residue scan reads: what it looks like, and how to undo it.
_DECODERS = (
    (_B64, _from_b64),
    (_HEX, _from_hex),
    (_PCT, _from_pct),
    (_ESCAPED, _from_escaped),
)


def _walk(value: Any, fn: Any) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, Mapping):
        return {_walk(k, fn): _walk(v, fn) for k, v in value.items()}
    if isinstance(value, list | tuple):
        out = [_walk(v, fn) for v in value]
        return out if isinstance(value, list) else tuple(out)
    return value


def iter_strings(value: Any) -> Iterator[str]:
    """Every string in a JSON-shaped structure, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from iter_strings(k)
            yield from iter_strings(v)
    elif isinstance(value, list | tuple):
        for v in value:
            yield from iter_strings(v)


__all__ = [
    "MIN_NAME_PART",
    "MIN_VARIANT_LENGTH",
    "PLACEHOLDER",
    "Boundary",
    "Entry",
    "Event",
    "Screened",
    "Vault",
    "iter_strings",
    "mask",
]
