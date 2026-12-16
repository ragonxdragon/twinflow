"""Section 7.2 properties 1 to 4 of docs/design/ai-layer.md, under Hypothesis.

Each property is stated at the strength the design states it, including the
qualifiers it calls load-bearing: property 1 holds under the strict policy only,
and property 4 needs ledger values separated by more than twice the tolerance.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from twinflow.accuracy import (
    ALLOWANCE_FLAGS,
    GroundingChecker,
    GroundingPolicy,
    LedgerNumeral,
    NumeralKind,
    SimTickWindow,
    StaticLedger,
)

pytestmark = pytest.mark.property

TOL = Decimal("0.005")

values = st.decimals(
    min_value=Decimal("0.01"), max_value=Decimal("100000"), places=2, allow_nan=False
)
ledgers = st.lists(values, min_size=0, max_size=6).map(
    lambda vs: StaticLedger.of(
        [LedgerNumeral(f"r{i}", f"v{i}", v) for i, v in enumerate(vs)],
        windows=[SimTickWindow("w", 0, 100)],
        identifiers=[("r0", "station 4")],
    )
)

#: Prose fragments around numbers, including the shapes the allowances admit,
#: so the generator reaches every branch of the checker.
fragments = st.one_of(
    values.map(lambda v: f"it was {v}."),
    values.map(lambda v: f"it was {v:,}."),
    values.map(lambda v: f"rate {v}%."),
    st.integers(1, 20).map(lambda n: f"\n{n}. item"),
    st.integers(0, 200).map(lambda n: f"at sim tick {n} it stopped."),
    st.sampled_from(["Station 4 starved.", "Released as v0.3.0.", "Three docks.", "No number."]),
)
answers = st.lists(fragments, min_size=1, max_size=5).map(" ".join)
policies = st.builds(
    GroundingPolicy,
    allow_question_echo=st.booleans(),
    allow_ordinals=st.booleans(),
    allow_timestamp_match=st.booleans(),
    allow_identifier_match=st.booleans(),
)


@settings(max_examples=300, deadline=None)
@given(answer=answers, book=ledgers)
def test_prop_grounding_refuses_every_unlogged_numeral(answer, book):
    """Property 1. Under strict, a numeral with no ledger match means REFUSE.
    No counterexample may exist."""
    verdict = GroundingChecker(book, GroundingPolicy.strict()).check(answer, question=answer)
    if any(not c.matched for c in verdict.checked):
        assert not verdict.passed
    assert all(c.allowance is None for c in verdict.checked)


@settings(max_examples=300, deadline=None)
@given(answer=answers, book=ledgers, policy=policies)
def test_prop_grounding_allowances_are_exactly_the_documented_four(answer, book, policy):
    """Property 2. An unmatched numeral that passes was admitted by one enabled
    flag of the four, and the hit is counted under that flag."""
    verdict = GroundingChecker(book, policy).check(answer)
    for checked in verdict.checked:
        if checked.matched:
            assert checked.allowance is None
        elif checked.allowance is not None:
            assert checked.allowance in ALLOWANCE_FLAGS
            assert policy.allowances()[checked.allowance] is True
    assert set(verdict.allowance_hits) == set(ALLOWANCE_FLAGS)
    assert sum(verdict.allowance_hits.values()) == sum(
        1 for c in verdict.checked if c.allowance is not None
    )


@settings(max_examples=300, deadline=None)
@given(value=values, unit=st.sampled_from(["plain", "grouped", "percent", "hours", "rounded"]))
def test_prop_grounding_stable_under_formatting(value, unit):
    """Property 3. Reformatting a matched value never flips PASS to REFUSE:
    thousands separators, percent against ratio, unit word against symbol, and
    rounding inside the tolerance."""
    if unit == "percent":
        book = StaticLedger.of([LedgerNumeral("r0", "v", value / 100)])
        written = f"{value}%"
    elif unit == "hours":
        book = StaticLedger.of([LedgerNumeral("r0", "v", value * 3600, "s")])
        written = f"{value} hours"
    elif unit == "rounded":
        book = StaticLedger.of([LedgerNumeral("r0", "v", value)])
        rounded = value.quantize(Decimal("1")) if value >= 1000 else value
        assume(abs(rounded - value) <= TOL * value)
        written = f"{rounded}"
    else:
        book = StaticLedger.of([LedgerNumeral("r0", "v", value)])
        written = f"{value:,}" if unit == "grouped" else f"{value}"
    assert GroundingChecker(book).check(f"The value was {written}.").passed


def _separated(vs: list[Decimal]) -> bool:
    ordered = sorted(vs)
    return all(b - a > 2 * TOL * b for a, b in zip(ordered, ordered[1:], strict=False))


@settings(max_examples=300, deadline=None)
@given(
    vs=st.lists(st.integers(100, 99999), min_size=1, max_size=5, unique=True),
    pick=st.integers(0, 4),
    digit=st.integers(0, 2),
    delta=st.integers(1, 9),
)
def test_prop_grounding_no_false_pass_on_digit_edit(vs, pick, digit, delta):
    """Property 4. With ledger values separated by more than twice the
    tolerance, editing one significant digit of a cited value beyond tolerance
    flips PASS to REFUSE."""
    ledger_values = [Decimal(v) for v in vs]
    assume(_separated(ledger_values))
    cited = ledger_values[pick % len(ledger_values)]
    text = str(cited)
    position = digit % len(text)
    edited_digit = (int(text[position]) + delta) % 10
    assume(not (position == 0 and edited_digit == 0))
    edited = Decimal(text[:position] + str(edited_digit) + text[position + 1 :])
    assume(abs(edited - cited) > TOL * cited)
    book = StaticLedger.of([LedgerNumeral(f"r{i}", "v", v) for i, v in enumerate(ledger_values)])
    checker = GroundingChecker(book, GroundingPolicy.strict())
    assert checker.check(f"The value was {cited}.").passed
    assume(all(abs(edited - v) > TOL * v for v in ledger_values))
    assert not checker.check(f"The value was {edited}.").passed


@settings(max_examples=200, deadline=None)
@given(value=st.integers(100, 99999), delta=st.integers(1, 9))
def test_prop_grounding_no_false_pass_on_digit_edit_absent_value(value, delta):
    """Property 4's second variant: an edited value absent from the ledger at
    any separation refuses."""
    cited = Decimal(value)
    edited = cited + delta * 10 ** (len(str(value)) - 1)
    book = StaticLedger.of([LedgerNumeral("r0", "v", cited)])
    verdict = GroundingChecker(book, GroundingPolicy.strict()).check(f"It was {edited}.")
    assert not verdict.passed
    assert [n.kind for n in verdict.unmatched] == [NumeralKind.QUANTITY]
