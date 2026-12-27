"""VAL-GATE-WEBHOOK-001: webhook delivery across a broker restart.

The gate asserts four things, and `violations` reads each off a finished run:

1. every subscription receives every matching event once, after the consumer
   removes repeats by the event id
2. a failed delivery is retried with exponential backoff, with jitter drawn
   from `kernel.webhook.jitter`
3. a delivery that uses up `max_attempts` is in the dead-letter store
4. every try leaves a `webhook_delivery_attempted` event

The broker is `InMemoryBus`, which loses every session when it is replaced and
has no redelivery of its own. `Producer` supplies the other half of a QoS 1
publish: it keeps each message until it is acknowledged, and sends what is left
again after a restart. A message can meet a restart in two ways. The broker is
down when it is published, so nobody has it. Or the broker passed it on and
stopped before it acknowledged it, so the dispatcher sees it twice. No MQTT
broker runs here, and the dispatcher itself stays up.

The last tests break one side at a time and assert that `violations` names it.
A check that cannot fail would hold the gate with nothing behind it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.api import (
    SIGNATURE_HEADER,
    WEBHOOK_DELIVERY_SUBJECT,
    DeadLetter,
    DeliveryAttempt,
    DeliveryEvents,
    DeliveryPolicy,
    WebhookDispatcher,
    WebhookEvent,
    WebhookRequest,
    WebhookResponse,
    WebhookSubscription,
    verify_webhook,
    webhook_jitter,
)
from twinflow.kernel import Frame, InMemoryBus
from twinflow.rng import generator_for
from twinflow.schemas import Envelope, canonical_bytes, check_log_invariants

from .conftest import make_event

HZ = 1_000_000
SECRET = b"whsec-gate"
FINDING, STATION = "twinflow.lss.finding", "twinflow.twin.station"

#: How a message meets the broker: acknowledged, passed on with its
#: acknowledgment lost, or published while the broker is down.
ACKED, ACK_LOST, DOWN = "acked", "ack_lost", "down"

#: How the consumer answers a try.
OK, REFUSED, LOST_ANSWER = "ok", "refused", "lost_answer"


class Inbox:
    """A consumer: it checks the signature, answers from a script, and removes repeats."""

    def __init__(self, answer: Callable[[WebhookRequest], str]) -> None:
        self.answer = answer
        self.requests: list[WebhookRequest] = []
        self.answers: list[str] = []
        self.received: dict[str, set[str]] = {}

    def send(self, request: WebhookRequest) -> WebhookResponse:
        verify_webhook(
            request.headers[SIGNATURE_HEADER], SECRET, request.body, now=request.at_ticks // HZ
        )
        answer = self.answer(request)
        self.requests.append(request)
        self.answers.append(answer)
        if answer == REFUSED:
            return WebhookResponse(status_code=503, latency_ticks=30_000)
        self.received.setdefault(request.subscription_id, set()).add(request.event_id)
        if answer == LOST_ANSWER:
            return WebhookResponse(status_code=None, latency_ticks=request.timeout_ticks)
        return WebhookResponse(status_code=204, latency_ticks=20_000)


class Producer:
    """The producer's side of QoS 1, over a broker that can be replaced."""

    def __init__(self, dispatcher: WebhookDispatcher, *, keeps_unacked: bool = True) -> None:
        self.dispatcher = dispatcher
        self.keeps_unacked = keeps_unacked
        self.now = 0
        self.restarts = 0
        self.handed_over: Counter[str] = Counter()
        self._unacked: list[Envelope] = []
        self._start()

    def _start(self) -> None:
        self.bus = InMemoryBus()
        reader = self.bus.client()
        reader.connect("webhooks")
        reader.subscribe("twinflow/#", self._hand_over)
        self.client = self.bus.client()
        self.client.connect("producer")

    def _hand_over(self, frame: Frame) -> None:
        event = WebhookEvent.from_envelope(Envelope.model_validate_json(frame.payload))
        self.handed_over[event.event_id] += 1
        self.dispatcher.offer(event, now_ticks=self.now)

    def _send(self, envelope: Envelope) -> None:
        payload = canonical_bytes(envelope.model_dump(mode="json", exclude_none=True))
        topic = envelope.type.replace(".", "/")
        self.client.publish(Frame(topic=topic, payload=payload, qos=1))

    def publish(self, envelope: Envelope, fate: str) -> None:
        if fate != DOWN:
            self._send(envelope)
        if fate != ACKED:
            self._unacked.append(envelope)

    def restart(self) -> None:
        self.restarts += 1
        self._start()
        waiting, self._unacked = self._unacked, []
        if self.keeps_unacked:
            for envelope in waiting:
                self._send(envelope)


