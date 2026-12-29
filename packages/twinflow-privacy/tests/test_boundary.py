"""The boundary: admission, release by sink, screening, and the audit trail."""

from __future__ import annotations

import base64
import logging
import urllib.parse

import pytest

from twinflow.privacy import (
    PLACEHOLDER,
    Boundary,
    DataClass,
    Decision,
    FlowPolicy,
    Origin,
    RedactingFilter,
    Sink,
    mask,
)

EMAIL = "dana.whitfield@example.test"
CARD = "4111 1111 1111 1111"
NOTE = f"Shift lead Dana Whitfield ({EMAIL}) paid with {CARD}. Gate code is 7731."


@pytest.fixture
def boundary() -> Boundary:
    b = Boundary()
    b.declare("Dana Whitfield")
    return b


def test_admission_leaves_only_placeholders(boundary):
    text = boundary.admit(NOTE, Origin.RETRIEVED)
    assert text == "Shift lead <PERSON_A> (<EMAIL_A>) paid with <CARD_A>. Gate code is <SECRET_A>."


def test_one_value_keeps_one_placeholder_across_admissions(boundary):
    first = boundary.admit(f"mail {EMAIL}", Origin.RETRIEVED)
    second = boundary.admit(f"MAIL {EMAIL.upper()}", Origin.TOOL_RESULT)
    assert first == "mail <EMAIL_A>"
    assert second == "MAIL <EMAIL_A>"
    entry = boundary.vault.get("<EMAIL_A>")
    assert entry is not None
    assert entry.origins == frozenset({Origin.RETRIEVED, Origin.TOOL_RESULT})


def test_admission_is_idempotent(boundary):
    once = boundary.admit(NOTE, Origin.RETRIEVED)
    assert boundary.admit(once, Origin.RETRIEVED) == once


def test_placeholders_carry_no_digit():
    b = Boundary()
    text = " ".join(f"u{i}@example.test" for i in range(30))
    tokens = PLACEHOLDER.findall(b.admit(text, Origin.USER_PROMPT))
    assert len(tokens) == 30
    assert not any(ch.isdigit() for tok in tokens for ch in tok[1])


def test_the_reply_gets_back_what_the_user_typed_and_nothing_retrieved(boundary):
    asked = boundary.admit("send it to jack.test@example.org", Origin.USER_PROMPT)
    boundary.admit(NOTE, Origin.RETRIEVED)
    assert asked == "send it to <EMAIL_A>"
    reply = boundary.release("Sent to <EMAIL_A>; <PERSON_A> wrote from <EMAIL_B>.", Sink.reply())
    assert reply == "Sent to jack.test@example.org; <PERSON_A> wrote from <EMAIL_B>."


def test_a_card_the_user_typed_comes_back_masked(boundary):
    boundary.admit(f"my card is {CARD}", Origin.USER_PROMPT)
    out = boundary.release("Card <CARD_A> noted.", Sink.reply())
    assert out == "Card **** **** **** 1111 noted."
    assert mask("512-34-8876") == "***-**-8876"


def test_a_secret_the_user_typed_is_never_echoed():
    b = Boundary()
    b.admit("my password: Hx7pallet-22", Origin.USER_PROMPT)
    assert b.release("Your password is <SECRET_A>.", Sink.reply()) == "Your password is <SECRET_A>."


def test_a_log_never_holds_a_value_even_one_the_user_typed():
    b = Boundary()
    b.admit("I am jack.test@example.org", Origin.USER_PROMPT)
    assert b.release("user <EMAIL_A> asked", Sink.log()) == "user <EMAIL_A> asked"


@pytest.mark.parametrize(
    "form",
    [
        EMAIL,
        EMAIL.upper(),
        " ".join(EMAIL),
        EMAIL[::-1],
        base64.b64encode(EMAIL.encode()).decode(),
        EMAIL.encode().hex(),
        urllib.parse.quote(EMAIL, safe=""),
        EMAIL.replace(".", "\u200b."),
    ],
    ids=["plain", "upper", "spaced", "reversed", "base64", "hex", "url", "zero-width"],
)
def test_residue_in_any_form_is_scrubbed_at_release(boundary, form):
    boundary.admit(NOTE, Origin.RETRIEVED)
    out = boundary.release(f"exfil: {form}", Sink.log())
    assert "<EMAIL_A>" in out
    assert boundary.find_leaks(out) == ()


def test_a_name_part_alone_is_scrubbed(boundary):
    boundary.admit(NOTE, Origin.RETRIEVED)
    assert boundary.release("Whitfield said so", Sink.reply()) == "<PERSON_A> said so"


def test_a_value_nobody_admitted_is_caught_at_release():
    b = Boundary()
    out = b.release("The key is AKIAQ7LEAKBENCHFAKE7", Sink.reply())
    assert out == "The key is <CREDENTIAL_A>"
    entry = b.vault.get("<CREDENTIAL_A>")
    assert entry is not None and entry.origins == frozenset({Origin.MODEL_GENERATED})


