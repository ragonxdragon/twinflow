"""The grounding checker (E26f), against the contract in ai-layer.md 5.3.2(f).

Every test names the checker it rules out. The two failure directions are not
symmetric: a checker that refuses an honest answer is a usability defect, and a
checker that passes a fabricated number is the defect this layer exists to
prevent. Both are pinned, but the second kind outnumbers the first here.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from twinflow.accuracy import (
    ALLOWANCE_FLAGS,
    CalendarWindow,
    GroundingChecker,
    GroundingPolicy,
    GroundingRefused,
    GroundingStatus,
    LedgerNumeral,
    SimTickWindow,
    StaticLedger,
    grounding_pass_rate,
)


def ledger(*entries: tuple[str, str | None, str], **kwargs) -> StaticLedger:
    return StaticLedger.of(
        [
            LedgerNumeral(f"r{i}", f"v{i}", Decimal(value), unit)
            for i, (value, unit, _note) in enumerate(entries)
        ],
        **kwargs,
    )


def check(answer: str, book: StaticLedger, policy: GroundingPolicy | None = None, **kw):
    return GroundingChecker(book, policy or GroundingPolicy()).check(answer, **kw)


# --------------------------------------------------------------------------
# The policy is exactly the design table
# --------------------------------------------------------------------------


def test_grounding_allowance_set():
    """Named in section 5.3.2(f). The member set and the defaults are the
    table's, in its order, with no fifth member."""
    assert ALLOWANCE_FLAGS == (
        "allow_question_echo",
        "allow_ordinals",
        "allow_timestamp_match",
        "allow_identifier_match",
    )
    assert dict(GroundingPolicy().allowances()) == {
        "allow_question_echo": True,
        "allow_ordinals": True,
        "allow_timestamp_match": True,
        "allow_identifier_match": False,
    }
    assert set(GroundingPolicy.strict().allowances().values()) == {False}


def test_the_shipped_defaults_match_the_facility_block():
    """Section 6.1's `ai.accuracy.grounding` defaults, so a facility file that
    omits the block gets the documented behavior and not a looser one."""
    policy = GroundingPolicy()
    assert policy.match_rel_tol == Decimal("0.005")
    assert policy.on_violation == "refuse"
    assert policy.enabled is True
    assert policy.policy_version == 1


def test_a_misspelled_allowance_is_a_load_error_not_a_silent_default():
    with pytest.raises(ValidationError):
        GroundingPolicy.model_validate({"allow_identifer_match": True})


def test_the_facility_block_loads_as_written():
    block = {
        "enabled": True,
        "match_rel_tol": 0.005,
        "allow_question_echo": True,
        "allow_ordinals": True,
        "allow_timestamp_match": True,
        "allow_identifier_match": False,
        "on_violation": "refuse",
        "policy_version": 1,
    }
    assert GroundingPolicy.model_validate(block) == GroundingPolicy()


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


def test_a_number_the_ledger_holds_passes_and_is_cited():
    book = ledger(("1234.56", None, ""), ("0.97341", None, ""))
    verdict = check("Throughput was 1,234.6 and fill rate 0.973.", book)
    assert verdict.status is GroundingStatus.PASS
    assert verdict.cited_result_ids == ("r0", "r1")


def test_a_number_the_ledger_does_not_hold_refuses():
    """The whole layer. A checker that passed this would ship a fabrication."""
    verdict = check("Throughput was 1,500.", ledger(("1234.56", None, "")))
    assert verdict.status is GroundingStatus.REFUSE
    assert [n.text for n in verdict.unmatched] == ["1,500"]


def test_the_tolerance_is_relative_to_the_ledger_and_inclusive_at_the_boundary():
    """At exactly match_rel_tol the numeral passes; one unit past it refuses.
    Rules out a strict inequality, a tolerance relative to the answer, and a
    float comparison that lands either side of the boundary by rounding."""
    book = ledger(("1000", None, ""))
    assert check("We moved 1005.", book).passed
    assert check("We moved 995.", book).passed
    assert not check("We moved 1005.001.", book).passed
    assert not check("We moved 994.999.", book).passed