class Run:
    """What one run leaves behind, for `violations` to read."""

    def __init__(
        self, dispatcher: WebhookDispatcher, inbox: Inbox, offered: list[Envelope], seed: int
    ) -> None:
        self.dispatcher = dispatcher
        self.inbox = inbox
        self.offered = offered
        self.seed = seed
        self.log = DeliveryEvents(dispatcher, run_id="run-gate").take()


def subscription(name: str, *subjects: str, **delivery: Any) -> WebhookSubscription:
    return WebhookSubscription(
        id=name,
        url="https://consumer.example/hook",
        subjects=subjects,
        secret_ref="env:WEBHOOK_SECRET_GATE",
        delivery=DeliveryPolicy(**delivery),
    )


def run(
    subscriptions: list[WebhookSubscription],
    tape: list[tuple[str, str, bool]],
    answer: Callable[[WebhookRequest], str],
    *,
    seed: int = 42,
    kind: type[WebhookDispatcher] = WebhookDispatcher,
    keeps_unacked: bool = True,
) -> tuple[Run, Producer]:
    """Publish the tape one second apart. Each row is a subject, a fate, and a restart after it."""
    inbox = Inbox(answer)
    dispatcher = kind(
        subscriptions,
        transport=inbox,
        secrets=lambda _: SECRET,
        jitter=webhook_jitter(base_seed=seed),
    )
    producer = Producer(dispatcher, keeps_unacked=keeps_unacked)
    offered = []
    for number, (subject, fate, restart_after) in enumerate(tape):
        producer.now = number * HZ
        envelope = make_event(producer="sim", sim_ts=producer.now, seq=number, subject=subject)
        offered.append(envelope)
        producer.publish(envelope, fate)
        if restart_after:
            producer.now += HZ // 2
            producer.restart()
    producer.now += HZ
    producer.restart()
    while (due := dispatcher.next_due_ticks) is not None:
        dispatcher.run_due(now_ticks=due)
    return Run(dispatcher, inbox, offered, seed), producer


def violations(finished: Run) -> list[str]:
    """Every way one finished run breaks the gate, as a sentence each."""
    found: list[str] = []
    dispatcher, inbox = finished.dispatcher, finished.inbox
    answered = Counter(
        (request.subscription_id, request.event_id)
        for request, answer in zip(inbox.requests, inbox.answers, strict=True)
        if answer == OK
    )
    tries: dict[tuple[str, str], list[DeliveryAttempt]] = {}
    for attempt in dispatcher.attempts:
        tries.setdefault((attempt.subscription_id, attempt.event_id), []).append(attempt)

    for each in dispatcher.subscriptions:
        dead = Counter(letter.event_id for letter in dispatcher.dead_letters(each.id))
        got = inbox.received.get(each.id, set())
        matching = {event.id for event in finished.offered if each.matches(event.type)}
        found.extend(f"{each.id} got {name}, which it did not ask for" for name in got - matching)
        for name in sorted(matching):
            made = tries.get((each.id, name), [])
            if name not in got and not dead[name]:
                found.append(f"{each.id} never received {name}")
            if answered[each.id, name] > 1:
                found.append(f"{each.id} took {name} twice")
            used_up = len(made) >= each.delivery.max_attempts and made[-1].outcome != "delivered"
            if used_up and dead[name] != 1:
                found.append(f"{each.id} used up {name} with {dead[name]} dead letters")
            if dead[name] and not used_up:
                found.append(f"{each.id} buried {name} early")

    sent = [(r.subscription_id, r.event_id, r.attempt_number, r.at_ticks) for r in inbox.requests]
    told = [
        (
            event.data["subscription_id"],
            event.data["event_id"],
            event.data["attempt_number"],
            int(event.twinflowsimts),
        )
        for event in finished.log
        if event.type == WEBHOOK_DELIVERY_SUBJECT
    ]
    if sent != told:
        found.append(f"{len(sent)} tries and {len(told)} delivery events that do not pair up")
    found.extend(str(each) for each in check_log_invariants(finished.log))
    found.extend(_wrong_delays(finished))
    return found


def _wrong_delays(finished: Run) -> list[str]:
    """Each retry against the delay worked out here from the named stream, draw by draw."""
    draws = generator_for("kernel.webhook.jitter", base_seed=finished.seed, replication_index=0)
    found = []
    for attempt in finished.dispatcher.attempts:
        if attempt.outcome != "failed":
            continue
        shaped = min(2.0 ** (attempt.attempt_number - 1), 3600.0)
        wait = max(1, round(shaped * float(draws.random()) * HZ))
        if attempt.next_retry_sim_ts != attempt.sim_ts + attempt.latency_ticks + wait:
            found.append(f"try {attempt.attempt_number} of {attempt.event_id} waits another delay")
    return found


