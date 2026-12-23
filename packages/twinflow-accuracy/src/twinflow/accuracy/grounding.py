"""The grounding checker (E26f): a number with no logged result does not ship.

docs/design/ai-layer.md section 5.3.2(f) is the contract, and section 7.2 holds
the four properties it has to survive. The answer composer is told to cite, and
the instruction is not the control. This is the control: segment the answer
into sentences, extract every numeral, and match each against the values the
ledger recorded from successful executions. A numeral that matches nothing fails
the answer under the default policy.

Matching
--------
A numeral matches a ledger value when their units are compatible and their
values agree within `match_rel_tol`, measured relative to the ledger value:

    |answer - ledger| <= match_rel_tol * |ledger|

Inclusive at the boundary, computed in Decimal so the boundary is exact. The
ledger is the reference because it is the truth the answer is checked against;
a tolerance relative to the answer would let a larger fabricated number buy
itself a wider window. A ledger value of zero matches only zero.

The default tolerance of 0.005 admits honest rounding, `97.3%` for a ledger
0.97341, and refuses a fabricated third digit. It is the only rounding rule in
the design and nothing here adds a second one: a precision-aware rule ("4%
matches anything that rounds to 4%") would admit 4.49% as 4%, which is a
relative error of eleven percent and exactly the number this layer refuses.

Units are compared through their base. `2.5 hours` against a ledger 9000 with
unit `s` is the same quantity; `2.5 seconds` against the same entry is not, even
though a bare comparison of 2.5 with 2.5 would pass. A percent is a ratio, so
`97.3%` matches a ledger 0.973 and a ledger 97.3 declared in percent. When
either side declares no unit the values are compared bare, because the checker
cannot know better than the producer did.

Sign. An unsigned numeral matches by magnitude, because English carries
direction in the verb: "throughput fell by 3.2" cites a ledger delta of -3.2
honestly. A numeral written with an explicit sign must match the signed value,
so "-3.2" against a ledger +3.2 fails.

The four allowances, and no fifth
---------------------------------
An unmatched numeral may pass only through one of the four flags the design
table names: a verbatim echo of a numeral from the question, a list index, a
timestamp inside a window a result covers, and an identifier matching a string
a result carried. `GroundingPolicy.allowances()` returns exactly those four,
and every allowance that fires is counted in `GroundingVerdict.allowance_hits`.

Names
-----
A token that is a name rather than a number (`WP-P2-07`, `v0.3.0`, a URL) is not
a numeral and is listed in `GroundingVerdict.skipped` with its reason, so a
reviewer can see what the checker set aside. Under the default policy that is
all that happens to it.

`require_logged_names` holds the names that are ids to the ledger as well. An id
is a token that fuses letters with digits, such as `plt-0159` or `hour-4`. With
the flag on, each one must be written in a string a result carried, be the id of
a logged result, or, under `allow_question_echo`, be written in the question. An
id that is none of those is listed in `GroundingVerdict.unlogged_names` and the
answer is refused. The flag is not an allowance: it admits nothing, and it is
off by default because a caller's ledger has to carry identifiers for it to pass
anything. A model that was asked which pallets were open wrote twenty ids no
result held, and every numeral beside them matched.

An echo beside nothing
----------------------
`echo_needs_a_result` narrows the question echo. With the flag on, a numeral the
question wrote is admitted only in an answer that also states a number that
matched the ledger or an id a result carried. An id the question wrote and the
id of a result are neither. An answer whose every figure is copied from the
question rests on no result, and the echo in it is refused. The flag is not an
allowance and is off by default. A model that read an empty list of open pallets
wrote the arrival rate from the question as their count, and the echo allowance
admitted it.

What is never checked
---------------------
A name with no digit in it, a dotted number such as `0.3.0`, and a URL are set
aside under any policy.
Open question 12 of the design records the wider gap: a sentence with no numeral
and a false causal claim passes, because the layer's stated scope is numeric
grounding.

The checker is a pure function of (answer text, ledger, policy). It holds no
model, reads no clock, and installs with pydantic alone.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.accuracy.ledger import (
    CalendarWindow,
    IdentifierLedger,
    LedgerLike,
    LedgerNumeral,
    ResultId,
    SimTickWindow,
    WindowedLedger,
)
from twinflow.accuracy.numerals import (
    Extraction,
    Numeral,
    NumeralKind,
    Skipped,
    extract,
    identifier_tokens,
    lookup_unit,
)

#: The flag set, in the order of the design table. `test_grounding_allowance_set`
#: holds this tuple against the table, so prose and config cannot drift apart.
ALLOWANCE_FLAGS = (
    "allow_question_echo",
    "allow_ordinals",
    "allow_timestamp_match",
    "allow_identifier_match",
)

#: A window longer than this covers every time of day, so the day-by-day walk
#: in `_clock_in_window` stops instead of iterating a year.
_ONE_DAY = timedelta(days=1)


class GroundingPolicy(BaseModel):
    """The `ai.accuracy.grounding` block of facility.yaml, validated.

    Unknown keys are refused, so a misspelled allowance is a load error rather
    than an allowance silently left at its default.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    match_rel_tol: Decimal = Field(default=Decimal("0.005"), gt=0, lt=Decimal("0.1"))
    allow_question_echo: bool = True
    allow_ordinals: bool = True
    allow_timestamp_match: bool = True
    allow_identifier_match: bool = False
    #: Hold each id the answer writes to a string a result carried. Not an
    #: allowance: it admits nothing, so `allowances()` does not list it.
    require_logged_names: bool = False
    #: Admit an echo of the question only in an answer that also states a
    #: number or an id a result holds. Not an allowance: it narrows one.
    echo_needs_a_result: bool = False
    on_violation: Literal["refuse", "strip_sentence", "annotate"] = "refuse"
    policy_version: int = Field(default=1, ge=1)

    @classmethod
    def strict(cls, *, match_rel_tol: Decimal | str = Decimal("0.005")) -> GroundingPolicy:
        """Every allowance off. The policy the load-bearing property runs against."""
        return cls(
            match_rel_tol=Decimal(str(match_rel_tol)),
            allow_question_echo=False,
            allow_ordinals=False,
            allow_timestamp_match=False,
            allow_identifier_match=False,
        )

    def allowances(self) -> Mapping[str, bool]:
        """The enumerated flag set, in the design table's order."""
        return {flag: bool(getattr(self, flag)) for flag in ALLOWANCE_FLAGS}


