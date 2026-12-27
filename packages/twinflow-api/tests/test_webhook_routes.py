"""The webhook routes of foundations 5.13: list, add, remove, and read the dead letters."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from twinflow.api import (
    PROBLEMS,
    WebhookDispatcher,
    WebhookError,
    WebhookEvent,
    WebhookJournal,
    WebhookRequest,
    WebhookResponse,
    WebhookSubscription,
    create_api,
    openapi_document,
    webhook_secrets,
)
from twinflow.kernel import SimClock

from .conftest import Client, Reply

KEY = b"gate-key"
AUTH = {"authorization": "Bearer gate-key"}
ROOT = "/api/v1/webhooks"
ENVIRON = {"WEBHOOK_SECRET_OPS": "whsec-ops", "API_KEY": "sk-not-a-webhook-secret"}
BODY: dict[str, Any] = {
    "id": "added",
    "url": "https://consumer.example/hook?token=t0k",
    "subjects": ["twinflow.lss.finding"],
    "filter": "severity >= high",
    "secret_ref": "env:WEBHOOK_SECRET_OPS",
    "delivery": {"max_attempts": 3},
}


class Refuses:
    def send(self, request: WebhookRequest) -> WebhookResponse:
        return WebhookResponse(status_code=503)


def make(path: Path | None = None) -> tuple[Client, WebhookDispatcher]:
    configured = WebhookSubscription.model_validate(
        {**BODY, "id": "ops", "filter": None, "delivery": {"max_attempts": 1}}
    )
    dispatcher = WebhookDispatcher(
        [configured],
        transport=Refuses(),
        secrets=webhook_secrets(ENVIRON),
        jitter=lambda: 0.5,
        known_subjects=("twinflow.lss.finding", "twinflow.twin.station"),
        journal=None if path is None else WebhookJournal(path),
    )
    app = create_api(runs={}, clock=SimClock(), webhooks=dispatcher, webhooks_key=KEY)
    return Client(app), dispatcher


def event(number: int, severity: str = "HIGH") -> WebhookEvent:
    return WebhookEvent(
        event_id=f"evt-{number}",
        subject="twinflow.lss.finding",
        body=b'{"n":%d}' % number,
        data={"severity": severity},
    )


def refusal(reply: Reply) -> tuple[int, str]:
    assert reply.headers["content-type"].startswith("application/problem+json")
    return reply.status_code, reply.json()["code"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ROOT),
        ("POST", ROOT),
        ("GET", f"{ROOT}/ops"),
        ("DELETE", f"{ROOT}/ops"),
        ("GET", f"{ROOT}/ops/dead_letters"),
        ("GET", f"{ROOT}/nobody"),
    ],
)
def test_every_route_needs_the_key(method: str, path: str) -> None:
    client, dispatcher = make()
    for headers in (
        {},
        {"authorization": "Bearer wrong"},
        {"authorization": "Basic gate-key"},
        {"authorization": "Bearer "},
        {"authorization": "Bearer clé"},
    ):
        reply = client.request(method, path, headers=headers, json_body=BODY)
        assert refusal(reply) == (401, "TF-A050")
        assert reply.headers["www-authenticate"] == "Bearer"
        assert "gate-key" not in reply.text
    assert [each.id for each in dispatcher.subscriptions] == ["ops"]


def test_the_routes_are_not_served_without_a_key() -> None:
    _, dispatcher = make()
    with pytest.raises(ValueError, match="go together"):
        create_api(runs={}, clock=SimClock(), webhooks=dispatcher)
    with pytest.raises(ValueError, match="go together"):
        create_api(runs={}, clock=SimClock(), webhooks_key=KEY)
    with pytest.raises(ValueError, match="go together"):
        create_api(runs={}, clock=SimClock(), webhooks=dispatcher, webhooks_key=b"")


def test_a_subscription_is_added_listed_and_removed() -> None:
    client, dispatcher = make()
    added = client.post(ROOT, json_body=BODY, headers=AUTH)
    assert (added.status_code, added.headers["location"]) == (201, f"{ROOT}/added")
    assert added.json()["delivery"]["max_attempts"] == 3
    assert (added.json()["configured"], added.json()["dead_letters"]) == (False, 0)

    listed = client.get(ROOT, headers=AUTH)
    assert [(each["id"], each["configured"]) for each in listed.json()["webhooks"]] == [
        ("added", False),
        ("ops", True),
    ]
    assert client.get(f"{ROOT}/added", headers=AUTH).json() == added.json()
    assert client.get(ROOT, headers={**AUTH, "if-none-match": listed.headers["etag"]}).content == (
        b""
    )

    removed = client.request("DELETE", f"{ROOT}/added", headers=AUTH)
    assert (removed.status_code, removed.content) == (204, b"")
    assert [each.id for each in dispatcher.subscriptions] == ["ops"]
    again = client.request("DELETE", f"{ROOT}/added", headers=AUTH)
    assert refusal(again) == (404, "TF-A051")


def test_the_same_body_again_changes_nothing_and_another_is_refused() -> None:
    client, dispatcher = make()
    client.post(ROOT, json_body=BODY, headers=AUTH)
    assert client.post(ROOT, json_body=BODY, headers=AUTH).status_code == 200
    other = client.post(ROOT, json_body={**BODY, "filter": None}, headers=AUTH)
    assert refusal(other) == (409, "TF-A053")
    assert dispatcher.subscriptions[0].filter == "severity >= high"


def test_a_configured_subscription_is_not_removed_here() -> None:
    client, dispatcher = make()
    reply = client.request("DELETE", f"{ROOT}/ops", headers=AUTH)
    assert refusal(reply) == (409, "TF-A054")
    assert dispatcher.is_configured("ops")


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"filter": "severity = high"}, "TF-C013: filter, column 10"),
        ({"subjects": ["twinflow.wms.*"]}, "TF-C122"),
        ({"secret_ref": "hunter2-a-literal"}, "TF-C211"),
        ({"secret_ref": "env:API_KEY"}, "does not start with env:WEBHOOK_SECRET_"),
        ({"secret_ref": "file:/etc/passwd"}, "does not start with env:WEBHOOK_SECRET_"),
        ({"secret_ref": "env:WEBHOOK_SECRET_NONE"}, "resolved to nothing"),
        ({"url": "ftp://consumer.example"}, "url: "),
        ({"delivery": {"max_attempts": 21}}, "delivery.max_attempts: "),
        ({"retries": 3}, "retries: "),
    ],
)
def test_a_body_that_is_refused_says_why_and_repeats_no_secret(
    change: dict[str, Any], said: str
) -> None:
    client, dispatcher = make()
    reply = client.post(ROOT, json_body={**BODY, **change}, headers=AUTH)
    assert refusal(reply) == (422, "TF-A052")
    assert said in reply.json()["detail"]
    for secret in ("hunter2", "whsec-ops", "sk-not"):
        assert secret not in reply.text
    assert [each.id for each in dispatcher.subscriptions] == ["ops"]


def test_a_body_that_is_not_json_or_is_too_long_is_refused() -> None:
    client, _ = make()
    broken = client.post(ROOT, content=b'{"secret_ref": "hunter2', headers=AUTH)
    assert refusal(broken) == (422, "TF-A052")
    assert "hunter2" not in broken.text
    long = client.post(ROOT, content=b" " * 70_000, headers=AUTH)
    assert "longer than 65536 bytes" in long.json()["detail"]


def test_dead_letters_are_read_in_pages_with_the_bytes_that_were_sent() -> None:
    client, dispatcher = make()
    for number in range(5):
        dispatcher.offer(event(number), now_ticks=number)

    read: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    while pages == 0 or cursor:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = client.get(f"{ROOT}/ops/dead_letters", params=params, headers=AUTH).json()
        read += page["dead_letters"]
        cursor = page["next_cursor"]
        pages += 1
    assert (pages, [each["event_id"] for each in read]) == (3, [f"evt-{n}" for n in range(5)])
    assert base64.b64decode(read[3]["body_b64"]) == b'{"n":3}'
    assert (read[3]["attempts"], read[3]["last_status_code"]) == (1, 503)

    for params, code in (
        ({"cursor": "-1"}, "TF-A043"),
        ({"cursor": "٣"}, "TF-A043"),
        ({"offset": 2}, "TF-A044"),
    ):
        reply = client.get(f"{ROOT}/ops/dead_letters", params=params, headers=AUTH)
        assert refusal(reply) == (400, code)
    unknown = client.get(f"{ROOT}/nobody/dead_letters", headers=AUTH)
    assert refusal(unknown) == (404, "TF-A051")


def test_an_added_subscription_gets_events_and_counts_the_ones_it_cannot_judge() -> None:
    client, dispatcher = make()
    client.post(ROOT, json_body=BODY, headers=AUTH)
    dispatcher.offer(event(1), now_ticks=0)
    dispatcher.offer(event(2, "LOW"), now_ticks=0)
    dispatcher.offer(event(3, "odd"), now_ticks=0)
    assert dispatcher.status("added", "evt-1") == "pending"
    assert client.get(f"{ROOT}/added", headers=AUTH).json()["unjudged"] == 1


def test_a_subscription_added_here_is_there_after_a_restart(tmp_path: Path) -> None:
    client, _ = make(tmp_path / "journal")
    client.post(ROOT, json_body=BODY, headers=AUTH)
    again, _ = make(tmp_path / "journal")
    assert again.get(ROOT, headers=AUTH).json() == client.get(ROOT, headers=AUTH).json()


def test_the_document_describes_the_body_and_every_code_is_listed_once() -> None:
    _, dispatcher = make()
    app = create_api(runs={}, clock=SimClock(), webhooks=dispatcher, webhooks_key=KEY)
    document = json.loads(json.dumps(openapi_document(app)))
    post = document["paths"][ROOT]["post"]
    schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["required"]) == {"id", "url", "subjects", "secret_ref"}
    assert schema["properties"]["delivery"]["properties"]["max_attempts"]["maximum"] == 20
    assert "$ref" not in json.dumps(schema)
    codes = [problem.code for problem in PROBLEMS]
    assert codes == sorted(set(codes))
    assert {f"TF-A05{n}" for n in range(5)} <= set(codes)


def test_the_resolver_reads_webhook_secrets_only() -> None:
    resolve = webhook_secrets(ENVIRON)
    assert resolve("env:WEBHOOK_SECRET_OPS") == b"whsec-ops"
    assert resolve("env:WEBHOOK_SECRET_NONE") == b""
    for reference in ("env:API_KEY", "file:/run/secret", "k8s:secret"):
        with pytest.raises(WebhookError, match="env:WEBHOOK_SECRET_"):
            resolve(reference)
