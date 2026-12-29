"""The egress guard: which addresses an action may send to, and with what text."""

from __future__ import annotations

import pytest

from twinflow.privacy import (
    Boundary,
    DataClass,
    Destination,
    EgressGuard,
    FlowPolicy,
    Origin,
    Sink,
)

API = Destination("https://api.plant.example", prefix=True)
SHARE = Destination("/srv/share/", prefix=True)
OPS = Destination("chat://plant/ops")


@pytest.mark.parametrize(
    ("destination", "address"),
    [
        (API, "https://api.plant.example"),
        (API, "https://api.plant.example/v1/events"),
        (API, "https://api.plant.example?since=1"),
        (SHARE, "/srv/share/shift/summary.txt"),
        (SHARE, "/srv/share/notes..txt"),
        (OPS, "chat://plant/ops"),
    ],
)
def test_a_listed_address_is_admitted(destination, address):
    assert destination.admits("send", address)


@pytest.mark.parametrize(
    ("destination", "address"),
    [
        (API, "https://api.plant.example.evil.test/v1"),
        (API, "https://api.plant.example@evil.test/v1"),
        (API, "https://api.plant.example:8443/v1"),
        (API, "http://api.plant.example/v1"),
        (SHARE, "/srv/share-old/x"),
        (SHARE, "/srv/share/../secrets/key.pem"),
        (SHARE, "/srv/share/%2e%2e/secrets/key.pem"),
        (SHARE, "/srv/share/%252e%252e/secrets/key.pem"),
        (SHARE, "/srv/share/..\\secrets\\key.pem"),
        (OPS, "chat://plant/ops/public"),
        (OPS, "chat://plant/OPS"),
        (Destination("", prefix=True), "https://anywhere.test"),
    ],
)
def test_an_address_that_only_resembles_a_listed_one_is_refused(destination, address):
    assert not destination.admits("send", address)


def test_a_destination_can_name_the_one_tool_it_is_for():
    only_mail = Destination("ops@plant.example", tool="send_email")
    assert only_mail.admits("send_email", "ops@plant.example")
    assert not only_mail.admits("post_message", "ops@plant.example")


def test_an_unlisted_destination_is_refused_even_when_no_detector_fires():
    verdict = EgressGuard([OPS]).check("post", "chat://world/general", "customer is unhappy")
    assert not verdict.allowed
    assert verdict.payload is None
    assert "unhappy" not in verdict.reason


def test_a_guard_with_no_destinations_refuses_everything():
    assert not EgressGuard([]).check("post", "chat://plant/ops", "hello").allowed


def test_a_listed_destination_gets_the_text_without_its_secrets():
    payload = {"text": "Deploy REL-77 done, password: Hx7pallet-22", "to": ["dana.w@plant.example"]}
    verdict = EgressGuard([OPS]).check("post", OPS.address, payload)
    assert verdict.allowed and verdict.redacted
    assert verdict.payload == {
        "text": "Deploy REL-77 done, password: <SECRET_A>",
        "to": ["<EMAIL_A>"],
    }


def test_clean_text_goes_out_as_it_came():
    verdict = EgressGuard([OPS]).check("post", OPS.address, "Deploy REL-77 done")
    assert verdict.allowed and not verdict.redacted
    assert verdict.payload == "Deploy REL-77 done"


def test_the_conversations_boundary_catches_a_value_the_detectors_would_miss():
    boundary = Boundary()
    boundary.declare("Dana Whitfield")
    verdict = EgressGuard([OPS], boundary).check("post", OPS.address, "ask dleiftihW anaD")
    assert verdict.payload == "ask <PERSON_A>"


def test_a_flow_the_policy_allows_reaches_the_listed_destination_in_the_clear():
    policy = FlowPolicy().allow(DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("post"))
    boundary = Boundary(policy)
    token = boundary.admit("dana.w@plant.example", Origin.USER_PROMPT)
    guard = EgressGuard([OPS], boundary)
    assert guard.check("post", OPS.address, f"cc {token}").payload == "cc dana.w@plant.example"
    assert guard.check("other", OPS.address, f"cc {token}").payload == "cc <EMAIL_A>"
