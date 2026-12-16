"""Tokens and modeled cost per answered question (E45).

Each test names the meter it rules out. The ones that matter most: a meter that
prices an unknown model at some default, which turns a missing row into a
plausible number; a meter that rounds per record, which drifts away from the
sum the section 3.1 invariant asks for; and a unit economic that leaves the
unanswered questions' spend out, which makes a pipeline that abstains a lot
look cheap.
"""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from twinflow.agent.cost import (
    DEFAULT_PRICE_BOOK,
    CostMeter,
    PriceBasis,
    PriceBook,
    PriceBookError,
    PriceEntry,
    PriceUnknown,
    QuestionCost,
    TokenUsage,
    cost_per_answered_question,
)

SOURCE = Path(__file__).resolve().parents[1] / "src" / "twinflow" / "agent" / "cost.py"


def _book(**extra: PriceEntry) -> PriceBook:
    entries = {
        "hosted-a": PriceEntry(
            model_id="hosted-a",
            basis=PriceBasis.VENDOR_TARIFF,
            input_per_mtok=Decimal("3"),
            output_per_mtok=Decimal("15"),
            cached_input_per_mtok=Decimal("0.30"),
            quoted_on=date(2026, 1, 2),
            source_url="https://example.test/prices",
        ),
        "local": PriceEntry(
            model_id="local",
            basis=PriceBasis.LOCAL_INFERENCE,
            input_per_mtok=Decimal(0),
            output_per_mtok=Decimal(0),
        ),
    }
    entries.update(extra)
    return PriceBook(version="test.1", entries=entries)


# -- the shipped price book ---------------------------------------------------------


def test_the_shipped_price_book_loads_and_every_quote_names_its_source(repo_root):
    """Rules out a book that loads but carries a vendor price with no date or
    page, which a reader cannot check and cannot tell is stale."""
    book = PriceBook.load(repo_root / DEFAULT_PRICE_BOOK, as_of=date(2026, 12, 16))
    assert book.version
    for entry in book.entries.values():
        if entry.basis is PriceBasis.VENDOR_TARIFF:
            assert entry.quoted_on is not None
            assert entry.source_url and entry.source_url.startswith("https://")


