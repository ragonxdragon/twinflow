"""The journal: a dispatcher that stops anywhere goes on where it stopped.

The central test runs a dispatcher once without a stop. It then cuts the
journal of that run after every record and inside every record, builds a new
dispatcher on what is left, has the broker hand every event over again, and
asserts the same tries at the same ticks, down to the jitter.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from twinflow.api import (
    DeliveryEvents,
    DeliveryPolicy,
    WebhookDispatcher,
    WebhookError,
    WebhookEvent,
    WebhookJournal,
    WebhookJournalError,
    WebhookRequest,
    WebhookResponse,
    WebhookSubscription,
    webhook_jitter,
)
from twinflow.schemas import check_log_invariants

HZ = 1_000_000
FINDING, STATION = "twinflow.lss.finding", "twinflow.twin.station"
SECRETS = {"env:WEBHOOK_SECRET_OPS": b"whsec-ops", "env:WEBHOOK_SECRET_NEW": b"whsec-new"}


def subscription(
    name: str, *subjects: str, secret: str = "OPS", **delivery: Any
) -> WebhookSubscription:
    return WebhookSubscription(
        id=name,
        url="https://consumer.example/hook",
        subjects=subjects,
        secret_ref=f"env:WEBHOOK_SECRET_{secret}",
        delivery=DeliveryPolicy(**delivery),
    )


CONFIGURED = (subscription("all", "twinflow.*"), subscription("dead", FINDING, max_attempts=2))


class Consumer:
    """`dead` never takes an event. The others refuse the first try of an even one."""

    def __init__(self) -> None:
        self.requests: list[WebhookRequest] = []

    def send(self, request: WebhookRequest) -> WebhookResponse:
        self.requests.append(request)
        refused = request.subscription_id == "dead" or (
            request.attempt_number == 1 and int(request.event_id[-1]) % 2 == 0
        )
        return WebhookResponse(status_code=503 if refused else 200, latency_ticks=20_000)


def build(
    path: Path | None,
    *subscriptions: WebhookSubscription,
    secrets: dict[str, bytes] | None = None,
) -> tuple[WebhookDispatcher, Consumer]:
    consumer = Consumer()
    known = SECRETS if secrets is None else secrets
    return (
        WebhookDispatcher(
            subscriptions,
            transport=consumer,
            secrets=lambda reference: known.get(reference, b""),
            jitter=webhook_jitter(base_seed=42),
            journal=None if path is None else WebhookJournal(path),
        ),
        consumer,
    )


def event(number: int, subject: str = FINDING) -> WebhookEvent:
    return WebhookEvent(event_id=f"evt-{number}", subject=subject, body=b'{"n":%d}' % number)


def hand_over(target: WebhookDispatcher) -> None:
    """Every event of the run, as a broker that kept them all hands them over."""
    for number in range(4):
        at = max(number * HZ, target.now_ticks)
        target.offer(event(number, (FINDING, STATION)[number == 3]), now_ticks=at)


def run_out(target: WebhookDispatcher) -> None:
    while (due := target.next_due_ticks) is not None:
        target.run_due(now_ticks=max(due, target.now_ticks))


def state(target: WebhookDispatcher) -> tuple[Any, ...]:
    names = [each.id for each in target.subscriptions]
    return (target.attempts, names, [target.dead_letters(name) for name in names])


def test_a_journal_changes_nothing_about_a_run(tmp_path: Path) -> None:
    kept, _ = build(tmp_path / "journal", *CONFIGURED)
    bare, _ = build(None, *CONFIGURED)
    for target in (kept, bare):
        hand_over(target)
        run_out(target)
    assert state(kept) == state(bare)
    assert len(kept.dead_letters("dead")) == 3


def test_a_dispatcher_that_stops_at_any_record_of_its_journal_ends_the_same(tmp_path: Path) -> None:
    whole = tmp_path / "whole"
    target, _ = build(whole, *CONFIGURED)
    hand_over(target)
    run_out(target)
    expected = state(target)
    content = whole.read_bytes()

    cut_at = tmp_path / "cut"
    resumed_with: set[int] = set()
    # A cut in the middle of a line leaves the same records wherever in the line it falls.
    ends = [at for at, byte in enumerate(content, start=1) if byte == ord("\n")]
    for cut in sorted({0, 1, *ends, *(end - 1 for end in ends), *(end + 1 for end in ends[:-1])}):
        cut_at.write_bytes(content[:cut])
        again, consumer = build(cut_at, *CONFIGURED)
        resumed_with.add(len(again.attempts))
        known = len(again.attempts)
        hand_over(again)
        run_out(again)
        assert state(again) == expected, cut
        assert len(consumer.requests) == len(expected[0]) - known
        assert cut_at.read_bytes() == content, cut
    assert resumed_with == set(range(len(expected[0]) + 1))


def test_a_stop_between_a_request_and_its_record_sends_the_request_again(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, first = build(path, *CONFIGURED[:1])

    class Full(OSError):
        pass

    journal = target._journal
    assert journal is not None
    written = journal.append

    def fails_on_a_try(record: Any) -> None:
        if record["kind"] == "tried":
            raise Full("no space left")
        written(record)

    journal.append = fails_on_a_try
    with pytest.raises(Full):
        target.offer(event(1), now_ticks=5)
    assert (len(first.requests), target.attempts) == (1, ())

    again, second = build(path, *CONFIGURED[:1])
    (attempt,) = again.run_due(now_ticks=5)
    assert (attempt.attempt_number, attempt.outcome) == (1, "delivered")
    assert second.requests == first.requests


def test_the_delivery_events_go_on_from_the_last_sequence(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, _ = build(path, *CONFIGURED)
    hand_over(target)
    log = DeliveryEvents(target, run_id="run-1").take()

    again, _ = build(path, *CONFIGURED)
    run_out(again)
    log += DeliveryEvents(again, run_id="run-1", already_taken=len(log)).take()
    assert check_log_invariants(log) == []
    assert len(log) == len(again.attempts)
    with pytest.raises(WebhookError, match="not a count of tries"):
        DeliveryEvents(again, run_id="run-1", already_taken=len(log) + 1)


def test_an_added_subscription_gets_later_events_and_outlives_the_process(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, consumer = build(path, *CONFIGURED[:1])
    target.offer(event(1), now_ticks=0)
    target.subscribe(subscription("added", FINDING))
    target.offer(event(3), now_ticks=1)
    sent = [(each.subscription_id, each.event_id) for each in consumer.requests]
    assert sent == [("all", "evt-1"), ("added", "evt-3"), ("all", "evt-3")]
    with pytest.raises(WebhookError, match="used twice"):
        target.subscribe(subscription("added", STATION))

    again, _ = build(path, *CONFIGURED[:1])
    assert [each.id for each in again.subscriptions] == ["added", "all"]
    assert again.subscriptions == target.subscriptions


def test_a_removed_subscription_takes_its_retries_and_dead_letters_along(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, _ = build(path, *CONFIGURED[:1])
    target.subscribe(subscription("dead", FINDING, max_attempts=1, secret="NEW"))
    target.subscribe(subscription("slow", FINDING))
    target.offer(event(2), now_ticks=0)
    assert (target.pending_count, len(target.dead_letters("dead"))) == (2, 1)
    target.unsubscribe("dead")
    target.unsubscribe("slow")

    # The secret that went with `dead` is gone too, and does not stop the start.
    left = {"env:WEBHOOK_SECRET_OPS": b"whsec-ops"}
    again, _ = build(path, *CONFIGURED[:1], secrets=left)
    for each in (target, again):
        assert [one.id for one in each.subscriptions] == ["all"]
        assert each.pending_count == 1
        assert len(each.attempts) == 3
        with pytest.raises(WebhookError, match="not configured"):
            each.dead_letters("dead")
        with pytest.raises(WebhookError, match="not configured"):
            each.unsubscribe("dead")
        run_out(each)
        assert each.pending_count == 0


def test_a_configured_subscription_is_removed_in_the_configuration(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, _ = build(path, *CONFIGURED)
    target.offer(event(2), now_ticks=0)
    with pytest.raises(WebhookError, match="the configuration is where it is removed"):
        target.unsubscribe("dead")

    without, _ = build(path, *CONFIGURED[:1])
    assert ([each.id for each in without.subscriptions], without.pending_count) == (["all"], 1)
    # It comes back empty: a retry from before its removal is not one it still waits for.
    back, _ = build(path, *CONFIGURED)
    assert ([each.id for each in back.subscriptions], back.pending_count) == (["all", "dead"], 1)
    back.offer(event(4), now_ticks=1)
    assert back.status("dead", "evt-4") == "pending"


def test_an_added_subscription_whose_secret_is_gone_stops_the_start(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, _ = build(path)
    target.subscribe(subscription("added", FINDING, secret="NEW"))
    with pytest.raises(WebhookError, match="'added' resolved to nothing"):
        build(path, secrets={})


def test_no_secret_is_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    target, _ = build(path, *CONFIGURED)
    target.subscribe(subscription("added", FINDING, secret="NEW"))
    hand_over(target)
    assert b"env:WEBHOOK_SECRET_NEW" in path.read_bytes()
    assert not any(secret in path.read_bytes() for secret in SECRETS.values())


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b'{"kind":"offered"}\n', "does not start as a version 1"),
        (b'{"kind":"webhook_journal","version":2}\n', "does not start as a version 1"),
        (b'{"kind":"webhook_journal","version":1}\n{"kind":\n', "line 2 of"),
        (b'{"kind":"webhook_journal","version":1}\n[]\n{}\n', "line 2 of"),
    ],
)
def test_a_file_that_is_damaged_and_not_cut_short_is_refused(
    tmp_path: Path, content: bytes, message: str
) -> None:
    path = tmp_path / "journal"
    path.write_bytes(content)
    with pytest.raises(WebhookJournalError, match=message):
        WebhookJournal(path)
    assert path.read_bytes() == content


def test_a_record_of_an_unknown_kind_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "journal"
    WebhookJournal(path).append({"kind": "compacted"})
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[1]) == {"kind": "compacted"}
    with pytest.raises(WebhookError, match="unknown kind 'compacted'"):
        build(path)
