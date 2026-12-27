"""The webhook filter: what each operator answers, what is unknown, and what does not parse."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.api import WebhookFilter, WebhookFilterError
from twinflow.api.webhook_filter import MAX_FILTER_DEPTH, MAX_FILTER_LENGTH

FINDING: dict[str, Any] = {
    "severity": {"level": "HIGH", "ordinal": 3, "shape": "triangle", "label": "High"},
    "subject": {"station": "pack-01", "line": None},
    "kind": "SPC_RULE_VIOLATION",
    "count": 3,
    "cpk": 1.21,
    "shelved": False,
    "tags": ["a", "b"],
}


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("severity >= high", True),
        ("severity > high", False),
        ("severity == high", True),
        ("severity != high", False),
        ("severity < critical", True),
        ("high <= severity", True),
        ("severity in [low, high]", True),
        ("severity in [low, medium]", False),
        ("severity.ordinal >= 3", True),
        ("kind == 'SPC_RULE_VIOLATION'", True),
        ('kind == "spc_rule_violation"', False),
        ("kind in ['A', 'SPC_RULE_VIOLATION']", True),
        ("subject.station == 'pack-01'", True),
        ("subject.station < 'pack-02'", True),
        ("subject.line == null", True),
        ("kind == null", False),
        ("kind != null", True),
        ("count == 3.0", True),
        ("cpk < 1.33", True),
        ("cpk > -1e-3", True),
        ("shelved", False),
        ("!shelved", True),
        ("shelved == false", True),
        ("true", True),
        ("count > 5 || cpk < 1.33", True),
        ("count > 5 || cpk < 1.0", False),
        ("count > 1 && cpk < 1.0", False),
        # `&&` binds tighter than `||`, and `!` tighter than both.
        ("true || true && false", True),
        ("(true || true) && false", False),
        ("!false && false", False),
        ("!(false && false)", True),
    ],
)
def test_what_a_filter_answers(text: str, answer: bool) -> None:
    assert WebhookFilter(text).accepts(FINDING) is answer


@pytest.mark.parametrize(
    "text",
    [
        "sevrity >= high",
        "!(sevrity >= high)",
        "subject.bin == 'a'",
        "kind.name == 'a'",
        "count == 'three'",
        "count < null",
        "shelved < true",
        "kind >= high",
        "count in 3",
        "count in ['a', 'b']",
        "kind",
        "missing",
        "tags == tags",
        "missing == null",
        "count == 3 && missing == 1",
        "count == 4 || missing == 1",
    ],
)
def test_what_a_filter_cannot_judge_is_unknown_and_not_false(text: str) -> None:
    assert WebhookFilter(text).accepts(FINDING) is None


def test_a_side_that_settles_the_answer_outweighs_an_unknown_one() -> None:
    assert WebhookFilter("count == 3 || missing == 1").accepts(FINDING) is True
    assert WebhookFilter("missing == 1 && count == 4").accepts(FINDING) is False
    assert WebhookFilter("count in [missing, 3]").accepts(FINDING) is True


@pytest.mark.parametrize(
    ("text", "column", "reason"),
    [
        ("", 1, "'the end' stands where a value belongs"),
        ("severity >=", 12, "'the end' stands where a value belongs"),
        ("severity = high", 10, "'=' starts nothing"),
        ("severity >= high high", 18, "'high' follows a complete filter"),
        ("a == 1 == 2", 8, "'==' follows a complete filter"),
        ("(a == 1", 8, "')' is missing"),
        ("a in [1, 2", 11, "']' is missing"),
        ("a in []", 7, "']' stands where a value belongs"),
        ("a && && b", 6, "'&&' stands where a value belongs"),
        ("a ==  'open", 7, "starts nothing"),
        ("a == 1.2.3", 6, "'1' starts nothing"),
        ("a == 3kg", 6, "'3' starts nothing"),
        ("a.b. == 1", 4, "'.' starts nothing"),
    ],
)
def test_a_filter_that_does_not_parse_names_the_column(text: str, column: int, reason: str) -> None:
    with pytest.raises(WebhookFilterError) as caught:
        WebhookFilter(text)
    assert caught.value.column == column
    assert str(caught.value).startswith(f"TF-C013: filter, column {column}: ")
    assert reason in str(caught.value)


def test_the_length_and_the_nesting_are_capped() -> None:
    WebhookFilter("(" * MAX_FILTER_DEPTH + "a" + ")" * MAX_FILTER_DEPTH)
    for deep in ("(" * 400 + "a" + ")" * 400, "!" * 400 + "a", "a in " + "[" * 400 + "1"):
        with pytest.raises(WebhookFilterError, match="nested deeper"):
            WebhookFilter(deep)
    with pytest.raises(WebhookFilterError, match="the cap"):
        WebhookFilter("a" * (MAX_FILTER_LENGTH + 1))


@pytest.mark.property
@given(st.text(max_size=60) | st.text(alphabet="ab.1'\"!&|()[]<>=, in", max_size=60))
def test_any_text_parses_or_is_refused_with_a_column_inside_it(text: str) -> None:
    try:
        parsed = WebhookFilter(text)
    except WebhookFilterError as error:
        assert 1 <= error.column <= len(text) + 1
    else:
        assert parsed.accepts(FINDING) in (True, False, None)
