"""Detectors: each class found, and each check digit keeping a lookalike out."""

from __future__ import annotations

import pytest

from twinflow.privacy import (
    DEFAULT_DETECTORS,
    NETWORK_DETECTORS,
    DataClass,
    detect,
    iban_valid,
    luhn_valid,
    ssn_valid,
)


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


@pytest.mark.parametrize(
    ("text", "private"),
    [
        ("export DB_PASSWORD=hunter2hunter", "hunter2hunter"),
        ('{"clientSecret": "a8f5f167f44f"}', "a8f5f167f44f"),
        ('{\\"apiKey\\":\\"k9d8f7s6\\"}', "k9d8f7s6"),
        ('{"password": "letmein"}', "letmein"),
        ("passphrase: correct-horse-battery-staple", "correct-horse-battery-staple"),
        ("the password for root is Zx9kk2p", "Zx9kk2p"),
        ("pwd: P@$$w0rd1", "P@$$w0rd1"),
        ("postgres://svc:pa55phrase@db:5432/app", "pa55phrase"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("staging_sk_live_4eC39Hq", "staging_sk_live_4eC39Hq"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow", "-----BEGIN RSA PRIVATE KEY-----\nMIIEow"),
        ("eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.", "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0."),
        ("CVV 123", "123"),
        ("Visa 4222222222222", "4222222222222"),
        ("4111.1111.1111.1111 on file", "4111.1111.1111.1111"),
        ("nl91abna0417164300", "nl91abna0417164300"),
        ("+15550100200", "+15550100200"),
        ("+44 (0)20 7946 0958", "+44 (0)20 7946 0958"),
        ("tel: 5550100200", "5550100200"),
        ("passport number X12345678", "X12345678"),
        ("NINO QQ123456C", "QQ123456C"),
        ("DOB: March 14, 1987", "March 14, 1987"),
        ("alice [at] plant [dot] example", "alice [at] plant [dot] example"),
        ("иван@пример.example", "иван@пример.example"),
    ],
)
def test_the_forms_a_value_is_written_in(text, private):
    [span] = detect(text)
    assert span.text(text) == private


def test_a_letter_from_another_script_does_not_hide_a_key():
    text = "sk_l\u0456ve_4eC39HqLyj"
    [span] = detect(text)
    assert span.text(text) == text


def test_a_value_split_by_plus_signs_is_one_span():
    text = "key = 'sk_live_' + '4eC39Hq' + 'Lyj' # rotate"
    spans = detect(text)
    assert [text[s.start : s.end] for s in spans] == ["sk_live_' + '4eC39Hq' + 'Lyj"]


@pytest.mark.parametrize(
    "text",
    [
        "password: required",
        "password is case-sensitive",
        "password: ********",
        "password=${DB_PASSWORD}",
        'password = os.environ["DB_PASSWORD_2"]',
        "api_key=YOUR_API_KEY",
        "max_tokens=4096",
        "session: 3 hours",
        "192 + 168 + 1 + 1 = 362",
        "placeholder user@example.com",
        "git@github.com:ragonxdragon/twinflow.git",
        "+20000 units",
        "192.168.2.33",
    ],
)
def test_text_about_secrets_is_not_a_secret(text):
    assert detect(text) == ()


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("origin 192.168.7.40 seen", ["192.168.7.40"]),
        ("http://10.1.2.3:8080/x", ["10.1.2.3"]),
        ("[fe80::1ff:fe23:4567:890a]", ["fe80::1ff:fe23:4567:890a"]),
        ("firmware 10.1.2.3 and v4.10.255.254", []),
        ("127.0.0.1, 0.0.0.0, 203.0.113.9, 2001:db8::1", []),
        ("300.1.2.3 at 10:30:00 from 00:1a:2b:3c:4d:5e in std::vector", []),
    ],
)
def test_network_addresses_are_found_on_request(text, found):
    spans = detect(text, DEFAULT_DETECTORS + NETWORK_DETECTORS)
    assert [s.text(text) for s in spans] == found
