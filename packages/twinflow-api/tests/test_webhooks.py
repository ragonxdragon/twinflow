"""Webhook delivery: the signature, the retries, dedupe on the event id, and dead letters.

docs/design/foundations.md 5.13. The HMAC vectors are test cases 1, 2, 3, 4 and
6 of RFC 4231 section 4, read from https://www.rfc-editor.org/rfc/rfc4231.txt on
2026-12-24. The property test is invariant INV-K15 of section 7.2.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.api import (
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    SIGNATURE_TOLERANCE_S,
    WEBHOOK_JITTER_STREAM,
    DeliveryAttempt,
    DeliveryPolicy,
    WebhookDispatcher,
    WebhookError,
    WebhookEvent,
    WebhookRequest,
    WebhookResponse,
    WebhookSignatureError,
    WebhookSubscription,
    backoff_delay_s,
    hmac_sha256_hex,
    sign_webhook,
    verify_webhook,
    webhook_jitter,
)
from twinflow.rng import generator_for

from .conftest import make_event

HZ = 1_000_000
SECRET = b"whsec-test"
EPOCH_UNIX_S = 1_767_225_600

RFC_4231_SHA256 = (
    (
        "0b" * 20,
        "4869205468657265",
        "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7",
    ),
    (
        "4a656665",
        "7768617420646f2079612077616e7420666f72206e6f7468696e673f",
        "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843",
    ),
    (
        "aa" * 20,
        "dd" * 50,
        "773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe",
    ),
    (
        "0102030405060708090a0b0c0d0e0f10111213141516171819",
        "cd" * 50,
        "82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b",
    ),
    (
        "aa" * 131,
        "54657374205573696e67204c6172676572205468616e20426c6f636b2d53697a"
        "65204b6579202d2048617368204b6579204669727374",
        "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54",
    ),
)


def subscription(
    name: str = "ops",
    *,
    subjects: tuple[str, ...] = ("twinflow.lss.finding",),
    **delivery: Any,
) -> WebhookSubscription:
    return WebhookSubscription(
        id=name,
        url="https://consumer.example/hook",
        subjects=subjects,
        secret_ref=f"env:WEBHOOK_SECRET_{name.upper()}",
        delivery=DeliveryPolicy(**delivery),
    )


def event(number: int, subject: str = "twinflow.lss.finding") -> WebhookEvent:
    return WebhookEvent(event_id=f"evt-{number:03d}", subject=subject, body=b'{"n":%d}' % number)


class Consumer:
    """A transport that answers from a script and remembers what it was sent."""

    def __init__(self, script: Callable[[WebhookRequest], WebhookResponse]) -> None:
        self.script = script
        self.requests: list[WebhookRequest] = []

    def send(self, request: WebhookRequest) -> WebhookResponse:
        self.requests.append(request)
        return self.script(request)


def ok(_: WebhookRequest) -> WebhookResponse:
    return WebhookResponse(status_code=200, latency_ticks=20_000)


def unavailable(_: WebhookRequest) -> WebhookResponse:
    return WebhookResponse(status_code=503, latency_ticks=412_000)


def fails_then_ok(failures: int) -> Callable[[WebhookRequest], WebhookResponse]:
    def script(request: WebhookRequest) -> WebhookResponse:
        return unavailable(request) if request.attempt_number <= failures else ok(request)

    return script


def dispatcher(
    consumer: Consumer,
    *subscriptions: WebhookSubscription,
    seed: int = 42,
    jitter: Callable[[], float] | None = None,
    **options: Any,
) -> WebhookDispatcher:
    return WebhookDispatcher(
        subscriptions or (subscription(),),
        transport=consumer,
        secrets=lambda ref: SECRET,
        jitter=jitter if jitter is not None else webhook_jitter(base_seed=seed),
        sim_epoch_unix_s=EPOCH_UNIX_S,
        **options,
    )


def run_out(target: WebhookDispatcher) -> None:
    while (due := target.next_due_ticks) is not None:
        target.run_due(now_ticks=due)


def test_webhook_signature_matches_rfc4231_derived_vectors() -> None:
    for key_hex, data_hex, digest_hex in RFC_4231_SHA256:
        assert hmac_sha256_hex(bytes.fromhex(key_hex), bytes.fromhex(data_hex)) == digest_hex

    body = b'{"id":"evt-001"}'
    header = sign_webhook(SECRET, body, timestamp=1_767_225_612)
    assert header == "t=1767225612,v1=" + hmac_sha256_hex(SECRET, b"1767225612." + body)
    assert len(header.partition("v1=")[2]) == 64


def test_a_consumer_verifies_a_signature_inside_the_tolerance() -> None:
    body = b'{"id":"evt-001"}'
    header = sign_webhook(SECRET, body, timestamp=1_000_000)

    assert SIGNATURE_TOLERANCE_S == 300
    assert verify_webhook(header, SECRET, body, now=1_000_000) == 1_000_000
    assert verify_webhook(header, SECRET, body, now=1_000_300) == 1_000_000
    assert verify_webhook(header, SECRET, body, now=999_700) == 1_000_000
    for now in (1_000_301, 999_699):
        with pytest.raises(WebhookSignatureError, match="outside the 300 s tolerance"):
            verify_webhook(header, SECRET, body, now=now)


def test_a_wrong_secret_a_changed_body_and_a_bad_header_do_not_verify() -> None:
    body = b'{"id":"evt-001"}'
    header = sign_webhook(SECRET, body, timestamp=50)

    with pytest.raises(WebhookSignatureError, match="no v1 signature matches"):
        verify_webhook(header, b"other", body, now=50)
    with pytest.raises(WebhookSignatureError, match="no v1 signature matches"):
        verify_webhook(header, SECRET, body + b" ", now=50)
    for bad in ("", "v1=abc", "t=50", "t=fifty,v1=abc", "nonsense"):
        with pytest.raises(WebhookSignatureError, match="no timestamp or no v1"):
            verify_webhook(bad, SECRET, body, now=50)


def test_one_matching_v1_among_several_is_enough() -> None:
    body = b"{}"
    good = sign_webhook(SECRET, body, timestamp=50).partition("v1=")[2]
    header = f"t=50,v1={'0' * 64},v1={good}"
    assert verify_webhook(header, SECRET, body, now=60) == 50


def test_signing_needs_a_secret_and_a_time_at_or_after_the_epoch() -> None:
    with pytest.raises(WebhookError, match="secret is empty"):
        sign_webhook(b"", b"{}", timestamp=1)
    with pytest.raises(WebhookError, match="before the unix epoch"):
        sign_webhook(SECRET, b"{}", timestamp=-1)


def test_the_default_policy_is_the_block_of_the_design() -> None:
    policy = DeliveryPolicy()
    assert (policy.max_attempts, policy.backoff, policy.timeout_s) == (6, "exponential", 5.0)
    assert (policy.base_delay_s, policy.max_delay_s) == (1.0, 3600.0)


@pytest.mark.parametrize(
    "bad",
    [
        {"max_attempts": 0},
        {"max_attempts": 21},
        {"timeout_s": 0.05},
        {"timeout_s": 61.0},
        {"backoff": "quadratic"},
        {"base_delay_s": 10.0, "max_delay_s": 5.0},
    ],
)
def test_a_policy_outside_its_bounds_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DeliveryPolicy(**bad)


def test_the_three_backoff_shapes_and_the_cap() -> None:
    def delays(shape: str, draw: float) -> list[float]:
        policy = DeliveryPolicy.model_validate({"backoff": shape, "base_delay_s": 2.0})
        return [backoff_delay_s(policy, failed, draw) for failed in (1, 2, 3, 4)]

    assert delays("fixed", 0.5) == [1.0, 1.0, 1.0, 1.0]
    assert delays("linear", 0.5) == [1.0, 2.0, 3.0, 4.0]
    assert delays("exponential", 0.5) == [1.0, 2.0, 4.0, 8.0]
    assert delays("exponential", 0.25) == [0.5, 1.0, 2.0, 4.0]
    assert delays("exponential", 0.0) == [0.0, 0.0, 0.0, 0.0]

    capped = DeliveryPolicy(base_delay_s=2.0, max_delay_s=5.0)
    assert backoff_delay_s(capped, 10, 0.5) == 2.5
    assert backoff_delay_s(capped, 10, 0.999) < 5.0

    with pytest.raises(WebhookError, match=r"outside \[0, 1\)"):
        backoff_delay_s(capped, 1, 1.0)
    with pytest.raises(WebhookError, match="below 1"):
        backoff_delay_s(capped, 0, 0.5)


def test_a_subscription_matches_by_shell_style_glob() -> None:
    wide = subscription(subjects=("twinflow.lss.*", "twinflow.fleet.device_degraded"))
    assert wide.matches("twinflow.lss.finding")
    assert wide.matches("twinflow.fleet.device_degraded")
    assert not wide.matches("twinflow.twin.station")
    assert not wide.matches("Twinflow.lss.finding")


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "Ops"},
        {"id": ""},
        {"url": "ftp://consumer.example/hook"},
        {"url": "https:///hook"},
        {"url": "https://user:pass@consumer.example/hook"},
        {"subjects": ()},
        {"subjects": ("",)},
        {"filter": "severity >="},
        {"filter": ""},
    ],
)
def test_a_subscription_that_is_not_well_formed_is_refused(bad: dict[str, Any]) -> None:
    good = {
        "id": "ops",
        "url": "http://localhost:9001/hook",
        "subjects": ("twinflow.lss.finding",),
        "secret_ref": "env:WEBHOOK_SECRET_OPS",
    }
    assert WebhookSubscription.model_validate(good).delivery == DeliveryPolicy()
    with pytest.raises(ValidationError):
        WebhookSubscription.model_validate({**good, **bad})


def filtered(text: str) -> WebhookSubscription:
    return WebhookSubscription.model_validate({**subscription().model_dump(), "filter": text})


def test_a_filter_that_does_not_parse_is_refused_with_its_column() -> None:
    with pytest.raises(ValidationError, match="TF-C013: filter, column 10: '=' starts nothing"):
        filtered("severity = high")


def test_a_filter_chooses_among_the_events_of_a_matching_subject() -> None:
    consumer = Consumer(ok)
    target = dispatcher(consumer, filtered("severity >= high && station != 'pack-02'"))
    payloads: list[dict[str, Any]] = [
        {"severity": "HIGH", "station": "pack-01"},
        {"severity": "HIGH", "station": "pack-02"},
        {"severity": "LOW", "station": "pack-01"},
        {"severity": "CRITICAL"},
        {"severity": "LOW"},
    ]
    for number, data in enumerate(payloads):
        target.offer(event(number).model_copy(update={"data": data}), now_ticks=number)
    target.offer(event(9, "twinflow.twin.station"), now_ticks=9)

    assert [request.event_id for request in consumer.requests] == ["evt-000"]
    assert target.status("ops", "evt-003") is None
    # The critical one names no station, so it is unjudged. The low one is settled without it.
    assert target.unjudged("ops") == 1
    with pytest.raises(WebhookError, match="not configured"):
        target.unjudged("nobody")


def test_a_literal_secret_is_refused_and_not_repeated_in_the_error() -> None:
    literal = "hunter2-not-a-reference"
    with pytest.raises(ValidationError, match="TF-C211") as caught:
        WebhookSubscription(
            id="ops",
            url="https://consumer.example/hook",
            subjects=("twinflow.lss.finding",),
            secret_ref=literal,
        )
    assert literal not in str(caught.value)
    for reference in ("env:NAME", "file:/run/secrets/hook", "k8s:hook-secret"):
        assert subscription().model_copy(update={"secret_ref": reference}).secret_ref == reference


def test_an_envelope_is_sent_as_its_canonical_json_under_its_id_and_type() -> None:
    envelope = make_event(producer="sim", sim_ts=5, seq=1, subject="twinflow.lss.finding")
    built = WebhookEvent.from_envelope(envelope)
    assert built.event_id == envelope.id
    assert built.subject == "twinflow.lss.finding"
    assert built.body.startswith(b'{"data":{')
    assert built.data == envelope.data
    assert b'"twinflowsimts":"5"' in built.body
    assert built == WebhookEvent.from_envelope(envelope)


def test_a_matching_event_is_delivered_once_with_a_signature_that_verifies() -> None:
    consumer = Consumer(ok)
    target = dispatcher(consumer)
    made = target.offer(event(1), now_ticks=12 * HZ + 345)

    assert len(consumer.requests) == 1
    request = consumer.requests[0]
    assert (request.url, request.body) == ("https://consumer.example/hook", b'{"n":1}')
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers[EVENT_ID_HEADER] == "evt-001"
    assert (request.timeout_ticks, request.at_ticks) == (5 * HZ, 12 * HZ + 345)
    stamp = verify_webhook(
        request.headers[SIGNATURE_HEADER], SECRET, request.body, now=EPOCH_UNIX_S + 12
    )
    assert stamp == EPOCH_UNIX_S + 12

    assert made == (
        DeliveryAttempt(
            sim_ts=12 * HZ + 345,
            subscription_id="ops",
            event_id="evt-001",
            attempt_number=1,
            outcome="delivered",
            status_code=200,
            latency_ticks=20_000,
            next_retry_sim_ts=None,
        ),
    )
    assert target.status("ops", "evt-001") == "delivered"
    assert (target.pending_count, target.next_due_ticks) == (0, None)


def test_the_attempt_payload_has_the_seven_fields_of_the_event() -> None:
    target = dispatcher(Consumer(unavailable))
    attempt = target.offer(event(1), now_ticks=0)[0]
    assert sorted(attempt.payload()) == [
        "attempt_number",
        "event_id",
        "latency_ticks",
        "next_retry_sim_ts",
        "outcome",
        "status_code",
        "subscription_id",
    ]
    assert attempt.payload()["outcome"] == "failed"


def test_an_event_no_subscription_wants_is_not_sent() -> None:
    consumer = Consumer(ok)
    target = dispatcher(consumer)
    assert target.offer(event(1, subject="twinflow.twin.station"), now_ticks=0) == ()
    assert consumer.requests == []
    assert target.status("ops", "evt-001") is None


def test_each_matching_subscription_gets_the_event_in_id_order() -> None:
    consumer = Consumer(ok)
    target = dispatcher(
        consumer,
        subscription("zeta"),
        subscription("alpha"),
        subscription("other", subjects=("twinflow.twin.*",)),
    )
    target.offer(event(1), now_ticks=0)
    assert [request.subscription_id for request in consumer.requests] == ["alpha", "zeta"]
    assert [each.id for each in target.subscriptions] == ["alpha", "other", "zeta"]


def test_a_failed_delivery_is_retried_with_backoff_and_jitter_from_the_stream() -> None:
    consumer = Consumer(fails_then_ok(2))
    target = dispatcher(consumer, seed=7)
    first = target.offer(event(1), now_ticks=1_000)
    assert [(each.outcome, each.status_code) for each in first] == [("failed", 503)]
    assert target.status("ops", "evt-001") == "pending"
    run_out(target)

    draws = webhook_jitter(base_seed=7)
    policy = DeliveryPolicy()
    first_retry = 1_000 + 412_000 + round(backoff_delay_s(policy, 1, draws()) * HZ)
    second_retry = first_retry + 412_000 + round(backoff_delay_s(policy, 2, draws()) * HZ)

    assert [
        (each.attempt_number, each.outcome, each.sim_ts, each.next_retry_sim_ts)
        for each in target.attempts
    ] == [
        (1, "failed", 1_000, first_retry),
        (2, "failed", first_retry, second_retry),
        (3, "delivered", second_retry, None),
    ]
    assert [request.at_ticks for request in consumer.requests] == [1_000, first_retry, second_retry]
    assert target.status("ops", "evt-001") == "delivered"


def test_at_seed_42_two_failures_put_the_tries_at_three_pinned_ticks() -> None:
    """The figures the package README prints."""
    target = WebhookDispatcher(
        (subscription(subjects=("twinflow.lss.*",)),),
        transport=Consumer(
            lambda request: WebhookResponse(status_code=503 if request.attempt_number < 3 else 200)
        ),
        secrets=lambda ref: b"shared-secret",
        jitter=webhook_jitter(base_seed=42),
    )
    target.offer(event(1), now_ticks=0)
    run_out(target)
    assert [(each.attempt_number, each.outcome, each.sim_ts) for each in target.attempts] == [
        (1, "failed", 0),
        (2, "failed", 661_050),
        (3, "delivered", 2_098_514),
    ]


def test_the_jitter_stream_is_kernel_webhook_jitter() -> None:
    assert WEBHOOK_JITTER_STREAM == "kernel.webhook.jitter"
    draws = webhook_jitter(base_seed=11, replication_index=2)
    expected = generator_for("kernel.webhook.jitter", base_seed=11, replication_index=2)
    assert [draws() for _ in range(5)] == [float(expected.random()) for _ in range(5)]


def test_a_draw_of_zero_still_waits_one_tick() -> None:
    target = dispatcher(
        Consumer(lambda _: WebhookResponse(status_code=500)),
        subscription(max_attempts=3),
        jitter=lambda: 0.0,
    )
    target.offer(event(1), now_ticks=40)
    run_out(target)
    assert [each.sim_ts for each in target.attempts] == [40, 41, 42]


def test_with_a_draw_of_one_half_the_default_retries_wait_half_of_one_two_four_eight_sixteen() -> (
    None
):
    target = dispatcher(Consumer(lambda _: WebhookResponse(status_code=500)), jitter=lambda: 0.5)
    target.offer(event(1), now_ticks=0)
    run_out(target)
    assert [each.sim_ts for each in target.attempts] == [
        0,
        HZ // 2,
        HZ // 2 + HZ,
        HZ // 2 + 3 * HZ,
        HZ // 2 + 7 * HZ,
        HZ // 2 + 15 * HZ,
    ]


def test_a_delivery_that_uses_up_max_attempts_lands_in_the_dead_letter_store() -> None:
    consumer = Consumer(unavailable)
    target = dispatcher(consumer, subscription(max_attempts=4))
    target.offer(event(1), now_ticks=500)
    run_out(target)

    assert [each.attempt_number for each in target.attempts] == [1, 2, 3, 4]
    assert [each.outcome for each in target.attempts] == ["failed", "failed", "failed", "dropped"]
    assert target.attempts[-1].next_retry_sim_ts is None
    assert len(consumer.requests) == 4

    (letter,) = target.dead_letters("ops")
    assert (letter.event_id, letter.subject, letter.body) == (
        "evt-001",
        "twinflow.lss.finding",
        b'{"n":1}',
    )
    assert (letter.attempts, letter.last_status_code) == (4, 503)
    assert (letter.first_attempt_sim_ts, letter.last_attempt_sim_ts) == (
        500,
        target.attempts[-1].sim_ts,
    )
    assert target.status("ops", "evt-001") == "dead"
    assert target.pending_count == 0


def test_one_attempt_allowed_means_one_try_and_a_dead_letter() -> None:
    target = dispatcher(Consumer(unavailable), subscription(max_attempts=1))
    made = target.offer(event(1), now_ticks=0)
    assert [each.outcome for each in made] == ["dropped"]
    assert len(target.dead_letters("ops")) == 1


def test_an_answer_past_the_timeout_counts_as_no_answer() -> None:
    slow = Consumer(lambda _: WebhookResponse(status_code=200, latency_ticks=5 * HZ + 1))
    target = dispatcher(slow, subscription(max_attempts=1))
    (attempt,) = target.offer(event(1), now_ticks=0)
    assert (attempt.outcome, attempt.status_code, attempt.latency_ticks) == (
        "dropped",
        None,
        5 * HZ,
    )

    on_time = Consumer(lambda _: WebhookResponse(status_code=200, latency_ticks=5 * HZ))
    (attempt,) = dispatcher(on_time).offer(event(1), now_ticks=0)
    assert (attempt.outcome, attempt.status_code) == ("delivered", 200)


def test_a_transport_error_counts_as_no_answer() -> None:
    def refused(_: WebhookRequest) -> WebhookResponse:
        raise ConnectionRefusedError("no listener")

    target = dispatcher(Consumer(refused))
    (attempt,) = target.offer(event(1), now_ticks=0)
    assert (attempt.outcome, attempt.status_code, attempt.latency_ticks) == ("failed", None, 0)
    assert attempt.next_retry_sim_ts is not None


def test_a_transport_that_raises_another_error_leaves_the_try_queued() -> None:
    broken = True

    def script(request: WebhookRequest) -> WebhookResponse:
        if broken:
            raise RuntimeError("adapter bug")
        return ok(request)

    target = dispatcher(Consumer(script))
    with pytest.raises(RuntimeError, match="adapter bug"):
        target.offer(event(1), now_ticks=10)
    assert target.attempts == ()
    assert (target.pending_count, target.next_due_ticks) == (1, 10)

    broken = False
    (attempt,) = target.run_due(now_ticks=25)
    assert (attempt.attempt_number, attempt.outcome, attempt.sim_ts) == (1, "delivered", 10)


def test_a_broker_that_replays_after_a_restart_causes_no_second_delivery() -> None:
    consumer = Consumer(fails_then_ok(1))
    target = dispatcher(consumer, subscription("alpha"), subscription("beta"))
    events = [event(number) for number in range(5)]
    for index, each in enumerate(events):
        target.offer(each, now_ticks=index * HZ)
    run_out(target)
    sent = len(consumer.requests)
    assert sent == 20

    last = target.attempts[-1].sim_ts
    for each in events:
        assert target.offer(each, now_ticks=last + 1) == ()
    assert len(consumer.requests) == sent
    assert target.duplicates_ignored == 10
    delivered = [each for each in target.attempts if each.outcome == "delivered"]
    assert sorted((each.subscription_id, each.event_id) for each in delivered) == sorted(
        (name, each.event_id) for name in ("alpha", "beta") for each in events
    )


def test_a_replay_while_a_retry_waits_does_not_start_a_second_delivery() -> None:
    consumer = Consumer(fails_then_ok(1))
    target = dispatcher(consumer)
    target.offer(event(1), now_ticks=0)
    assert target.offer(event(1), now_ticks=1) == ()
    run_out(target)
    assert [request.attempt_number for request in consumer.requests] == [1, 2]


def script_by_event(request: WebhookRequest) -> WebhookResponse:
    failures = int(request.event_id[-1]) % 4
    return unavailable(request) if request.attempt_number <= failures else ok(request)


def test_the_same_seed_gives_the_same_attempts_and_another_seed_other_retry_times() -> None:
    def run(seed: int) -> tuple[DeliveryAttempt, ...]:
        target = dispatcher(Consumer(script_by_event), seed=seed)
        for number in range(8):
            target.offer(event(number), now_ticks=number * 250_000)
        run_out(target)
        return target.attempts

    assert run(42) == run(42)
    assert [each.outcome for each in run(42)] != []
    assert [each.sim_ts for each in run(42)] != [each.sim_ts for each in run(43)]


def test_the_attempts_do_not_depend_on_how_often_run_due_is_called() -> None:
    def run(poll_every: int | None) -> tuple[DeliveryAttempt, ...]:
        target = dispatcher(Consumer(script_by_event), subscription("alpha"), subscription("beta"))
        now = 0
        for number in range(8):
            if poll_every is not None:
                while now + poll_every < number * 3 * HZ:
                    now += poll_every
                    target.run_due(now_ticks=now)
            now = number * 3 * HZ
            target.offer(event(number), now_ticks=now)
        target.run_due(now_ticks=now + 3_600 * HZ)
        return target.attempts

    assert run(None) == run(HZ // 10) == run(7 * HZ)
    assert len(run(None)) > 16


def test_time_does_not_run_backward() -> None:
    target = dispatcher(Consumer(ok))
    target.offer(event(1), now_ticks=100)
    with pytest.raises(WebhookError, match="does not run backward"):
        target.offer(event(2), now_ticks=99)
    with pytest.raises(WebhookError, match="does not run backward"):
        target.run_due(now_ticks=99)


def test_a_dispatcher_refuses_a_bad_set_of_subscriptions() -> None:
    with pytest.raises(WebhookError, match="used twice"):
        dispatcher(Consumer(ok), subscription("ops"), subscription("ops"))
    with pytest.raises(WebhookError, match="TF-C122.*'twinflow.wms.\\*'"):
        dispatcher(
            Consumer(ok),
            subscription(subjects=("twinflow.lss.finding", "twinflow.wms.*")),
            known_subjects=("twinflow.lss.finding", "twinflow.twin.station"),
        )
    with pytest.raises(WebhookError, match="resolved to nothing"):
        WebhookDispatcher(
            (subscription(),), transport=Consumer(ok), secrets=lambda ref: b"", jitter=lambda: 0.0
        )
    with pytest.raises(WebhookError, match="not configured"):
        dispatcher(Consumer(ok)).dead_letters("nobody")
    with pytest.raises(WebhookError, match="tick_hz"):
        dispatcher(Consumer(ok), tick_hz=0)


def test_a_secret_is_looked_up_by_its_reference() -> None:
    seen: list[str] = []

    def secrets(reference: str) -> bytes:
        seen.append(reference)
        return reference.encode()

    consumer = Consumer(ok)
    target = WebhookDispatcher(
        (subscription("alpha"), subscription("beta")),
        transport=consumer,
        secrets=secrets,
        jitter=lambda: 0.0,
    )
    target.offer(event(1), now_ticks=0)
    assert seen == ["env:WEBHOOK_SECRET_ALPHA", "env:WEBHOOK_SECRET_BETA"]
    for request in consumer.requests:
        secret = f"env:WEBHOOK_SECRET_{request.subscription_id.upper()}".encode()
        assert verify_webhook(request.headers[SIGNATURE_HEADER], secret, request.body, now=0) == 0


SUBJECTS = ("twinflow.lss.finding", "twinflow.twin.station", "twinflow.fleet.device_degraded")
GLOBS = ("twinflow.lss.finding", "twinflow.*", "twinflow.twin.*", "twinflow.fleet.*")
FAULTS = ("ok", "ok", "server_error", "timeout", "lost_answer", "refused")


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(
    shapes=st.lists(
        st.tuples(
            st.sampled_from(GLOBS),
            st.integers(min_value=1, max_value=20),
            st.sampled_from(("fixed", "linear", "exponential")),
        ),
        min_size=1,
        max_size=3,
    ),
    offered=st.lists(
        st.tuples(st.sampled_from(SUBJECTS), st.integers(min_value=0, max_value=3 * HZ)),
        min_size=1,
        max_size=12,
    ),
    faults=st.lists(st.sampled_from(FAULTS), min_size=1, max_size=40),
    seed=st.integers(min_value=0, max_value=2**32 - 1),
)
def test_inv_k15_every_matching_event_is_delivered_or_dead_lettered_and_never_both(
    shapes: list[tuple[str, int, str]],
    offered: list[tuple[str, int]],
    faults: list[str],
    seed: int,
) -> None:
    subscriptions = [
        WebhookSubscription.model_validate(
            {
                "id": f"sub-{index}",
                "url": "https://consumer.example/hook",
                "subjects": (glob,),
                "secret_ref": "env:WEBHOOK_SECRET",
                "delivery": {"max_attempts": max_attempts, "backoff": backoff},
            }
        )
        for index, (glob, max_attempts, backoff) in enumerate(shapes)
    ]
    received: dict[str, list[str]] = {each.id: [] for each in subscriptions}
    calls = 0

    def script(request: WebhookRequest) -> WebhookResponse:
        nonlocal calls
        fault = faults[calls % len(faults)]
        calls += 1
        if fault in ("ok", "lost_answer"):
            received[request.subscription_id].append(request.event_id)
        if fault == "ok":
            return WebhookResponse(status_code=204, latency_ticks=10_000)
        if fault == "server_error":
            return WebhookResponse(status_code=500, latency_ticks=30_000)
        if fault == "timeout":
            return WebhookResponse(status_code=200, latency_ticks=request.timeout_ticks + 1)
        if fault == "lost_answer":
            return WebhookResponse(status_code=None, latency_ticks=request.timeout_ticks)
        raise ConnectionRefusedError("no listener")

    consumer = Consumer(script)
    target = dispatcher(consumer, *subscriptions, seed=seed)
    events = [event(number, subject) for number, (subject, _) in enumerate(offered)]
    now = 0
    for each, (_, wait) in zip(events, offered, strict=True):
        now += wait
        target.offer(each, now_ticks=now)
    run_out(target)
    assert target.pending_count == 0

    for each_subscription in subscriptions:
        policy = each_subscription.delivery
        dead = [letter.event_id for letter in target.dead_letters(each_subscription.id)]
        assert len(dead) == len(dict.fromkeys(dead))
        for each in events:
            tries = [
                attempt
                for attempt in target.attempts
                if (attempt.subscription_id, attempt.event_id)
                == (each_subscription.id, each.event_id)
            ]
            state = target.status(each_subscription.id, each.event_id)
            if not each_subscription.matches(each.subject):
                assert state is None
                assert tries == []
                continue

            assert [attempt.attempt_number for attempt in tries] == list(range(1, len(tries) + 1))
            assert 1 <= len(tries) <= policy.max_attempts
            assert all(attempt.outcome == "failed" for attempt in tries[:-1])
            for earlier, later in zip(tries, tries[1:], strict=False):
                assert earlier.next_retry_sim_ts == later.sim_ts
                assert later.sim_ts > earlier.sim_ts

            delivered = tries[-1].outcome == "delivered"
            assert delivered != (each.event_id in dead)
            if delivered:
                assert state == "delivered"
                assert each.event_id in received[each_subscription.id]
            else:
                assert state == "dead"
                assert tries[-1].outcome == "dropped"
                assert len(tries) == policy.max_attempts

    sent = len(consumer.requests)
    assert sent == len(target.attempts)
    final = max([now, *(attempt.sim_ts for attempt in target.attempts)])
    for each in events:
        assert target.offer(each, now_ticks=final) == ()
    assert len(consumer.requests) == sent