def test_no_price_is_written_in_the_module():
    """Rules out a hard-coded fallback price. The module may hold the unit
    (per million) and the rounding quantum, and no other numeric literal that
    could be a price."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    literals = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    }
    assert literals <= {0, 1, 1_000_000}
    decimal_strings = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "Decimal"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }
    assert decimal_strings <= {"0.01"}


# -- loading ------------------------------------------------------------------------


def test_a_price_written_as_a_float_is_refused():
    """Rules out reading 0.1 through a float, which is not the quoted price."""
    with pytest.raises(PriceBookError, match="quoted string"):
        PriceBook.from_mapping(
            {
                "version": "v",
                "models": {
                    "m": {"basis": "local_inference", "input_per_mtok": 0.0, "output_per_mtok": "0"}
                },
            }
        )


def test_a_vendor_price_without_a_source_is_refused():
    with pytest.raises(PriceBookError, match="source_url"):
        PriceBook.from_mapping(
            {
                "version": "v",
                "models": {
                    "m": {
                        "basis": "vendor_tariff",
                        "input_per_mtok": "1",
                        "output_per_mtok": "2",
                        "quoted_on": "2026-01-01",
                    }
                },
            }
        )


def test_a_local_entry_with_a_nonzero_price_is_refused():
    """Rules out a local entry used to smuggle in an unsourced price."""
    with pytest.raises(PriceBookError, match="local_inference"):
        PriceEntry(
            model_id="m",
            basis=PriceBasis.LOCAL_INFERENCE,
            input_per_mtok=Decimal("1"),
            output_per_mtok=Decimal(0),
        )


def test_a_negative_price_is_refused():
    with pytest.raises(PriceBookError, match="negative"):
        PriceEntry(
            model_id="m",
            basis=PriceBasis.VENDOR_TARIFF,
            input_per_mtok=Decimal("-1"),
            output_per_mtok=Decimal(0),
            quoted_on=date(2026, 1, 1),
            source_url="https://example.test",
        )


def test_a_quote_dated_after_the_check_day_is_refused():
    """Rules out a quoted_on in the future, which section 6.3 forbids, checked
    against a day passed in rather than a clock read."""
    with pytest.raises(PriceBookError, match="cannot be in the future"):
        _book().check_quotes(as_of=date(2026, 1, 1))
    _book().check_quotes(as_of=date(2026, 1, 2))


def test_an_unknown_key_is_refused():
    """Rules out a typo such as `ouput_per_mtok` loading as a missing price."""
    with pytest.raises(PriceBookError, match="unknown keys"):
        PriceBook.from_mapping(
            {
                "version": "v",
                "models": {
                    "m": {
                        "basis": "local_inference",
                        "input_per_mtok": "0",
                        "output_per_mtok": "0",
                        "ouput_per_mtok": "0",
                    }
                },
            }
        )


def test_load_round_trips_a_file(tmp_path):
    path = tmp_path / "prices.yaml"
    path.write_text(
        'version: "x.1"\n'
        "models:\n"
        "  m:\n"
        "    basis: vendor_tariff\n"
        '    input_per_mtok: "1.25"\n'
        '    output_per_mtok: "5"\n'
        '    quoted_on: "2026-03-04"\n'
        '    source_url: "https://example.test/p"\n',
        encoding="utf-8",
    )
    book = PriceBook.load(path)
    assert book.price("m").input_per_mtok == Decimal("1.25")
    assert book.price("m").quoted_on == date(2026, 3, 4)


# -- pricing ------------------------------------------------------------------------


def test_cost_is_tokens_times_price_per_million_exactly():
    usage = TokenUsage(input_tokens=1_000, output_tokens=200, cached_input_tokens=5_000)
    usd = _book().price("hosted-a").usd(usage)
    # 1000 * 3 + 200 * 15 + 5000 * 0.30 = 3000 + 3000 + 1500 = 7500 per million.
    assert usd == Decimal("0.0075")


def test_an_unknown_model_is_refused_rather_than_priced():
    """Rules out a default price for a model the book does not list."""
    meter = CostMeter(_book(), "q1")
    with pytest.raises(PriceUnknown, match="no entry for 'mystery'"):
        meter.record_model_call("mystery", TokenUsage(input_tokens=1))
    assert meter.records() == ()


def test_an_unpriced_token_class_is_refused_rather_than_borrowed():
    """Rules out pricing a cache write at the input rate because the entry
    quotes no cache write price."""
    meter = CostMeter(_book(), "q1")
    with pytest.raises(PriceUnknown, match="cache_write_per_mtok"):
        meter.record_model_call("hosted-a", TokenUsage(cache_write_input_tokens=10))


def test_zero_tokens_of_an_unpriced_class_cost_nothing():
    """The refusal above is about tokens that were used, not about the field."""
    assert _book().price("hosted-a").usd(TokenUsage()) == 0


def test_a_local_model_counts_tokens_and_costs_zero():
    meter = CostMeter(_book(), "q1")
    record = meter.record_model_call("local", TokenUsage(input_tokens=900, output_tokens=40))
    assert record.usd_modeled == 0
    assert record.input_tokens == 900
    closed = meter.close(answered=True)
    assert closed.usage.total_tokens == 940


def test_usage_rejects_negative_and_non_integer_counts():
    with pytest.raises(ValueError):
        TokenUsage(input_tokens=-1)
    with pytest.raises(TypeError):
        TokenUsage(input_tokens=cast(int, 1.5))
    with pytest.raises(TypeError):
        TokenUsage(output_tokens=True)


# -- the meter ----------------------------------------------------------------------


def test_the_question_total_is_the_exact_sum_of_its_records():
    """Rules out rounding per record. Three calls of a third of a cent each
    round to zero cents apiece and to one cent in sum."""
    meter = CostMeter(_book(), "q1")
    for _ in range(3):
        # 1111 input tokens at 3 per million is 0.003333 dollars.
        meter.record_model_call("hosted-a", TokenUsage(input_tokens=1111))
    meter.record_tool_call("query_metric")
    cost = meter.close(answered=True)
    assert cost.usd_modeled == Decimal("0.009999")
    assert cost.usd_modeled == cost.model_usd + cost.tool_usd
    assert cost.usd_cents() == Decimal("0.01")
    assert cost.model_calls == 3


def test_records_are_numbered_in_arrival_order_and_name_the_book():
    meter = CostMeter(_book(), "q7")
    meter.record_model_call("hosted-a", TokenUsage(input_tokens=1), subsystem="agent")
    meter.record_tool_call("query_metric", usd_modeled=Decimal("0.002"))
    records = meter.records()
    assert [r.seq for r in records] == [0, 1]
    assert {r.price_book_version for r in records} == {"test.1"}
    assert records[1].model_id is None and records[1].tool == "query_metric"
    assert records[0].usd_actual is None


def test_the_record_serializes_dollars_as_strings():
    """Rules out a float in the serialized record, which loses the exact value."""
    meter = CostMeter(_book(), "q1")
    record = meter.record_model_call("hosted-a", TokenUsage(input_tokens=7, output_tokens=3))
    row = record.as_record()
    assert row["usd_modeled"] == str(record.usd_modeled)
    assert row["usd_actual"] is None
    assert row["price_book_version"] == "test.1"
    assert set(row) >= {
        "question_id",
        "subsystem",
        "tool",
        "model_id",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "usd_modeled",
        "usd_actual",
        "price_book_version",
    }


def test_a_closed_meter_refuses_more_records():
    """Rules out a cost added after the total was reported."""
    meter = CostMeter(_book(), "q1")
    meter.close(answered=False)
    with pytest.raises(RuntimeError, match="closed"):
        meter.record_tool_call("query_metric")
    with pytest.raises(RuntimeError, match="already closed"):
        meter.close(answered=True)


def test_a_tool_cost_must_be_an_exact_non_negative_decimal():
    meter = CostMeter(_book(), "q1")
    with pytest.raises(TypeError):
        meter.record_tool_call("t", usd_modeled=cast(Decimal, 0.1))
    with pytest.raises(ValueError):
        meter.record_tool_call("t", usd_modeled=Decimal("-0.01"))


# -- the unit economic --------------------------------------------------------------


def _closed(qid: str, tokens: int, *, answered: bool) -> QuestionCost:
    meter = CostMeter(_book(), qid)
    meter.record_model_call("hosted-a", TokenUsage(input_tokens=tokens))
    return meter.close(answered=answered)


def test_unanswered_spend_counts_toward_the_cost_of_an_answer():
    """Rules out dividing only the answered questions' spend, which makes a
    pipeline that abstains often look cheaper than it is."""
    costs = [
        _closed("a", 1_000_000, answered=True),  # 3 dollars
        _closed("b", 1_000_000, answered=False),  # 3 dollars, no answer
    ]
    assert cost_per_answered_question(costs) == Decimal(6)


def test_no_answered_question_gives_none_not_zero():
    """Rules out reporting zero, which reads as free."""
    assert cost_per_answered_question([_closed("a", 10, answered=False)]) is None
    assert cost_per_answered_question([]) is None


def test_costs_from_two_price_books_are_not_summed():
    other = PriceBook(version="test.2", entries=_book().entries)
    meter = CostMeter(other, "b")
    meter.record_model_call("hosted-a", TokenUsage(input_tokens=1))
    with pytest.raises(ValueError, match="two tariffs"):
        cost_per_answered_question([_closed("a", 1, answered=True), meter.close(answered=True)])