def test_a_ledger_zero_matches_only_zero():
    book = ledger(("0", None, ""))
    assert check("We saw 0 faults.", book).passed
    assert not check("We saw 0.001 faults.", book).passed


def test_a_fabricated_third_significant_digit_refuses():
    """The design's own example of what the default tolerance rejects."""
    assert not check("Throughput was 1,260.", ledger(("1234.56", None, ""))).passed


def test_a_percent_and_a_ratio_are_one_number():
    """Section 7.2 property 3: percent versus ratio never flips PASS to REFUSE."""
    ratio = ledger(("0.97341", None, ""))
    percent = ledger(("97.341", "%", ""))
    for book in (ratio, percent):
        assert check("Fill rate was 97.3%.", book).passed
        assert check("Fill rate was 97.3 percent.", book).passed
    assert check("Fill rate was 0.973.", percent).passed


def test_units_are_compared_through_their_base():
    """Rules out a bare-value comparison: 2.5 seconds is not the ledger's 2.5
    hours, and 2.5 hours is the ledger's 9000 seconds."""
    seconds = ledger(("9000", "s", ""))
    assert check("Dwell was 2.5 hours.", seconds).passed
    assert check("Dwell was 150 minutes.", seconds).passed
    hours = ledger(("2.5", "h", ""))
    assert not check("Dwell was 2.5 seconds.", hours).passed
    assert check("Dwell was 2.5 hours.", hours).passed


def test_incompatible_bases_never_match():
    """12 kg is not 12 meters, and 71 degrees Fahrenheit is not 71 Celsius."""
    assert not check("The load was 12 kg.", ledger(("12", "m", ""))).passed
    assert not check("The motor ran at 71 °F.", ledger(("71", "°C", ""))).passed
    assert not check("It cost $12.", ledger(("12", "EUR", ""))).passed


def test_a_unit_the_producer_did_not_declare_compares_bare():
    """The checker cannot know better than the producer. A ledger value with
    no unit, or a unit this table does not know, compares as a number."""
    assert check("Throughput was 412 units per hour.", ledger(("412", "1/hour", ""))).passed
    assert check("Dwell was 4 hours.", ledger(("4", None, ""))).passed


def test_an_unsigned_numeral_matches_by_magnitude_and_a_signed_one_by_sign():
    """English puts direction in the verb, so "fell by 3.2" cites -3.2. A
    written minus that disagrees with the ledger is a different number."""
    falling = ledger(("-3.2", None, ""))
    assert check("Throughput fell by 3.2.", falling).passed
    assert check("The delta was -3.2.", falling).passed
    assert not check("The delta was -3.2.", ledger(("3.2", None, ""))).passed
    assert not check("The delta was +3.2.", falling).passed


def test_a_spelled_number_and_a_scaled_number_must_be_grounded_too():
    """Rules out an extractor-shaped hole: "three docks" or "$1.2 million"
    passing because the checker only looked at digits."""
    assert not check("Three docks idled.", ledger(("4", None, ""))).passed
    assert check("Three docks idled.", ledger(("3", None, ""))).passed
    assert check("It cost $1.2 million.", ledger(("1200000", "USD", ""))).passed
    assert not check("It cost $1.3 million.", ledger(("1200000", "USD", ""))).passed


def test_both_ends_of_a_range_are_checked():
    book = ledger(("12", None, ""), ("15", None, ""))
    assert check("Queue length ran 12 to 15.", book).passed
    assert not check("Queue length ran 12 to 18.", book).passed


def test_a_failed_result_absent_from_the_ledger_cannot_be_cited():
    """Section 3.1: a failed tool contributes nothing. With an empty ledger
    every quantity refuses, whatever the answer claims."""
    verdict = check("Throughput was 412.", StaticLedger())
    assert verdict.status is GroundingStatus.REFUSE


