---
title: twinflow-api
description: The REST surface the dashboard reads through, at the subset this release actually serves.
topic_type: concept
audience: contributors
---

# twinflow-api

The `/api/v1` surface of requirement A6. Cursor pagination over the canonical
event order, RFC 9457 problem documents, and a live event stream, over runs a
caller hands in.

## Install

```bash
pip install twinflow-api
```

## Use

```python
from twinflow.api import MetricDefinition, MetricRegistry, create_api
from twinflow.kernel import SimClock
from twinflow.storage import Historian

app = create_api(
    runs={"run_01j...": historian},
    clock=SimClock(),
    metrics=MetricRegistry([MetricDefinition("oee", "Overall equipment effectiveness", "ratio")]),
)
```

A page served from another port, such as the dashboard, can read this surface
only when its origin is named: pass `browser_origins=("http://127.0.0.1:8080",)`,
or set `TWINFLOW_BROWSER_ORIGINS` for `python -m twinflow.api`. No origin is
allowed by default, only GET is allowed, and a wildcard is refused.

`app` is an ASGI application. Serve it with any ASGI server:

```bash
uvicorn --factory my_module:build_api
```

## What this release serves

| Route                         | Method | Notes                                                       |
| ----------------------------- | ------ | ----------------------------------------------------------- |
| `/healthz`                    | GET    | Liveness, plus the sim instant read from the injected clock |
| `/readyz`                     | GET    | 503 while no run is loaded                                  |
| `/version`                    | GET    | Package version and the API major                           |
| `/api/v1/runs`                | GET    | Every loaded run with its event count and log hash          |
| `/api/v1/runs/{id}`           | GET    | The run manifest: the hashed core of D-01 and no provenance |
| `/api/v1/runs/{id}/events`    | GET    | Cursor paginated, filterable by subject and sim-time window |
| `/api/v1/findings?run={id}`   | GET    | What was found in a run, when the caller supplied it        |
| `/api/v1/findings/{id}`       | GET    | One finding, under the same condition                       |
| `/api/v1/stream`              | GET    | Server-sent events, resumable through `Last-Event-ID`       |
| `/api/v1/metrics/{metric_id}` | GET    | 404 unregistered, 501 while the expression is null          |
| `/api/v1/config`              | GET    | The resolved config the caller supplied                     |
| `/api/v1/config`              | POST   | Proposes a change, subject to the E5 autonomy tier          |

Cross-cutting behavior that is built: cursor pagination over the
`(sim_ts, producer_id, seq)` total order, RFC 9457 problem documents carrying
the `TF-Axxx` code, and a deterministic `ETag` on every GET with `If-None-Match`
answering 304.

## What this release does not serve, and why

Every route below is declared in foundations section 5.13 and answers `404` with
a `TF-A020 router not installed` problem document naming what it waits on. That
is deliberate. The two `/findings` routes answer the same way when `create_api`
is given no `findings`, and a run that was loaded but never checked answers
`TF-A049`. A `200 []` there would tell a dashboard that a facility is clean, which
is a stronger and more dangerous claim than "nothing checked it".

| Route                         | Waits on                                         |
| ----------------------------- | ------------------------------------------------ |
| `POST /api/v1/runs`           | The job runner that starts a run and returns 202 |
| `DELETE /api/v1/runs/{id}`    | Run lifecycle, which nothing owns yet            |
| `/api/v1/runs/{id}/speed`     | C2 speed control, which needs the paced runtime  |
| `/api/v1/twin/state`          | The `twin.line_state` producer                   |
| `/api/v1/twin/stations/{id}`  | The same producer                                |
| `/api/v1/fleet/devices`       | The fleet registry and health scoring of E44     |
| `/api/v1/fleet/devices/{id}`  | The device twin of E44                           |
| `/api/v1/scenarios`           | The scenario catalog                             |
| `/api/v1/whatif`              | The job runner and the config delta path         |
| `/api/v1/jobs/{id}`           | The job runner                                   |
| `/api/v1/reports/capability`  | The capability report generator                  |
| `/api/v1/genealogy/lots/{id}` | Lot genealogy                                    |

