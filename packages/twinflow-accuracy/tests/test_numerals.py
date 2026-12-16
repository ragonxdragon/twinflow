"""Numeral extraction across every format section 5.3.2(f) lists.

Each test names the wrong extractor it rules out. An extractor that is too eager
reads `2026-12-16` as three quantities or `WP-P2-07` as the number 7, and the
grounding checker then refuses honest answers. One that is too lax misses
`$1.2 million` or `12k`, and the checker then passes a fabricated number it never
saw. Both failures are silent from the outside, so both are pinned here.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from twinflow.accuracy.numerals import NumeralKind, extract, lookup_unit, segment


def only(text: str):
    numerals = extract(text).numerals
    assert len(numerals) == 1, [n.text for n in numerals]
    return numerals[0]


def values(text: str) -> list[tuple[str, Decimal | None, str | None]]:
    return [
        (n.kind.value, n.value, n.unit.canonical if n.unit else None)
        for n in extract(text).numerals
    ]


# --------------------------------------------------------------------------
# Quantities
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("throughput was 412", Decimal(412)),
        ("throughput was 412.75", Decimal("412.75")),
        ("throughput was 1,234,567", Decimal(1234567)),
        ("throughput was 1,234.5", Decimal("1234.5")),
        ("a ratio of .5 holds", Decimal("0.5")),
        ("the rate was 1.2e3", Decimal("1.2e3")),
        ("the rate was 4.5E-3", Decimal("4.5E-3")),
    ],
)
def test_digit_forms_parse_to_their_exact_decimal(text, value):
    """Rules out float parsing, which turns 412.75 into a binary approximation,
    and a thousands-separator split that reads 1,234,567 as three numbers."""
    numeral = only(text)
    assert numeral.kind is NumeralKind.QUANTITY
    assert numeral.value == value


def test_a_comma_list_is_not_a_thousands_separator():
    """`3, 4` is two numbers; `1,2345` is not a grouped thousand."""
    assert [v for _k, v, _u in values("stations 3, 4 and 5 stalled")] == [3, 4, 5]
    assert [v for _k, v, _u in values("we saw 1,2345 events")] == [1, 2345]


@pytest.mark.parametrize(
    ("text", "value", "signed"),
    [
        ("the delta was -3.2", Decimal("-3.2"), True),
        ("the delta was −3.2", Decimal("-3.2"), True),
        ("the delta was +3.2", Decimal("3.2"), True),
        ("the delta was 3.2", Decimal("3.2"), False),
    ],
)
def test_a_written_sign_is_kept_and_marked(text, value, signed):
    """Rules out an extractor that drops the unicode minus, and one that cannot
    tell a written sign from none, which the checker's sign rule depends on."""
    numeral = only(text)
    assert (numeral.value, numeral.signed) == (value, signed)


def test_a_hyphen_between_numbers_is_a_range_not_a_negative():
    """`12-15` is the range 12 to 15. Reading -15 there would refuse an answer
    that cites a ledger 15 honestly."""
    assert [(v, n) for _k, v, n in values("between 12-15 kg")] == [(12, None), (15, "kg")]
    assert [v for _k, v, _u in values("between 12 to 15")] == [12, 15]


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("fill rate 97.3%", Decimal("97.3"), "%"),
        ("fill rate 97.3 %", Decimal("97.3"), "%"),
        ("fill rate 97.3 percent", Decimal("97.3"), "%"),
        ("fill rate 97.3 per cent", Decimal("97.3"), "%"),
        ("cost $1,234.50", Decimal("1234.50"), "USD"),
        ("cost USD 1,234", Decimal(1234), "USD"),
        ("cost 1,234 EUR", Decimal(1234), "EUR"),
        ("cost €12", Decimal(12), "EUR"),
        ("cost 40 dollars", Decimal(40), "USD"),
        ("cost $1.2 million", Decimal(1200000), "USD"),
        ("we moved 12k", Decimal(12000), None),
        ("we moved 4.5M", Decimal(4500000), None),
        ("dwell 2.5 hours", Decimal("2.5"), "h"),
        ("dwell 5ms", Decimal(5), "ms"),
        ("a 12-hour shift", Decimal(12), "h"),
        ("load 12kg", Decimal(12), "kg"),
        ("motor at 71 °C", Decimal(71), "degC"),
        ("energy 3.4 kWh", Decimal("3.4"), "kWh"),
        ("throughput 120/hour", Decimal(120), None),
    ],
)
def test_units_scales_and_currencies_attach_to_their_number(text, value, unit):
    """Rules out an extractor that reads the value and drops the unit, which
    would compare 2.5 hours with a ledger 2.5 seconds and call it a match."""
    numeral = only(text)
    assert numeral.value == value
    assert (numeral.unit.canonical if numeral.unit else None) == unit


@pytest.mark.parametrize(
    ("text", "value"),
    [("three docks idled", 3), ("Twenty pallets", 20), ("zero faults", 0), ("seven", 7)],
)
def test_spelled_integers_up_to_twenty_are_numerals(text, value):
    """The design lists spelled-out integers up to twenty. Skipping them would
    let "three docks" through without a ledger value behind it."""
    assert only(text).value == value