class GroundingStatus(StrEnum):
    PASS = "pass"
    REFUSE = "refuse"


@dataclass(frozen=True, slots=True)
class CheckedNumeral:
    """One numeral and what decided it: a ledger match, an allowance, or neither."""

    numeral: Numeral
    matched: tuple[ResultId, ...]
    allowance: str | None

    @property
    def grounded(self) -> bool:
        return bool(self.matched) or self.allowance is not None


@dataclass(frozen=True, slots=True)
class UnloggedName:
    """An id the answer writes that no result carried, and the sentence it is in."""

    text: str
    start: int
    end: int
    sentence: int


@dataclass(frozen=True, slots=True)
class GroundingVerdict:
    """The result of one check: PASS or REFUSE, and the evidence either way.

    `cited_result_ids` is the set of ledger entries the answer's numerals
    matched, sorted, which is what `Answer.result_ids` should carry.
    `unlogged_names` is empty unless the policy holds names to the ledger.
    """

    status: GroundingStatus
    checked: tuple[CheckedNumeral, ...]
    skipped: tuple[Skipped, ...]
    allowance_hits: Mapping[str, int]
    policy_version: int
    unlogged_names: tuple[UnloggedName, ...] = ()

    @property
    def passed(self) -> bool:
        return self.status is GroundingStatus.PASS

    @property
    def unmatched(self) -> tuple[Numeral, ...]:
        return tuple(c.numeral for c in self.checked if not c.grounded)

    @property
    def refused_sentences(self) -> tuple[int, ...]:
        refused = {n.sentence for n in self.unmatched}
        return tuple(sorted(refused | {name.sentence for name in self.unlogged_names}))

    @property
    def cited_result_ids(self) -> tuple[ResultId, ...]:
        return tuple(sorted({rid for c in self.checked for rid in c.matched}))


class GroundingRefused(Exception):
    """An answer carried a numeral the ledger does not support."""

    def __init__(self, verdict: GroundingVerdict) -> None:
        self.verdict = verdict
        texts = [n.text for n in verdict.unmatched]
        texts += [name.text for name in verdict.unlogged_names]
        listed = ", ".join(repr(text) for text in texts)
        super().__init__(
            f"the answer states {listed}, which match no logged result under grounding "
            f"policy version {verdict.policy_version}"
        )


