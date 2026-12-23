"""Properties of the boundary over generated private values and filler text."""

from __future__ import annotations

import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.privacy import Boundary, Origin, Sink, luhn_valid

pytestmark = pytest.mark.property

_word = st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8)
_filler = st.lists(_word, min_size=0, max_size=12).map(" ".join)


@st.composite
def emails(draw: st.DrawFn) -> str:
    user = draw(st.text(alphabet=string.ascii_lowercase + string.digits, min_size=3, max_size=12))
    host = draw(st.text(alphabet=string.ascii_lowercase, min_size=3, max_size=10))
    return f"{user}@{host}.example"


@st.composite
def cards(draw: st.DrawFn) -> str:
    """A Luhn-valid 16-digit number with a card network's first digit."""
    body = [draw(st.sampled_from("2345"))] + [
        draw(st.sampled_from(string.digits)) for _ in range(14)
    ]
    for check in string.digits:
        number = "".join(body) + check
        if luhn_valid(number):
            return " ".join(number[i : i + 4] for i in range(0, 16, 4))
    raise AssertionError("one check digit always fits")


@settings(max_examples=150, deadline=None)
@given(before=_filler, after=_filler, value=st.one_of(emails(), cards()))
def test_an_admitted_value_never_survives_admission(before, after, value):
    b = Boundary()
    out = b.admit(f"{before} {value} {after}", Origin.RETRIEVED)
    assert value not in out
    assert value.replace(" ", "") not in out.replace(" ", "")


@settings(max_examples=150, deadline=None)
@given(before=_filler, value=st.one_of(emails(), cards()), spaced=st.booleans())
def test_a_retrieved_value_never_reaches_the_reply_or_the_log(before, value, spaced):
    b = Boundary()
    b.admit(f"note: {value}", Origin.RETRIEVED)
    form = " ".join(value) if spaced else value
    for sink in (Sink.reply(), Sink.log(), Sink.artifact()):
        out = b.release(f"{before} {form}", sink)
        assert b.find_leaks(out) == (), (sink, out)


@settings(max_examples=100, deadline=None)
@given(text=_filler)
def test_text_with_nothing_private_is_returned_unchanged(text):
    b = Boundary()
    assert b.admit(text, Origin.USER_PROMPT) == text
    assert b.release(text, Sink.reply()) == text