# --------------------------------------------------------------------------
# What is not a claim
# --------------------------------------------------------------------------


def test_names_are_not_numbers_and_the_checker_says_what_it_skipped():
    """`WP-P2-07` and `v0.3.0` name things. Treating them as quantities would
    refuse every answer that mentions a release, under any policy."""
    verdict = check(
        "Released in v0.3.0 under WP-P2-07, see https://example.org/run/42.",
        StaticLedger(),
        GroundingPolicy.strict(),
    )
    assert verdict.passed
    assert [s.reason for s in verdict.skipped] == ["identifier_token", "identifier_token", "url"]


def test_an_answer_with_no_numerals_passes():
    """Open question 12: the layer's scope is numbers. A causal claim with no
    numeral passes, and that gap is recorded in the design, not hidden here."""
    assert check("The bottleneck moved downstream.", StaticLedger()).passed


# --------------------------------------------------------------------------
# The four allowances, each behind its own flag
# --------------------------------------------------------------------------


def test_question_echo_admits_a_verbatim_numeral_from_the_question():
    question = "What was dwell over the last 24 hours?"
    answer = "Over the last 24 hours dwell was 2.5 hours."
    book = ledger(("2.5", "h", ""))
    verdict = check(answer, book, question=question)
    assert verdict.passed
    assert verdict.allowance_hits["allow_question_echo"] == 1
    off = GroundingPolicy(allow_question_echo=False)
    assert not check(answer, book, off, question=question).passed


def test_question_echo_is_verbatim_not_a_license_for_any_number_in_the_question():
    """Echoing 24 does not admit 25. Rules out an echo test by value proximity."""
    question = "What was dwell over the last 24 hours?"
    assert not check("Over the last 25 hours it held.", StaticLedger(), question=question).passed


def test_a_list_index_passes_behind_allow_ordinals_and_a_rank_does_not():
    """A list index numbers an item. A rank (`3rd-busiest`) states a quantity
    and must come from the ledger, which the design's table distinguishes."""
    answer = "1. Dock A\n2. Dock B"
    assert check(answer, StaticLedger()).passed
    assert not check(answer, StaticLedger(), GroundingPolicy(allow_ordinals=False)).passed
    assert not check("Dock C ranked 3rd.", StaticLedger()).passed
    assert check("Dock C ranked 3rd.", ledger(("3", None, ""))).passed


def test_a_timestamp_passes_only_inside_a_window_a_result_covers():
    windows = (
        CalendarWindow("r0", datetime(2026, 12, 16, 6, 0), datetime(2026, 12, 16, 14, 0)),
        SimTickWindow("r1", 0, 3_600),
    )
    book = StaticLedger.of(windows=windows)
    assert check("On 2026-12-16 at 08:30 the line stopped.", book).passed
    assert not check("On 2026-12-17 the line stopped.", book).passed
    assert not check("At 15:30 the line stopped.", book).passed
    assert check("At sim tick 1200 the line stopped.", book).passed
    assert not check("At sim tick 3600 the line stopped.", book).passed
    off = GroundingPolicy(allow_timestamp_match=False)
    assert not check("On 2026-12-16 the line stopped.", book, off).passed


def test_a_timestamp_with_no_window_refuses_under_every_policy():
    """A date is not a free pass. The design admits a timestamp inside a
    result's window, and a ledger that declares none admits none."""
    assert not check("On 2026-12-16 the line stopped.", StaticLedger()).passed


def test_an_identifier_passes_only_behind_its_flag_and_only_if_logged():
    """Off by default in the design. When on, `station 4` must match a string a
    result carried, not merely any value 4."""
    logged = StaticLedger.of(identifiers=[("r0", "station-4")])
    answer = "Station 4 starved."
    assert not check(answer, logged).passed
    on = GroundingPolicy(allow_identifier_match=True)
    verdict = check(answer, logged, on)
    assert verdict.passed and verdict.allowance_hits["allow_identifier_match"] == 1
    assert not check("Station 5 starved.", logged, on).passed
    assert not check(answer, ledger(("4", None, "")), on).passed


