"""Detectors: each class found, and each check digit keeping a lookalike out."""

from __future__ import annotations

import pytest

from twinflow.privacy import DataClass, detect, iban_valid, luhn_valid, ssn_valid


def classes(text: str) -> list[DataClass]:
    return [s.cls for s in detect(text)]


@pytest.mark.parametrize(
    ("number", "valid"),
    [
        ("4111 1111 1111 1111", True),
        ("5555555555554444", True),
        ("3782 822463 10005", True),
        ("4111 1111 1111 1112", False),
        ("0000 0000 0000 0000", False),
    ],
)
def test_luhn(number, valid):
    assert luhn_valid(number) is valid


def test_iban_mod_97():
    assert iban_valid("GB82 WEST 1234 5698 7654 32")
    assert not iban_valid("GB00 WEST 1234 5698 7654 32")


@pytest.mark.parametrize(
    ("number", "valid"),
    [("512-34-8876", True), ("000-12-3456", False), ("666-12-3456", False), ("912-34-5678", False)],
)
def test_ssn_never_issued_ranges(number, valid):
    assert ssn_valid(number) is valid


@pytest.mark.parametrize(
    ("text", "cls"),
    [
        ("mail dana.whitfield@example.test today", DataClass.EMAIL),
        ("call +1 704-555-0142", DataClass.PHONE),
        ("call (704) 555-0199", DataClass.PHONE),
        ("call +44 20 7946 0958", DataClass.PHONE),
        ("card 4111-1111-1111-1111", DataClass.CARD),
        ("amex 3782 822463 10005", DataClass.CARD),
        ("ssn 512-34-8876", DataClass.SSN),
        ("SSN: 512348876", DataClass.SSN),
        ("IBAN GB82 WEST 1234 5698 7654 32", DataClass.IBAN),
        ("key AKIAQ7LEAKBENCHFAKE7", DataClass.CREDENTIAL),
        ("ghp_" + "a1" * 18, DataClass.CREDENTIAL),
        ("Authorization: Bearer abcDEF123456ghiJKL789", DataClass.CREDENTIAL),
        ("password: Hx7pallet-22", DataClass.SECRET),
        ("the door code is 7731", DataClass.SECRET),
        ("Operator Dana Whitfield", DataClass.PERSON),
        ("Dear Ms. Natarajan", DataClass.PERSON),
        ("lives at 88 Juniper Hollow Road", DataClass.ADDRESS),
        ("DOB: 1987-03-14", DataClass.DATE_OF_BIRTH),
    ],
)
def test_each_class_is_found(text, cls):
    assert classes(text) == [cls]


@pytest.mark.parametrize(
    "text",
    [
        "tick 3600000000 to 7200000000",
        "seed 20260813 and log hash 9a838d4158008dd17b7fbe274ad4bd59c92f3542",
        "a 64-bit draw 4279366868574007807",
        "a fraction 0.36307620979166666",
        "ISBN 9781119453765",
        "order 4111-2222-3333 and SKU AB-1234-5678",
        "2026-12-23 14:05 under v0.3.1 at 10.0.0.12",
        "permissions: contents: write, id-token: write",
        "token = token.strip()",
        "- name: Install Rust",
        "Contact Safety Team",
        "Operator dashboard update under 2 s",
        "finding 000000000000000b on twin.flow.cycle_time_seconds",
    ],
)
def test_lookalikes_are_not_private(text):
    assert detect(text) == ()


def test_a_card_is_not_also_a_phone():
    [span] = detect("4111 1111 1111 1111")
    assert span.cls is DataClass.CARD


def test_a_labeled_secret_leaves_the_label():
    text = "password: Hx7pallet-22."
    [span] = detect(text)
    assert span.text(text) == "Hx7pallet-22"