class GroundingChecker:
    """Match every numeral in an answer against a ledger, under one policy."""

    def __init__(self, ledger: LedgerLike, policy: GroundingPolicy | None = None) -> None:
        self._ledger = ledger
        self._policy = policy or GroundingPolicy()

    @property
    def policy(self) -> GroundingPolicy:
        return self._policy

    def check(self, answer: str, *, question: str | None = None) -> GroundingVerdict:
        """PASS when every numeral is matched or admitted by an enabled allowance.

        `question` is the text the answer responds to. It is read only for the
        question-echo allowance, so passing it under a policy with that flag off
        changes nothing.
        """
        policy = self._policy
        ledger = tuple(self._ledger.numerals())
        extraction = extract(answer)
        echoes = _echo_texts(question) if question and policy.allow_question_echo else frozenset()
        matches = [
            _ledger_matches(numeral, ledger, policy.match_rel_tol)
            for numeral in extraction.numerals
        ]
        names_a_result, unlogged = self._names(extraction, question)
        if policy.echo_needs_a_result and not names_a_result and not any(matches):
            echoes = frozenset()

        hits = dict.fromkeys(ALLOWANCE_FLAGS, 0)
        checked: list[CheckedNumeral] = []
        for numeral, matched in zip(extraction.numerals, matches, strict=True):
            allowance = None if matched else self._allowance(numeral, echoes)
            if allowance is not None:
                hits[allowance] += 1
            checked.append(CheckedNumeral(numeral, matched, allowance))

        if not policy.require_logged_names:
            unlogged = ()
        grounded = all(c.grounded for c in checked) and not unlogged
        return GroundingVerdict(
            status=GroundingStatus.PASS if grounded else GroundingStatus.REFUSE,
            checked=tuple(checked),
            skipped=extraction.skipped,
            allowance_hits=hits,
            policy_version=policy.policy_version,
            unlogged_names=unlogged,
        )

    def _names(
        self, extraction: Extraction, question: str | None
    ) -> tuple[bool, tuple[UnloggedName, ...]]:
        """Whether the answer writes an id a result carried, and each id it
        writes that no logged string, no logged result id, and no echo of the
        question accounts for."""
        carried: set[str] = set()
        result_ids = {str(n.result_id).lower() for n in self._ledger.numerals()}
        if isinstance(self._ledger, IdentifierLedger):
            for rid, text in self._ledger.identifiers():
                result_ids.add(str(rid).lower())
                carried.add(text.strip().lower())
                carried.update(identifier_tokens(text))
        asked: frozenset[str] = frozenset()
        if question and self._policy.allow_question_echo:
            asked = identifier_tokens(question)
        names_a_result = False
        found: list[UnloggedName] = []
        for token in extraction.skipped:
            if token.reason != "identifier_token":
                continue
            name = token.text.lower()
            if name in carried:
                names_a_result = True
                continue
            if name in asked or name in result_ids:
                continue
            if any(name.startswith(f"{rid}.") for rid in result_ids):
                continue
            sentence = next(
                (s.index for s in extraction.sentences if s.start <= token.start < s.end), 0
            )
            found.append(UnloggedName(token.text, token.start, token.end, sentence))
        return names_a_result, tuple(found)

    def enforce(self, answer: str, *, question: str | None = None) -> str:
        """Apply `on_violation` to a checked answer and return what may ship.

        `refuse`, the default and the only mode the release profile accepts,
        raises `GroundingRefused`. `strip_sentence` and `annotate` exist for
        interactive debugging and return a modified text.
        """
        if not self._policy.enabled:
            return answer
        verdict = self.check(answer, question=question)
        if verdict.passed:
            return answer
        if self._policy.on_violation == "refuse":
            raise GroundingRefused(verdict)
        sentences = extract(answer).sentences
        refused = set(verdict.refused_sentences)
        pieces: list[str] = []
        cursor = 0
        for sentence in sentences:
            pieces.append(answer[cursor : sentence.start])
            if sentence.index in refused:
                if self._policy.on_violation == "annotate":
                    stated = [n.text for n in verdict.unmatched if n.sentence == sentence.index]
                    stated += [
                        name.text
                        for name in verdict.unlogged_names
                        if name.sentence == sentence.index
                    ]
                    texts = ", ".join(stated)
                    pieces.append(f"{sentence.text} [ungrounded: {texts}]")
            else:
                pieces.append(sentence.text)
            cursor = sentence.end
        pieces.append(answer[cursor:])
        return "".join(pieces).strip()

    def _allowance(self, numeral: Numeral, echoes: frozenset[str]) -> str | None:
        """The one allowance that admits an unmatched numeral, or None."""
        policy = self._policy
        if policy.allow_question_echo and _normalized(numeral.text) in echoes:
            return "allow_question_echo"
        if policy.allow_ordinals and numeral.kind is NumeralKind.LIST_INDEX:
            return "allow_ordinals"
        if (
            policy.allow_timestamp_match
            and numeral.kind in (NumeralKind.TIMESTAMP, NumeralKind.SIM_TIME)
            and isinstance(self._ledger, WindowedLedger)
            and _inside_a_window(numeral, self._ledger.windows())
        ):
            return "allow_timestamp_match"
        if (
            policy.allow_identifier_match
            and numeral.kind is NumeralKind.IDENTIFIER
            and isinstance(self._ledger, IdentifierLedger)
            and _identifier_logged(numeral, self._ledger.identifiers())
        ):
            return "allow_identifier_match"
        return None


