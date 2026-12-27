"""The `webhook_delivery_attempted` payload, held against the tries a dispatcher makes.

`schemas/integration/webhook_delivery_attempted/v1.json` publishes the seven
fields docs/design/foundations.md 5.5 gives the event. The schema is
hand-written, so this file holds it to the design and holds every try to it: a
delivered one, a failed one, a dropped one, and one with no answer.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml

from twinflow.api import (
    WEBHOOK_DELIVERY_SUBJECT,
    DeliveryEvents,
    DeliveryPolicy,
    WebhookDispatcher,
    WebhookEvent,
    WebhookRequest,
    WebhookResponse,
    WebhookSubscription,
)
from twinflow.schemas import Envelope, check_log_invariants

REPO_ROOT = Path(__file__).resolve().parents[1]
SUBJECT = "integration/webhook_delivery_attempted"
SCHEMA = json.loads((REPO_ROOT / "schemas" / SUBJECT / "v1.json").read_text(encoding="utf-8"))
#: 2026-01-01T00:00:00Z.
EPOCH_UNIX_S = 1_767_225_600


class Consumer:
    """Refuses each event once, never answers `evt-dead`, and takes the rest."""

    def send(self, request: WebhookRequest) -> WebhookResponse:
        if request.event_id == "evt-dead":
            raise ConnectionRefusedError("no listener")
        return WebhookResponse(
            status_code=503 if request.attempt_number == 1 else 200, latency_ticks=412_000
        )


def make_dispatcher(*subjects: str) -> WebhookDispatcher:
    return WebhookDispatcher(
        [
            WebhookSubscription(
                id="ops",
                url="https://consumer.example/hook",
                subjects=subjects,
                secret_ref="env:WEBHOOK_SECRET_OPS",
                delivery=DeliveryPolicy(max_attempts=2),
            )
        ],
        transport=Consumer(),
        secrets=lambda _: b"whsec",
        jitter=lambda: 0.5,
        sim_epoch_unix_s=EPOCH_UNIX_S,
    )


def event(name: str, subject: str = "twinflow.lss.finding") -> WebhookEvent:
    return WebhookEvent(event_id=name, subject=subject, body=b"{}")


@pytest.fixture
def log() -> tuple[Envelope, ...]:
    target = make_dispatcher("twinflow.*")
    events = DeliveryEvents(target, run_id="run-1")
    target.offer(event("evt-1"), now_ticks=1_250_000)
    target.offer(event("evt-dead"), now_ticks=1_250_000)
    first = events.take()
    while (due := target.next_due_ticks) is not None:
        target.run_due(now_ticks=due)
    rest = events.take()
    assert (len(first), len(rest), events.take()) == (2, 2, ())
    return first + rest


def refused(payload: dict[str, Any]) -> bool:
    return not jsonschema.Draft202012Validator(SCHEMA).is_valid(payload)


def test_the_registry_declares_the_subject_at_the_tag_of_its_phase() -> None:
    registry = yaml.safe_load((REPO_ROOT / "schemas/registry.yaml").read_text(encoding="utf-8"))
    entry = registry["subjects"][SUBJECT]
    (version,) = entry["versions"]
    roadmap = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    package = next(each for each in roadmap["work_packages"] if each["id"] == "WP-P3-18")

    assert entry["owner"] == package["brick"] == "twinflow-api"
    assert (version["file"], version["status"]) == (f"{SUBJECT}/v1.json", "current")
    assert version["since"] == SCHEMA["x-twinflow-since"] == package["release"].lstrip("v")
    assert SCHEMA["$schema"] == registry["dialect"]
    assert SCHEMA["$id"] == f"twinflow:schemas/{SUBJECT}/v1.json"
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_the_fields_are_the_seven_the_design_gives_and_every_one_is_required() -> None:
    design = (REPO_ROOT / "docs/design/foundations.md").read_text(encoding="utf-8")
    after = design.split(f"**`{WEBHOOK_DELIVERY_SUBJECT}` v1.0**", 1)[1]
    example = json.loads(after.split("```json", 1)[1].split("```", 1)[0])

    assert list(SCHEMA["properties"]) == list(example) == SCHEMA["required"]
    assert SCHEMA["properties"]["outcome"]["enum"] == example["outcome"].split("|")
    payload = {**example, "outcome": "failed"}
    assert not refused(payload)
    for field in example:
        assert refused({key: value for key, value in payload.items() if key != field}), field
    assert refused({**payload, "sim_ts": 1})
    assert refused({**payload, "attempt_number": 0})


def test_every_try_is_a_payload_the_schema_takes(log: tuple[Envelope, ...]) -> None:
    for each in log:
        jsonschema.validate(each.data, SCHEMA)
        assert each.dataschema == SCHEMA["$id"]
    assert [
        (each.data["event_id"], each.data["outcome"], each.data["status_code"]) for each in log
    ] == [
        ("evt-1", "failed", 503),
        ("evt-dead", "failed", None),
        ("evt-dead", "dropped", None),
        ("evt-1", "delivered", 200),
    ]


def test_the_envelopes_make_a_log_with_no_gap_and_name_the_event_they_are_about(
    log: tuple[Envelope, ...],
) -> None:
    assert check_log_invariants(log) == []
    assert [each.id for each in log] == [f"run-1-api-{seq}" for seq in range(4)]
    assert [each.twinflowcausationid for each in log] == [each.data["event_id"] for each in log]
    assert {each.type for each in log} == {WEBHOOK_DELIVERY_SUBJECT}
    assert log[0].twinflowsimts == "1250000"
    assert log[0].time.isoformat() == "2026-01-01T00:00:01.250000+00:00"


def test_a_delivery_event_is_sent_to_no_subscription(log: tuple[Envelope, ...]) -> None:
    target = make_dispatcher("twinflow.*")
    for each in log:
        assert target.offer(WebhookEvent.from_envelope(each), now_ticks=0) == ()
    assert (target.attempts, target.pending_count) == ((), 0)
    with pytest.raises(ValueError, match="each delivery of one would make another"):
        make_dispatcher("twinflow.lss.finding", WEBHOOK_DELIVERY_SUBJECT)