The webhook routes answer the same way when `create_api` is given no `webhooks`.
`python -m twinflow.api` gives it none: that process serves recorded runs and has
no live events to deliver.

Cross-cutting behavior that is also not built, listed so nobody reads its absence
as a decision: `Idempotency-Key` replay on POST, the per-principal rate limit,
the auth tiers and their scopes, and the GraphQL surface at `/graphql`.

## Webhook delivery

`twinflow.api.webhooks` holds the delivery side of the webhooks in foundations
section 5.13. A caller builds a `WebhookDispatcher` and hands it events.

```python
from twinflow.api import (
    SIGNATURE_HEADER,
    WebhookDispatcher,
    WebhookEvent,
    WebhookResponse,
    WebhookSubscription,
    verify_webhook,
    webhook_jitter,
)


class Consumer:
    def send(self, request):
        verify_webhook(request.headers[SIGNATURE_HEADER], b"shared-secret", request.body, now=0)
        return WebhookResponse(status_code=503 if request.attempt_number < 3 else 200)


dispatcher = WebhookDispatcher(
    [
        WebhookSubscription(
            id="ops",
            url="https://consumer.example/hook",
            subjects=("twinflow.lss.*",),
            secret_ref="env:WEBHOOK_SECRET_OPS",
        )
    ],
    transport=Consumer(),
    secrets=lambda reference: b"shared-secret",
    jitter=webhook_jitter(base_seed=42),
)
event = WebhookEvent(event_id="evt-001", subject="twinflow.lss.finding", body=b'{"n":1}')
dispatcher.offer(event, now_ticks=0)
while (due := dispatcher.next_due_ticks) is not None:
    dispatcher.run_due(now_ticks=due)
for attempt in dispatcher.attempts:
    print(attempt.attempt_number, attempt.outcome, attempt.sim_ts)
```

It prints the three tries and the tick of each:

```text
1 failed 0
2 failed 661050
3 delivered 2098514
```

- The signature header is `X-Twinflow-Signature: t=<unix_seconds>,v1=<hex>`.
  The hex is HMAC-SHA256 of the timestamp, a dot, and the body.
  `verify_webhook` is the consumer's check, with a tolerance of 300 seconds.
- Delivery is at least once. An event the broker hands over twice goes to a
  subscription once, and a consumer removes any repeat by the event id.
- A failed try is retried up to `max_attempts`, 6 by default. The delay grows
  as `fixed`, `linear`, or `exponential`, and each delay takes one draw from
  the stream `kernel.webhook.jitter`.
- The last failed try writes a dead letter.
- Every try leaves a `twinflow.integration.webhook_delivery_attempted` event.
  `DeliveryEvents(dispatcher, run_id="run-1").take()` returns the envelopes of
  the tries made since the last call. No subscription receives that event,
  because each delivery of one makes another.

Gate `VAL-GATE-WEBHOOK-001` holds this across a broker restart, in
[tests/test_validation_webhook.py](tests/test_validation_webhook.py). The test
replaces an in-memory broker while messages are unpublished or unacknowledged,
and the producer sends those again. It runs no MQTT broker, and the dispatcher
stays up throughout.

A subscription can carry a `filter`, a predicate over the payload of an event:

```text
severity >= high
kind in ["SPC_RULE_VIOLATION", "CAPABILITY_SHORTFALL"] && subject.station != "pack-02"
!shelved && (cpk < 1.33 || severity == critical)
```