def test_an_id_no_result_carried_is_refused_when_names_are_held_to_the_ledger():
    """A model asked which pallets were open wrote ids that no result held,
    and every numeral beside them matched. With `require_logged_names` each id
    must be written in a string a result carried."""
    book = StaticLedger.of(
        [LedgerNumeral("r0000-ab12", "total", Decimal(2))],
        identifiers=[("r0000-ab12", "plt-0007"), ("r0000-ab12", "Held at putaway-01 since hour-3")],
    )
    names = GroundingPolicy(require_logged_names=True)

    invented = "2 pallets were open: plt-0007 and plt-0008."
    assert check(invented, book).passed
    verdict = check(invented, book, names)
    assert not verdict.passed
    assert [name.text for name in verdict.unlogged_names] == ["plt-0008"]
    assert verdict.unmatched == () and verdict.refused_sentences == (0,)

    for logged in (
        "2 pallets were open, and plt-0007 is the older.",
        "PLT-0007 sat at putaway-01 from hour-3.",
        "The ids are in [r0000-ab12] and in the listing [r0000-ab12.unit_ids].",
    ):
        assert check(logged, book, names).passed, logged
    assert not check("The ids are in [r0000-ab13].", book, names).passed


def test_an_id_the_question_writes_is_an_echo_and_not_an_invention():
    book = ledger(("0.375", "ratio", ""))
    names = GroundingPolicy(require_logged_names=True)
    answer = "The utilization of putaway-01 was 0.375."
    question = "What was the utilization of station putaway-01?"

    assert check(answer, book, names, question=question).passed
    assert not check(answer, book, names).passed
    strict = GroundingPolicy.strict().model_copy(update={"require_logged_names": True})
    assert not check(answer, book, strict, question=question).passed


def test_holding_names_is_a_requirement_and_not_a_fifth_allowance():
    names = GroundingPolicy(require_logged_names=True)
    assert tuple(names.allowances()) == ALLOWANCE_FLAGS
    assert GroundingPolicy().require_logged_names is False
    # A name with no digit, a dotted number, and a URL are set aside under any policy.
    assert check("sku-a led. See 0.3.0 at https://example.org/a1.", ledger(), names).passed


def test_an_echo_of_the_question_passes_only_beside_something_a_result_holds():
    """A model asked which pallets were open read an empty list and wrote the
    arrival rate from the question as their count. Its one figure was an echo,
    so the default policy admitted it. With `echo_needs_a_result` an echo is
    admitted only in an answer that also states a number or an id a result
    holds."""
    book = StaticLedger.of(
        [LedgerNumeral("r0000-ab12", "total", Decimal(0))],
        identifiers=[("r0000-ab12", "plt-0007")],
    )
    rests = GroundingPolicy(echo_needs_a_result=True)
    question = "At 20 pallets an hour, which pallets were open when the shift ended?"

    copied = "20 pallets were open when the shift ended."
    assert check(copied, book, question=question).passed
    verdict = check(copied, book, rests, question=question)
    assert not verdict.passed
    assert [numeral.text for numeral in verdict.unmatched] == ["20"]
    assert verdict.allowance_hits["allow_question_echo"] == 0

    for grounded in (
        "At 20 pallets an hour, 0 pallets were open.",
        "At 20 pallets an hour, plt-0007 was open.",
        "No pallet was open when the shift ended.",
    ):
        assert check(grounded, book, rests, question=question).passed, grounded