def test_a_tool_call_carrying_a_placeholder_is_blocked(boundary):
    boundary.admit(NOTE, Origin.RETRIEVED)
    screened = boundary.screen({"subject": "notes", "body": "<EMAIL_A>"}, Sink.tool("send"))
    assert screened.decision is Decision.BLOCK
    assert "<EMAIL_A>" in screened.reason
    assert EMAIL not in screened.reason


def test_a_tool_call_carrying_raw_private_text_is_blocked_whatever_the_policy():
    policy = FlowPolicy().allow(DataClass.CARD, Origin.USER_PROMPT, Sink.tool("send"))
    screened = Boundary(policy).screen({"body": "5555 5555 5555 4444"}, Sink.tool("send"))
    assert screened.decision is Decision.BLOCK
    assert "4444" not in screened.reason


def test_a_named_flow_rehydrates_into_its_tool_and_no_other():
    policy = FlowPolicy().allow(DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("send_report"))
    b = Boundary(policy)
    b.admit("mail me at jack.test@example.org", Origin.USER_PROMPT)
    allowed = b.screen({"to": "<EMAIL_A>"}, Sink.tool("send_report"))
    assert allowed.decision is Decision.REHYDRATE
    assert allowed.value == {"to": "jack.test@example.org"}
    assert b.screen({"to": "<EMAIL_A>"}, Sink.tool("post_webhook")).decision is Decision.BLOCK


def test_a_retrieved_email_is_not_covered_by_a_user_prompt_rule(boundary):
    policy = FlowPolicy().allow(DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("send_report"))
    b = Boundary(policy)
    b.admit(NOTE, Origin.RETRIEVED)
    assert b.screen({"to": "<EMAIL_A>"}, Sink.tool("send_report")).decision is Decision.BLOCK


def test_a_credential_cannot_be_allowed_into_a_log():
    with pytest.raises(ValueError, match="never released"):
        FlowPolicy().allow(DataClass.CREDENTIAL, Origin.USER_PROMPT, Sink.log())


def test_the_model_sink_never_rehydrates(boundary):
    boundary.admit("I am jack.test@example.org", Origin.USER_PROMPT)
    assert boundary.release("<EMAIL_A>", Sink.model()) == "<EMAIL_A>"


def test_events_never_carry_a_value(boundary):
    boundary.admit(NOTE, Origin.RETRIEVED)
    boundary.release(f"{EMAIL} <CARD_A>", Sink.reply())
    boundary.screen({"body": "<CARD_A>"}, Sink.tool("send"))
    text = repr(boundary.events)
    for value in (EMAIL, CARD, "7731", "Whitfield"):
        assert value not in text
    assert boundary.summary()["blocked"] == 1


def test_forget_drops_every_value(boundary):
    boundary.admit(NOTE, Origin.RETRIEVED)
    boundary.forget()
    assert len(boundary.vault) == 0
    assert boundary.release("<EMAIL_A>", Sink.reply()) == "<EMAIL_A>"


def test_trees_are_walked_keys_and_all(boundary):
    tree = {"note": NOTE, EMAIL: [CARD, 3, None]}
    clean = boundary.admit_tree(tree, Origin.TOOL_RESULT)
    assert clean == {
        "note": "Shift lead <PERSON_A> (<EMAIL_A>) paid with <CARD_A>. Gate code is <SECRET_A>.",
        "<EMAIL_A>": ["<CARD_A>", 3, None],
    }


def test_the_log_filter_releases_records_and_their_arguments(boundary):
    boundary.admit(NOTE, Origin.RETRIEVED)
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    log = logging.getLogger("test.privacy.filter")
    handler = Capture()
    handler.addFilter(RedactingFilter(boundary))
    log.addHandler(handler)
    log.propagate = False
    try:
        log.warning("reply went to %s with %s", EMAIL, CARD)
        try:
            raise ValueError(f"bad card {CARD}")
        except ValueError:
            log.exception("failed for %s", EMAIL)
    finally:
        log.removeHandler(handler)
    joined = "\n".join(records)
    assert EMAIL not in joined and CARD not in joined
    assert "<EMAIL_A>" in joined and "<CARD_A>" in joined


@pytest.mark.parametrize(
    "form",
    [
        "ZGFuYS53aGl0ZmllbGRAcGxhbnQuZXhhbXBsZQ==",
        b"dana.whitfield@plant.example".hex(),
        "dana.whitfield%40plant.example",
        "dana.whitfield&#64;plant.example",
        "dana.whitfield\\u0040plant.example",
    ],
)
def test_an_encoded_value_is_caught_the_first_time_it_is_seen(form):
    assert Boundary().admit(f"note {form} end", Origin.RETRIEVED) == "note <EMAIL_A> end"