- The operators are `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `&&`, `||`, and
  `!`, with parentheses. A dot reads a nested field.
- `info`, `low`, `medium`, `high`, and `critical` are severity levels, in that
  order. They compare with the severity record of a finding or with the word.
- A filter that does not parse is refused with `TF-C013` and its column.
- A missing field, or two sides of different kinds, makes the answer unknown.
  The event is not sent, and `dispatcher.unjudged("ops")` counts it. A count
  that grows with every event points at a misspelled field.

The transport is a port: the dispatcher calls `send` on whatever it is given.
This package ships no transport that opens a connection, so nothing here sends
a request over a network.

`dispatcher.subscribe(...)` and `dispatcher.unsubscribe("ops")` change the
subscriptions while it runs. A new one gets the events offered from then on. A
removed one takes its waiting retries and its dead letters along. One the
dispatcher was built with is removed in the configuration instead.

Pass `journal=WebhookJournal(path)` to keep the state in a file. Each step is on
the disk before the dispatcher acts on it. A dispatcher built on that file goes
on where the last one stopped, with the same retries at the same ticks. A
process that stops after a request went out and before the try was written
sends that request again, and the consumer removes the repeat by the event id.
One dispatcher writes one journal, nothing locks the file, and it is never
compacted. Without a journal, a restart loses the retries and the dead letters.

Give the dispatcher to `create_api(webhooks=..., webhooks_key=...)` to serve
these routes. Each needs the header `Authorization: Bearer <key>`, and one
argument without the other is refused.

| Route                                | Method | What it does                                                                     |
| ------------------------------------ | ------ | -------------------------------------------------------------------------------- |
| `/api/v1/webhooks`                   | GET    | Lists the subscriptions, with the count of dead letters and of events not judged |
| `/api/v1/webhooks`                   | POST   | Adds a subscription. The same body again answers 200 and changes nothing         |
| `/api/v1/webhooks/{id}`              | GET    | One subscription                                                                 |
| `/api/v1/webhooks/{id}`              | DELETE | Removes one that was added. One from the configuration answers 409               |
| `/api/v1/webhooks/{id}/dead_letters` | GET    | The dead letters, oldest first, in pages, with the bytes that were sent          |

Whoever holds the key can have the process send events to any address it can
reach, so treat the key as an administrator's. `webhook_secrets(os.environ)`
resolves references to `WEBHOOK_SECRET_*` variables and refuses every other
name, because a reference can arrive over HTTP. A refused body is described
without repeating what was sent.

Not built: a transport that sends over HTTP, and a change of secret while the
dispatcher runs.

The delay is full jitter: the draw times the shaped delay. Foundations section
5.13 names the three shapes and no formula. The form is the one
[docs/design/iot-fleet.md](../../docs/design/iot-fleet.md) section 5.8 chooses
for a device's reconnects. The base of 1 second and the cap of 1 hour are this
module's own.

## Determinism

The REST surface reads no wall clock, draws no random number, and mints no
`uuid4`. The sim instant arrives through the `Clock` port of `twinflow-kernel`,
the config proposal id is a hash of the proposal and the instant it arrived at,
and the `ETag` is a hash of the exact bytes the response carries. Two replays
of one recorded session produce the same bodies and the same headers.

The webhook dispatcher takes its time as sim ticks from the caller. Its retry
jitter is drawn from a seeded stream, so one seed gives one sequence of
delays.

## Dependencies

`fastapi`, `uvicorn`, and five workspace packages. No `httpx`: it pulls
`certifi`, which is MPL-2.0, and the CONTRIBUTING.md allowlist refuses copyleft
in the shipped tree. The tests drive the ASGI application directly rather than
through a client library, which is both license-clean and a stricter test of the
contract the server actually implements.

## What the orchestrator still owes this package

- `api/openapi.v1.json`, the committed spec that gate SEMVER-2 diffs. This
  package produces the document through `openapi_document(app)`; publishing it
  at the repository root is outside this package's boundary.
- Error pages for the `TF-Axxx` codes listed in
  `twinflow.api.problems.PROBLEMS`. The problem document's `type` points at
  them, and until they exist that link is a 404.