#: Six events and two restarts. Each fate happens before each restart.
TAPE = [
    (FINDING, ACKED, False),
    (STATION, ACK_LOST, False),
    (FINDING, DOWN, True),
    (STATION, ACKED, False),
    (FINDING, ACK_LOST, False),
    (STATION, DOWN, True),
]
SUBSCRIPTIONS = [
    subscription("all", "twinflow.*"),
    subscription("findings", FINDING, max_attempts=3),
    subscription("down", FINDING, max_attempts=2),
]


def scripted(request: WebhookRequest) -> str:
    """`down` never answers, and the others refuse twice before they take an event."""
    if request.subscription_id == "down" or request.attempt_number <= 2:
        return REFUSED
    return OK


def test_webhook_001_every_matching_event_arrives_once_across_two_restarts() -> None:
    finished, producer = run(SUBSCRIPTIONS, TAPE, scripted)

    assert violations(finished) == []
    assert producer.restarts == 3
    names = [event.id for event in finished.offered]
    assert [producer.handed_over[name] for name in names] == [1, 2, 1, 1, 2, 1]
    assert finished.inbox.received == {"all": set(names), "findings": set(names[::2])}


def test_webhook_001_a_delivery_past_max_attempts_is_a_dead_letter_with_an_event_for_each_try() -> (
    None
):
    finished, _ = run(SUBSCRIPTIONS, TAPE, scripted)

    letters = finished.dispatcher.dead_letters("down")
    assert {letter.event_id for letter in letters} == {event.id for event in finished.offered[::2]}
    assert {letter.attempts for letter in letters} == {2}
    for letter in letters:
        told = [
            event
            for event in finished.log
            if event.subject == "down" and event.twinflowcausationid == letter.event_id
        ]
        assert [event.data["outcome"] for event in told] == ["failed", "dropped"]


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(
    tape=st.lists(
        st.tuples(
            st.sampled_from((FINDING, STATION)),
            st.sampled_from((ACKED, ACK_LOST, DOWN)),
            st.booleans(),
        ),
        min_size=1,
        max_size=10,
    ),
    answers=st.lists(st.sampled_from((OK, REFUSED, LOST_ANSWER)), min_size=1, max_size=30),
    max_attempts=st.integers(min_value=1, max_value=20),
    seed=st.integers(min_value=0, max_value=2**32 - 1),
)
def test_webhook_001_holds_for_any_restarts_and_any_answers(
    tape: list[tuple[str, str, bool]], answers: list[str], max_attempts: int, seed: int
) -> None:
    calls = iter(range(10**6))
    finished, _ = run(
        [
            subscription("all", "twinflow.*", max_attempts=max_attempts),
            subscription("findings", FINDING),
        ],
        tape,
        lambda _: answers[next(calls) % len(answers)],
        seed=seed,
    )
    assert violations(finished) == []


class Forgetful(WebhookDispatcher):
    """Forgets which events it has, so a repeat from the broker goes out again."""

    def offer(self, event: WebhookEvent, *, now_ticks: int) -> tuple[DeliveryAttempt, ...]:
        self._status.clear()
        return super().offer(event, now_ticks=now_ticks)


class Buries(WebhookDispatcher):
    """Keeps no dead letter."""

    def dead_letters(self, subscription_id: str) -> tuple[DeadLetter, ...]:
        return ()


def takes(_: WebhookRequest) -> str:
    return OK


def test_the_check_names_an_event_taken_twice() -> None:
    finished, _ = run([SUBSCRIPTIONS[0]], TAPE, takes, kind=Forgetful)
    assert [line for line in violations(finished) if line.endswith("twice")] == [
        f"all took {finished.offered[number].id} twice" for number in (1, 4)
    ]


def test_the_check_names_an_event_lost_with_the_broker() -> None:
    finished, _ = run([SUBSCRIPTIONS[0]], TAPE, takes, keeps_unacked=False)
    assert violations(finished) == [
        f"all never received {finished.offered[number].id}" for number in (2, 5)
    ]


def test_the_check_names_a_delivery_that_ends_with_no_dead_letter() -> None:
    finished, _ = run([SUBSCRIPTIONS[2]], TAPE, scripted, kind=Buries)
    assert sum("with 0 dead letters" in line for line in violations(finished)) == 3


def test_the_check_names_a_try_with_no_event_and_a_delay_from_another_stream() -> None:
    finished, _ = run(SUBSCRIPTIONS, TAPE, scripted)
    finished.log = finished.log[:-1]
    assert any("do not pair up" in line for line in violations(finished))

    finished, _ = run(SUBSCRIPTIONS, TAPE, scripted)
    finished.seed += 1
    assert any("waits another delay" in line for line in violations(finished))