def test_one_as_a_pronoun_is_not_a_count():
    """`one of the docks` and `no one` name nobody's count; flagging them would
    refuse ordinary prose."""
    assert extract("one of the docks; no one asked; the one that stalled").numerals == ()
    assert only("one dock stalled").value == 1


def test_spelled_ordinals_are_not_extracted():
    """`second` is also a unit of time, and the design lists cardinals only."""
    assert extract("the second shift ran first").numerals == ()


# --------------------------------------------------------------------------
# Things that are not quantity claims
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    ["WP-P2-07", "v0.3.0", "E26", "L1", "SCN-F1", "ST-04", "PCG64", "COVID-19", "x86_64"],
)
def test_a_fused_identifier_is_skipped_with_its_reason(token):
    """Rules out reading `WP-P2-07` as the quantity 7, or `v0.3.0` as 0.3, which
    would make every answer naming a work package or a release ungroundable."""
    extraction = extract(f"see {token} for detail")
    assert extraction.numerals == ()
    assert [(s.text, s.reason) for s in extraction.skipped] == [(token, "identifier_token")]


def test_a_bare_dotted_triple_and_a_url_are_skipped():
    extraction = extract("released as 0.3.0, see https://example.org/v2/runs/42")
    assert extraction.numerals == ()
    assert sorted(s.reason for s in extraction.skipped) == ["dotted_identifier", "url"]


@pytest.mark.parametrize(
    ("text", "noun", "digits"),
    [
        ("station 4 starved", "station", "4"),
        ("Station #4 starved", "station", "4"),
        ("clause 4.2.1 applies", "clause", "4.2.1"),
        ("finding #1187 fired", "finding", "1187"),
        ("see #1187 first", "#", "1187"),
        ("device 0042 drifted", "device", "0042"),
    ],
)
def test_a_number_after_an_identifier_noun_is_an_identifier(text, noun, digits):
    """It says which thing, not how much. The checker admits it only through
    `allow_identifier_match`, so the extractor has to tell it apart."""
    numeral = only(text)
    assert numeral.kind is NumeralKind.IDENTIFIER
    assert (numeral.noun, numeral.text) == (noun, digits)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("on 2026-12-16 the line stopped", NumeralKind.TIMESTAMP),
        ("at 2026-12-16T08:30:00Z the line stopped", NumeralKind.TIMESTAMP),
        ("on 16 December 2026 the line stopped", NumeralKind.TIMESTAMP),
        ("on December 16, 2026 the line stopped", NumeralKind.TIMESTAMP),
        ("in December 2026 the line stopped", NumeralKind.TIMESTAMP),
        ("at 08:30 the line stopped", NumeralKind.TIMESTAMP),
        ("at 8:30 pm the line stopped", NumeralKind.TIMESTAMP),
        ("in 2026 the line stopped", NumeralKind.TIMESTAMP),
        ("at sim tick 7200 the line stopped", NumeralKind.SIM_TIME),
        ("at t=3600 the line stopped", NumeralKind.SIM_TIME),
    ],
)
def test_a_date_or_time_is_one_timestamp_token(text, kind):
    """Rules out reading `2026-12-16` as the quantities 2026, 12, and 16, each of
    which the checker would then demand from the ledger."""
    numeral = only(text)
    assert numeral.kind is kind


def test_a_timestamp_carries_the_interval_its_precision_covers():
    day = only("on 2026-12-16 it stopped").moment
    assert day is not None
    assert (day[0].isoformat(), day[1].isoformat()) == (
        "2026-12-16T00:00:00+00:00",
        "2026-12-16T23:59:59.999999+00:00",
    )
    assert only("at 8:30 pm it stopped").clock.isoformat() == "20:30:00"


def test_an_ordinal_suffix_is_a_rank_and_a_line_start_number_is_a_list_index():
    assert [(k, v) for k, v, _u in values("it ranked 3rd and 21st")] == [
        ("rank", 3),
        ("rank", 21),
    ]
    assert [(k, v) for k, v, _u in values("1. throughput\n2) dwell")] == [
        ("list_index", 1),
        ("list_index", 2),
    ]


# --------------------------------------------------------------------------
# Segmentation
# --------------------------------------------------------------------------


def test_a_decimal_point_and_a_list_marker_do_not_end_a_sentence():
    """A splitter on every period would cut 97.3 in half and would make each
    list marker a sentence of its own, so strip_sentence would leave orphans."""
    text = "Fill was 97.3 percent. Dwell rose.\n1. First item here. Second sentence."
    assert [s.text for s in segment(text)] == [
        "Fill was 97.3 percent.",
        "Dwell rose.",
        "1. First item here.",
        "Second sentence.",
    ]


def test_every_numeral_knows_its_sentence():
    extraction = extract("Fill was 97.3%. Dwell was 4 hours.")
    assert [(n.text, n.sentence) for n in extraction.numerals] == [
        ("97.3%", 0),
        ("4 hours", 1),
    ]


def test_unit_lookup_reads_symbols_exactly_and_words_without_case():
    assert lookup_unit("M") is None
    length = lookup_unit("m")
    hours = lookup_unit("Hours")
    assert length is not None and length.canonical == "m"
    assert hours is not None and hours.canonical == "h"
    assert lookup_unit("1/hour") is None