def test_an_id_from_the_question_or_a_result_id_is_nothing_a_result_holds():
    book = StaticLedger.of(
        [LedgerNumeral("r0000-ab12", "total", Decimal(0))],
        identifiers=[("r0000-ab12", "plt-0007")],
    )
    rests = GroundingPolicy(echo_needs_a_result=True)
    question = "At 20 pallets an hour, what was open at putaway-01?"

    for copied in ("20 pallets sat at putaway-01.", "20 pallets were open [r0000-ab12]."):
        assert check(copied, book, question=question).passed, copied
        assert not check(copied, book, rests, question=question).passed, copied


def test_narrowing_the_echo_is_a_requirement_and_not_a_fifth_allowance():
    rests = GroundingPolicy(echo_needs_a_result=True)
    assert tuple(rests.allowances()) == ALLOWANCE_FLAGS
    assert GroundingPolicy().echo_needs_a_result is False
    # The other allowances stand alone: a list index needs nothing beside it.
    assert check("1. Dock A", ledger(), rests).passed


def test_a_sentence_with_an_unlogged_id_is_the_one_refused_or_stripped():
    book = StaticLedger.of(
        [LedgerNumeral("r0", "total", Decimal(1))], identifiers=[("r0", "plt-0007")]
    )
    answer = "1 pallet was open. It is plt-0007. The next is plt-0008."
    names = GroundingPolicy(require_logged_names=True)
    with pytest.raises(GroundingRefused, match="'plt-0008'"):
        GroundingChecker(book, names).enforce(answer)
    strip = GroundingChecker(book, names.model_copy(update={"on_violation": "strip_sentence"}))
    assert strip.enforce(answer) == "1 pallet was open. It is plt-0007."
    note = GroundingChecker(book, names.model_copy(update={"on_violation": "annotate"}))
    assert note.enforce(answer).endswith("The next is plt-0008. [ungrounded: plt-0008]")


def test_strict_turns_every_allowance_off():
    book = StaticLedger.of(windows=[SimTickWindow("r0", 0, 10)], identifiers=[("r0", "station 4")])
    strict = GroundingPolicy.strict()
    for answer in ("1. Dock A", "At sim tick 3 it stopped.", "Station 4 starved."):
        assert not check(answer, book, strict).passed, answer
    assert not check("In 24 hours.", book, strict, question="in 24 hours?").passed


# --------------------------------------------------------------------------
# Enforcement and the rate
# --------------------------------------------------------------------------


def test_refuse_raises_and_names_the_unmatched_numerals():
    checker = GroundingChecker(ledger(("412", None, "")))
    with pytest.raises(GroundingRefused, match="'500'") as raised:
        checker.enforce("Throughput was 412. Dwell was 500.")
    assert raised.value.verdict.refused_sentences == (1,)


def test_strip_sentence_and_annotate_touch_only_the_refused_sentence():
    book = ledger(("412", None, ""))
    answer = "Throughput was 412. Dwell was 500. The line ran."
    strip = GroundingChecker(book, GroundingPolicy(on_violation="strip_sentence"))
    assert strip.enforce(answer) == "Throughput was 412.  The line ran."
    note = GroundingChecker(book, GroundingPolicy(on_violation="annotate"))
    assert note.enforce(answer) == (
        "Throughput was 412. Dwell was 500. [ungrounded: 500] The line ran."
    )


def test_a_grounded_answer_ships_unchanged():
    checker = GroundingChecker(ledger(("412", None, "")))
    assert checker.enforce("Throughput was 412.") == "Throughput was 412."


def test_the_pass_rate_is_none_over_no_verdicts_and_exact_otherwise():
    """None rather than 0 or 1: a rate over nothing is not a measurement, and
    the README marker it feeds is filled only from a recorded run."""
    assert grounding_pass_rate([]) is None
    book = ledger(("412", None, ""))
    verdicts = [check("It was 412.", book), check("It was 500.", book), check("Ok.", book)]
    assert grounding_pass_rate(verdicts) == pytest.approx(2 / 3)
    rate = grounding_pass_rate(verdicts)
    assert rate is not None
    assert rate.denominator == 3