def grounding_pass_rate(verdicts: Iterable[GroundingVerdict]) -> Fraction | None:
    """Passed verdicts over all verdicts, or None when there were none.

    None rather than zero or one: a rate over no checks is not a measurement,
    and the README marker it feeds is filled only from a recorded run.
    """
    outcomes = [v.passed for v in verdicts]
    if not outcomes:
        return None
    return Fraction(sum(outcomes), len(outcomes))


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------

#: A candidate is a value and the base unit it is expressed in. A base of None
#: is a bare number, which compares against any base. `_RAW` is a bare number
#: that only compares against another bare number.
_RAW = "<raw>"


#: The kinds that state a quantity. A list index, a timestamp, a sim time, and an
#: identifier say which or when, not how much, so a ledger value that happens to
#: equal one is a coincidence rather than a citation. They pass only through
#: their allowance.
_QUANTITY_KINDS = (NumeralKind.QUANTITY, NumeralKind.RANK)


def _numeral_candidates(numeral: Numeral) -> list[tuple[Decimal, str | None]]:
    if numeral.value is None or numeral.kind not in _QUANTITY_KINDS:
        return []
    if numeral.unit is None:
        return [(numeral.value, None)]
    return [(numeral.value * numeral.unit.factor, numeral.unit.base), (numeral.value, _RAW)]


def _ledger_candidates(entry: LedgerNumeral) -> list[tuple[Decimal, str | None]]:
    unit = lookup_unit(entry.unit)
    if unit is not None:
        return [(entry.value * unit.factor, unit.base)]
    if entry.magnitude_class == "ratio":
        return [(entry.value, "ratio")]
    return [(entry.value, None)]


def _compatible(answer_base: str | None, ledger_base: str | None) -> bool:
    if answer_base == _RAW:
        return ledger_base is None
    return answer_base is None or ledger_base is None or answer_base == ledger_base


def _close(answer: Decimal, ledger: Decimal, tol: Decimal, *, signed: bool) -> bool:
    if not signed:
        answer, ledger = abs(answer), abs(ledger)
    if ledger == 0:
        return answer == 0
    return abs(answer - ledger) <= tol * abs(ledger)


def _ledger_matches(
    numeral: Numeral, ledger: Sequence[LedgerNumeral], tol: Decimal
) -> tuple[ResultId, ...]:
    """Every result id holding a value this numeral matches, sorted."""
    candidates = _numeral_candidates(numeral)
    if not candidates:
        return ()
    found: set[ResultId] = set()
    for entry in ledger:
        for value, base in _ledger_candidates(entry):
            if any(
                _compatible(a_base, base) and _close(a_value, value, tol, signed=numeral.signed)
                for a_value, a_base in candidates
            ):
                found.add(entry.result_id)
                break
    return tuple(sorted(found))


# --------------------------------------------------------------------------
# Allowances
# --------------------------------------------------------------------------


def _normalized(text: str) -> str:
    return "".join(text.split()).lower()


def _echo_texts(question: str) -> frozenset[str]:
    """The numerals of the question, as written. Echo means verbatim."""
    return frozenset(_normalized(n.text) for n in extract(question).numerals)


def _inside_a_window(numeral: Numeral, windows: Iterable[object]) -> bool:
    for window in windows:
        if (
            numeral.kind is NumeralKind.SIM_TIME
            and isinstance(window, SimTickWindow)
            and numeral.value is not None
            and window.covers(int(numeral.value))
        ):
            return True
        if numeral.kind is NumeralKind.TIMESTAMP and isinstance(window, CalendarWindow):
            start, end = _utc(window.start), _utc(window.end)
            if numeral.moment is not None:
                low, high = numeral.moment
                if low <= end and high >= start:
                    return True
            elif numeral.clock is not None and _clock_in_window(numeral, start, end):
                return True
    return False


def _clock_in_window(numeral: Numeral, start: datetime, end: datetime) -> bool:
    """A bare time of day is inside a window when any day the window spans puts
    that time inside it."""
    assert numeral.clock is not None
    if end - start >= _ONE_DAY:
        return True
    day = start.date()
    while day <= end.date():
        moment = datetime.combine(day, numeral.clock, tzinfo=UTC)
        if start <= moment <= end:
            return True
        day += _ONE_DAY
    return False


def _identifier_logged(numeral: Numeral, identifiers: Iterable[tuple[ResultId, str]]) -> bool:
    """A noun-and-number reference matches a logged identifier string.

    `station 4` matches a logged `4`, `station 4`, `station-4`, or `STATION_4`.
    It does not match `ST-04` or `4a`: the identifier allowance admits a string
    a result carried, not one that looks like it.
    """
    digits = numeral.text
    noun = numeral.noun or ""
    wanted = {digits.lower()}
    if noun and noun != "#":
        for sep in ("", " ", "-", "_"):
            wanted.add(f"{noun}{sep}{digits}".lower())
    return any(text.strip().lower() in wanted for _rid, text in identifiers)


def _utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
