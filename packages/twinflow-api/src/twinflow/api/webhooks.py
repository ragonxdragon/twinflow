"""Webhook delivery: the signature, the retries, and the dead-letter store.

docs/design/foundations.md 5.13. A subscription names a URL and the subjects it
wants. The dispatcher sends each matching event to it, signs every request,
retries a failed one, and keeps what it could not deliver:

    offer     an event from the broker; each matching subscription gets a first try
    run_due   the retries whose time has come
    attempts  one record per try, the payload of `webhook_delivery_attempted` v1.0
    dead_letters   the events of one subscription that used up `max_attempts`

`DeliveryEvents` puts each try in an envelope, ready for the event log.

Delivery is at least once, with the event id as the idempotency key. An event
the broker hands over again is ignored for a subscription that already has it,
so a broker that replays after a restart causes no second delivery. A consumer
can still see one event twice, when it took the request and its answer was
lost, and it removes the repeat by the event id.

The signature is `X-Twinflow-Signature: t=<unix_seconds>,v1=<hex>`, where the
hex is HMAC-SHA256 of the timestamp, a dot, and the body. `verify_webhook` is
the consumer's side, with the 300 second tolerance of the design.

Time is sim ticks. No call here reads a wall clock. The dispatcher runs each
retry at the tick it fell due, however late `run_due` is called, so the record
of attempts does not depend on how often a caller polls. The timestamp in a
signature is the sim epoch plus the whole seconds of the try's tick.

The jitter of a retry is one draw from the stream `kernel.webhook.jitter`,
which `webhook_jitter` opens. The same seed gives the same delays.

The design leaves these open, and this module chooses:

- The delay before the retry after failed try `n` is `raw * u`, with `u` the
  draw. `raw` is `base_delay_s` for `fixed`, `base_delay_s * n` for `linear`,
  and `base_delay_s * 2 ** (n - 1)` for `exponential`, cut at `max_delay_s`.
  This is the full-jitter form that docs/design/iot-fleet.md 5.8 chooses for
  a device's reconnects, with its source. Section 5.13 names the three shapes
  and no formula, no base and no cap. A retry waits one tick at the least.
- A subject glob is shell style, matched by `fnmatch.fnmatchcase` against the
  event's CloudEvents `type`.
- The outcome of a try is `delivered` for a 2xx answer inside the timeout,
  `failed` when a retry is scheduled, and `dropped` for the last failed try,
  which is the one that writes the dead letter.
- The request also carries `X-Twinflow-Event-Id`, so a consumer can remove a
  repeat without parsing the body. `Content-Type` is `application/json`. The
  media type of the CloudEvents HTTP binding is not applied, because that
  binding was not read.
- The transport is a port. An `OSError` from it counts as no answer. Any
  other error reaches the caller and leaves the try queued.
- A secret is resolved once, when its subscription is added.
- `webhook_delivery_attempted` is itself sent to no subscription. Each delivery
  of one makes another, so a subscription to `twinflow.*` would never fall
  silent. A subscription that names it outright is refused.
- The delivery events are published under the producer id `api`, with a
  sequence from 0. The event delivered is the `twinflowcausationid`.
- A `filter` reads the `data` of the envelope, in the grammar of
  `twinflow.api.webhook_filter`. An event it cannot judge is not sent, and
  `unjudged` counts it.

With a `WebhookJournal`, the dispatcher writes each step to a file before it
acts on it, and a dispatcher built on that file goes on where the last one
stopped: the same retries at the same ticks, the same dead letters, the next
draw of the jitter stream. A process that stops after a request went out and
before its try was written sends that request again. That is the "at least" in
at least once, and the consumer removes the repeat by the event id.

The routes under `/api/v1/webhooks` are in `twinflow.api.app`.

Not built: a transport that sends over HTTP, and a change of secret while the
dispatcher runs. The
`http` rule for tiers, `TF-C210`, belongs to the config loader.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import heapq
import hmac
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from twinflow.api.webhook_filter import WebhookFilter
from twinflow.api.webhook_journal import WebhookJournal
from twinflow.kernel import DEFAULT_TICK_HZ
from twinflow.rng import generator_for
from twinflow.schemas import Envelope, canonical_bytes

SIGNATURE_HEADER = "X-Twinflow-Signature"
EVENT_ID_HEADER = "X-Twinflow-Event-Id"

#: How far a signature's timestamp may sit from the consumer's clock, in seconds.
SIGNATURE_TOLERANCE_S = 300

#: The RNG stream every retry's jitter is drawn from.
WEBHOOK_JITTER_STREAM = "kernel.webhook.jitter"

#: The CloudEvents `type` of the event each try leaves.
WEBHOOK_DELIVERY_SUBJECT = "twinflow.integration.webhook_delivery_attempted"

_DELIVERY_DATASCHEMA = "twinflow:schemas/integration/webhook_delivery_attempted/v1.json"
_DELIVERY_SOURCE = "/twinflow/api/webhooks"
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

BackoffShape = Literal["fixed", "linear", "exponential"]

DeliveryOutcome = Literal["delivered", "failed", "dropped"]

_SLUG = r"^[a-z0-9][a-z0-9-]{0,62}$"
_SECRET_REF = re.compile(r"^(env|file|k8s):.+$")

_Name = Annotated[str, Field(min_length=1)]


class WebhookError(ValueError):
    """A subscription, an event, or a time the webhook dispatcher cannot honor."""


class WebhookSignatureError(WebhookError):
    """A signature header that does not verify."""


def hmac_sha256_hex(key: bytes, data: bytes) -> str:
    """HMAC-SHA256 of `data` under `key`, as lowercase hex."""
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def sign_webhook(secret: bytes, body: bytes, *, timestamp: int) -> str:
    """The value of the signature header for `body` sent at `timestamp` unix seconds."""
    if not secret:
        raise WebhookError("the signing secret is empty")
    if timestamp < 0:
        raise WebhookError(f"timestamp {timestamp} is before the unix epoch")
    signed = str(timestamp).encode("ascii") + b"." + body
    return f"t={timestamp},v1={hmac_sha256_hex(secret, signed)}"


def verify_webhook(
    header: str,
    secret: bytes,
    body: bytes,
    *,
    now: int,
    tolerance_s: int = SIGNATURE_TOLERANCE_S,
) -> int:
    """Check a signature header as a consumer does, and return its timestamp.

    `now` is the consumer's clock in unix seconds. The header may carry more
    than one `v1` value, and one match is enough.
    """
    timestamp: int | None = None
    candidates: list[str] = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t" and value.isascii() and value.isdigit():
            timestamp = int(value)
        elif name == "v1":
            candidates.append(value)
    if timestamp is None or not candidates:
        raise WebhookSignatureError("the header carries no timestamp or no v1 signature")
    if abs(now - timestamp) > tolerance_s:
        raise WebhookSignatureError(
            f"the timestamp is {abs(now - timestamp)} s from now, outside the "
            f"{tolerance_s} s tolerance"
        )
    expected = sign_webhook(secret, body, timestamp=timestamp).partition("v1=")[2]
    if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
        raise WebhookSignatureError("no v1 signature matches the body under this secret")
    return timestamp


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DeliveryPolicy(_Frozen):
    """How one subscription is retried."""

    max_attempts: int = Field(default=6, ge=1, le=20)
    backoff: BackoffShape = "exponential"
    timeout_s: float = Field(default=5.0, ge=0.1, le=60.0)
    base_delay_s: float = Field(default=1.0, gt=0, le=3600.0)
    max_delay_s: float = Field(default=3600.0, gt=0, le=86_400.0)

    @model_validator(mode="after")
    def _base_within_cap(self) -> DeliveryPolicy:
        if self.base_delay_s > self.max_delay_s:
            raise ValueError(
                f"base_delay_s {self.base_delay_s} is above max_delay_s {self.max_delay_s}"
            )
        return self


def backoff_delay_s(policy: DeliveryPolicy, failed_attempt: int, draw: float) -> float:
    """Seconds to wait after failed try `failed_attempt`, with `draw` in [0, 1)."""
    if failed_attempt < 1:
        raise WebhookError(f"failed_attempt {failed_attempt} is below 1")
    if not 0.0 <= draw < 1.0:
        raise WebhookError(f"the jitter draw {draw} is outside [0, 1)")
    if policy.backoff == "fixed":
        raw = policy.base_delay_s
    elif policy.backoff == "linear":
        raw = policy.base_delay_s * failed_attempt
    else:
        raw = policy.base_delay_s * 2.0 ** (failed_attempt - 1)
    return min(raw, policy.max_delay_s) * draw


class WebhookSubscription(_Frozen):
    """One consumer: where it listens, what it wants, and how it is retried."""

    # A literal secret in `secret_ref` must not travel on in the error text.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    id: str = Field(pattern=_SLUG)
    url: str
    subjects: tuple[_Name, ...] = Field(min_length=1)
    filter: str | None = None
    secret_ref: str
    delivery: DeliveryPolicy = DeliveryPolicy()

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("url is not an http or https address with a host")
        if parts.username is not None or parts.password is not None:
            raise ValueError("url carries a user name or a password, and neither is sent")
        return value

    @field_validator("filter")
    @classmethod
    def _filter_parses(cls, value: str | None) -> str | None:
        if value is not None:
            WebhookFilter(value)
        return value

    @field_validator("secret_ref")
    @classmethod
    def _reference_not_literal(cls, value: str) -> str:
        if _SECRET_REF.match(value) is None:
            raise ValueError(
                "TF-C211: secret_ref is not an env:, file: or k8s: reference; a literal "
                "secret in config is a leak"
            )
        return value

    def matches(self, subject: str) -> bool:
        """Whether any of the subscription's globs matches `subject`."""
        return any(fnmatch.fnmatchcase(subject, glob) for glob in self.subjects)


class WebhookEvent(_Frozen):
    """What the dispatcher needs of an event: its id, its subject, and the bytes to send.

    `data` is the payload a filter reads. An event built without one passes no
    filter, and goes to every matching subscription that has none.
    """

    event_id: _Name
    subject: _Name
    body: bytes
    data: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_envelope(cls, envelope: Envelope) -> WebhookEvent:
        """The envelope as canonical JSON, under its CloudEvents `id` and `type`."""
        payload = envelope.model_dump(mode="json", exclude_none=True)
        return cls(
            event_id=envelope.id,
            subject=envelope.type,
            body=canonical_bytes(payload),
            data=envelope.data,
        )


class WebhookRequest(_Frozen):
    """One try, as the transport receives it."""

    subscription_id: str
    event_id: str
    attempt_number: int
    url: str
    headers: dict[str, str]
    body: bytes
    timeout_ticks: int
    at_ticks: int


class WebhookResponse(_Frozen):
    """What came back. A `status_code` of None is no answer at all."""

    status_code: int | None = Field(default=None, ge=100, le=599)
    latency_ticks: int = Field(default=0, ge=0)


class WebhookTransport(Protocol):
    """The port a try leaves through."""

    def send(self, request: WebhookRequest) -> WebhookResponse:
        """Send one request and report the answer and how long it took."""
        ...


class DeliveryAttempt(_Frozen):
    """One try. `payload` is the body of `webhook_delivery_attempted` v1.0."""

    sim_ts: int
    subscription_id: str
    event_id: str
    attempt_number: int = Field(ge=1)
    outcome: DeliveryOutcome
    status_code: int | None
    latency_ticks: int = Field(ge=0)
    next_retry_sim_ts: int | None

    def payload(self) -> dict[str, object]:
        """The seven fields of the event, without the tick the envelope carries."""
        return self.model_dump(exclude={"sim_ts"})


class DeadLetter(_Frozen):
    """An event one subscription did not take in `max_attempts` tries."""

    subscription_id: str
    event_id: str
    subject: str
    body: bytes
    attempts: int
    first_attempt_sim_ts: int
    last_attempt_sim_ts: int
    last_status_code: int | None


def webhook_secrets(environ: Mapping[str, str]) -> Callable[[str], bytes]:
    """A resolver of `env:WEBHOOK_SECRET_*` references, over the mapping it is given.

    A subscription can arrive over HTTP, and its reference with it. Any other
    name is refused, so no caller has the process sign with a variable that is
    not a webhook secret. `file:` and `k8s:` references are refused as not built.
    """

    def resolve(reference: str) -> bytes:
        if not reference.startswith("env:WEBHOOK_SECRET_"):
            raise WebhookError(
                "secret_ref does not start with env:WEBHOOK_SECRET_, the one kind of "
                "reference this resolver reads"
            )
        return environ.get(reference.removeprefix("env:"), "").encode("utf-8")

    return resolve


def webhook_jitter(*, base_seed: int, replication_index: int = 0) -> Callable[[], float]:
    """Open the jitter stream and return a function that gives its next draw in [0, 1)."""
    generator = generator_for(
        WEBHOOK_JITTER_STREAM, base_seed=base_seed, replication_index=replication_index
    )

    def draw() -> float:
        return float(generator.random())

    return draw


class _Pending:
    __slots__ = ("attempts_made", "due_ticks", "event", "first_attempt_ticks")

    def __init__(self, event: WebhookEvent, first_attempt_ticks: int) -> None:
        self.event = event
        self.attempts_made = 0
        self.first_attempt_ticks = first_attempt_ticks
        self.due_ticks = first_attempt_ticks


_Key = tuple[str, str]


class WebhookDispatcher:
    """Sends each event to every subscription that wants it, and retries what fails."""

    def __init__(
        self,
        subscriptions: Sequence[WebhookSubscription],
        *,
        transport: WebhookTransport,
        secrets: Callable[[str], bytes],
        jitter: Callable[[], float],
        sim_epoch_unix_s: int = 0,
        tick_hz: int = DEFAULT_TICK_HZ,
        known_subjects: Sequence[str] | None = None,
        journal: WebhookJournal | None = None,
    ) -> None:
        if tick_hz < 1:
            raise WebhookError(f"tick_hz {tick_hz} is below 1")
        if sim_epoch_unix_s < 0:
            raise WebhookError(f"sim_epoch_unix_s {sim_epoch_unix_s} is before the unix epoch")
        self._subscriptions: dict[str, WebhookSubscription] = {}
        self._secret_of: dict[str, bytes] = {}
        self._filter_of: dict[str, WebhookFilter] = {}
        self._unjudged: Counter[str] = Counter()
        self._transport = transport
        self._jitter = jitter
        self._epoch = sim_epoch_unix_s
        self._tick_hz = tick_hz
        self._now = 0
        self._status: dict[_Key, Literal["pending", "delivered", "dead"]] = {}
        self._pending: dict[_Key, _Pending] = {}
        self._queue: list[tuple[int, str, str]] = []
        self._attempts: list[DeliveryAttempt] = []
        self._dead: dict[str, list[DeadLetter]] = {}
        self._duplicates_ignored = 0
        self._secrets = secrets
        self._known_subjects = None if known_subjects is None else tuple(known_subjects)
        for subscription in subscriptions:
            if subscription.id in self._subscriptions:
                raise WebhookError(f"subscription id {subscription.id!r} is used twice")
            self._add(subscription, self._checked(subscription))
        self._configured = frozenset(self._subscriptions)
        self._journal = journal
        if journal is not None:
            self._restore(journal.records)

    def _checked(self, subscription: WebhookSubscription) -> bytes:
        """Refuse a subscription this dispatcher cannot serve, and return its secret."""
        if WEBHOOK_DELIVERY_SUBJECT in subscription.subjects:
            raise WebhookError(
                f"subscription {subscription.id!r} asks for {WEBHOOK_DELIVERY_SUBJECT}, "
                f"and each delivery of one would make another"
            )
        if self._known_subjects is not None:
            for glob in subscription.subjects:
                if not any(fnmatch.fnmatchcase(name, glob) for name in self._known_subjects):
                    raise WebhookError(
                        f"TF-C122: subject glob {glob!r} of subscription "
                        f"{subscription.id!r} matches no registered subject"
                    )
        secret = self._secrets(subscription.secret_ref)
        if not secret:
            raise WebhookError(
                f"the secret of subscription {subscription.id!r} resolved to nothing"
            )
        return secret

    def _add(self, subscription: WebhookSubscription, secret: bytes) -> None:
        name = subscription.id
        self._subscriptions = dict(sorted([*self._subscriptions.items(), (name, subscription)]))
        self._secret_of[name] = secret
        if subscription.filter is not None:
            self._filter_of[name] = WebhookFilter(subscription.filter)
        self._dead.setdefault(name, [])

    def _forget(self, name: str) -> None:
        """Drop a subscription with its waiting deliveries and its dead letters."""
        self._subscriptions.pop(name, None)
        self._secret_of.pop(name, None)
        self._filter_of.pop(name, None)
        self._dead.pop(name, None)
        self._unjudged.pop(name, None)
        self._status = {key: state for key, state in self._status.items() if key[0] != name}
        self._pending = {key: each for key, each in self._pending.items() if key[0] != name}
        self._rebuild_queue()

    def _rebuild_queue(self) -> None:
        self._queue = [(each.due_ticks, *key) for key, each in self._pending.items()]
        heapq.heapify(self._queue)

    def is_configured(self, subscription_id: str) -> bool:
        """Whether the dispatcher was built with this subscription."""
        return subscription_id in self._configured

    def subscribe(self, subscription: WebhookSubscription) -> None:
        """Add a subscription. It gets the events offered from here on."""
        if subscription.id in self._subscriptions:
            raise WebhookError(f"subscription id {subscription.id!r} is used twice")
        secret = self._checked(subscription)
        self._write("subscribed", subscription=subscription.model_dump(mode="json"))
        self._add(subscription, secret)

    def unsubscribe(self, subscription_id: str) -> None:
        """Remove a subscription, its waiting retries, and its dead letters.

        Its tries stay in `attempts`. A subscription the dispatcher was built
        with is refused: it would be back at the next start.
        """
        if subscription_id not in self._subscriptions:
            raise WebhookError(f"subscription {subscription_id!r} is not configured")
        if subscription_id in self._configured:
            raise WebhookError(
                f"subscription {subscription_id!r} comes from the configuration, so the "
                f"configuration is where it is removed"
            )
        self._write("unsubscribed", subscription_id=subscription_id)
        self._forget(subscription_id)

    @property
    def now_ticks(self) -> int:
        """The latest tick given. After a restore, the latest tick in the journal."""
        return self._now

    def _write(self, kind: str, **fields: Any) -> None:
        if self._journal is not None:
            self._journal.append({"kind": kind, **fields})

    def _restore(self, records: Sequence[Mapping[str, Any]]) -> None:
        """Apply the records of a journal, in order, without sending anything."""
        for record in records:
            kind = record["kind"]
            if kind == "subscribed":
                subscription = WebhookSubscription.model_validate(record["subscription"])
                # The configuration wins an id it shares with an added subscription.
                if subscription.id not in self._configured:
                    self._add(subscription, b"")
            elif kind == "unsubscribed":
                name = record["subscription_id"]
                kept = self._subscriptions[name] if name in self._configured else None
                secret = self._secret_of.get(name, b"")
                self._forget(name)
                if kept is not None:
                    self._add(kept, secret)
            elif kind == "offered":
                event = WebhookEvent(
                    event_id=record["event_id"],
                    subject=record["subject"],
                    body=base64.b64decode(record["body_b64"]),
                )
                self._now = max(self._now, record["at_ticks"])
                self._take(event, record["subscription_ids"], record["at_ticks"])
            elif kind == "tried":
                attempt = DeliveryAttempt.model_validate(record["attempt"])
                self._now = max(self._now, attempt.sim_ts)
                if attempt.outcome == "failed":
                    # The try drew once, so the stream goes on from the draw after it.
                    self._jitter()
                self._record(attempt)
            else:
                raise WebhookError(f"the journal has a record of unknown kind {kind!r}")
        # A secret is resolved for what is left, so one that went with its
        # subscription does not stop the start.
        for name, subscription in self._subscriptions.items():
            if name not in self._configured:
                self._secret_of[name] = self._checked(subscription)
        for name in sorted({key[0] for key in self._status} - set(self._subscriptions)):
            self._write("unsubscribed", subscription_id=name)
            self._forget(name)
        self._rebuild_queue()

    @property
    def subscriptions(self) -> tuple[WebhookSubscription, ...]:
        """The subscriptions, in id order."""
        return tuple(self._subscriptions.values())

    @property
    def attempts(self) -> tuple[DeliveryAttempt, ...]:
        """Every try so far, in the order it ran."""
        return tuple(self._attempts)

    def attempts_since(self, count: int) -> tuple[DeliveryAttempt, ...]:
        """The tries after the first `count`, in the order they ran."""
        return tuple(self._attempts[count:])

    @property
    def sim_epoch_unix_s(self) -> int:
        """The unix second sim tick 0 stands for."""
        return self._epoch

    @property
    def tick_hz(self) -> int:
        """Sim ticks in one second."""
        return self._tick_hz

    @property
    def pending_count(self) -> int:
        """Deliveries with a retry still scheduled."""
        return len(self._pending)

    @property
    def duplicates_ignored(self) -> int:
        """Offers of an event a subscription already had."""
        return self._duplicates_ignored

    @property
    def next_due_ticks(self) -> int | None:
        """The tick of the earliest scheduled retry, or None when nothing waits."""
        return self._queue[0][0] if self._queue else None

    def unjudged(self, subscription_id: str) -> int:
        """Offers of a matching subject the subscription's filter could not judge.

        A field the payload does not carry is the usual cause, so a count that
        grows with every event points at a misspelled filter.
        """
        if subscription_id not in self._subscriptions:
            raise WebhookError(f"subscription {subscription_id!r} is not configured")
        return self._unjudged[subscription_id]

    def status(self, subscription_id: str, event_id: str) -> str | None:
        """`pending`, `delivered` or `dead`, or None for an event never matched to it."""
        return self._status.get((subscription_id, event_id))

    def dead_letters(self, subscription_id: str) -> tuple[DeadLetter, ...]:
        """The dead letters of one subscription, oldest first."""
        if subscription_id not in self._dead:
            raise WebhookError(f"subscription {subscription_id!r} is not configured")
        return tuple(self._dead[subscription_id])

    def offer(self, event: WebhookEvent, *, now_ticks: int) -> tuple[DeliveryAttempt, ...]:
        """Take one event from the broker at `now_ticks`.

        Retries due by then run first. Each subscription that matches and does
        not already have the event then gets its first try at `now_ticks`.
        Returns the tries this call made. The dispatcher's own delivery event
        goes to no subscription.
        """
        self._advance(now_ticks)
        before = len(self._attempts)
        self._drain(now_ticks)
        if event.subject == WEBHOOK_DELIVERY_SUBJECT:
            return tuple(self._attempts[before:])
        takers = []
        for subscription in self._subscriptions.values():
            if not self._wants(subscription, event):
                continue
            if (subscription.id, event.event_id) in self._status:
                self._duplicates_ignored += 1
                continue
            takers.append(subscription.id)
        if takers:
            self._write(
                "offered",
                at_ticks=now_ticks,
                event_id=event.event_id,
                subject=event.subject,
                body_b64=base64.b64encode(event.body).decode("ascii"),
                subscription_ids=takers,
            )
            self._take(event, takers, now_ticks)
        self._drain(now_ticks)
        return tuple(self._attempts[before:])

    def _take(self, event: WebhookEvent, subscription_ids: Sequence[str], at_ticks: int) -> None:
        for name in subscription_ids:
            key = (name, event.event_id)
            self._status[key] = "pending"
            self._pending[key] = _Pending(event, at_ticks)
            heapq.heappush(self._queue, (at_ticks, *key))

    def run_due(self, *, now_ticks: int) -> tuple[DeliveryAttempt, ...]:
        """Run every retry due at or before `now_ticks`, each at the tick it fell due."""
        self._advance(now_ticks)
        before = len(self._attempts)
        self._drain(now_ticks)
        return tuple(self._attempts[before:])

    def _wants(self, subscription: WebhookSubscription, event: WebhookEvent) -> bool:
        if not subscription.matches(event.subject):
            return False
        chosen = self._filter_of.get(subscription.id)
        if chosen is None:
            return True
        answer = chosen.accepts(event.data)
        if answer is None:
            self._unjudged[subscription.id] += 1
        return answer is True

    def _advance(self, now_ticks: int) -> None:
        if now_ticks < self._now:
            raise WebhookError(
                f"now_ticks {now_ticks} is before {self._now}, the last tick given; time "
                f"does not run backward"
            )
        self._now = now_ticks

    def _drain(self, until_ticks: int) -> None:
        while self._queue and self._queue[0][0] <= until_ticks:
            entry = heapq.heappop(self._queue)
            try:
                self._try(entry[0], (entry[1], entry[2]))
            except BaseException:
                # A transport that raises leaves the try unmade, so it stays queued.
                heapq.heappush(self._queue, entry)
                raise

    def _try(self, at_ticks: int, key: _Key) -> None:
        subscription = self._subscriptions[key[0]]
        policy = subscription.delivery
        pending = self._pending[key]
        event = pending.event
        attempt_number = pending.attempts_made + 1
        timeout_ticks = max(1, round(policy.timeout_s * self._tick_hz))
        request = WebhookRequest(
            subscription_id=subscription.id,
            event_id=event.event_id,
            attempt_number=attempt_number,
            url=subscription.url,
            headers={
                "Content-Type": "application/json",
                EVENT_ID_HEADER: event.event_id,
                SIGNATURE_HEADER: sign_webhook(
                    self._secret_of[subscription.id],
                    event.body,
                    timestamp=self._epoch + at_ticks // self._tick_hz,
                ),
            },
            body=event.body,
            timeout_ticks=timeout_ticks,
            at_ticks=at_ticks,
        )
        try:
            response = self._transport.send(request)
        except OSError:
            response = WebhookResponse()
        timed_out = response.latency_ticks > timeout_ticks
        status_code = None if timed_out else response.status_code
        latency_ticks = min(response.latency_ticks, timeout_ticks)

        outcome: DeliveryOutcome
        next_retry: int | None = None
        if status_code is not None and 200 <= status_code < 300:
            outcome = "delivered"
        elif attempt_number < policy.max_attempts:
            outcome = "failed"
            delay_s = backoff_delay_s(policy, attempt_number, self._jitter())
            next_retry = at_ticks + latency_ticks + max(1, round(delay_s * self._tick_hz))
        else:
            outcome = "dropped"

        attempt = DeliveryAttempt(
            sim_ts=at_ticks,
            subscription_id=subscription.id,
            event_id=event.event_id,
            attempt_number=attempt_number,
            outcome=outcome,
            status_code=status_code,
            latency_ticks=latency_ticks,
            next_retry_sim_ts=next_retry,
        )
        self._write("tried", attempt=attempt.model_dump(mode="json"))
        self._record(attempt)

    def _record(self, attempt: DeliveryAttempt) -> None:
        """Move one delivery on by one try."""
        key = (attempt.subscription_id, attempt.event_id)
        pending = self._pending[key]
        pending.attempts_made = attempt.attempt_number
        if attempt.next_retry_sim_ts is not None:
            pending.due_ticks = attempt.next_retry_sim_ts
            heapq.heappush(self._queue, (attempt.next_retry_sim_ts, *key))
        else:
            self._status[key] = "delivered" if attempt.outcome == "delivered" else "dead"
            del self._pending[key]
        if attempt.outcome == "dropped":
            self._dead.setdefault(attempt.subscription_id, []).append(
                DeadLetter(
                    subscription_id=attempt.subscription_id,
                    event_id=attempt.event_id,
                    subject=pending.event.subject,
                    body=pending.event.body,
                    attempts=attempt.attempt_number,
                    first_attempt_sim_ts=pending.first_attempt_ticks,
                    last_attempt_sim_ts=attempt.sim_ts,
                    last_status_code=attempt.status_code,
                )
            )
        self._attempts.append(attempt)


class DeliveryEvents:
    """One `webhook_delivery_attempted` envelope for every try of a dispatcher.

    `take` returns the envelopes of the tries made since the last call, so a
    caller appends them to the event log or publishes them, whenever it likes.
    It reads the dispatcher's own record, and a try whose call ended in a
    transport error is in there too. After a restore from a journal,
    `already_taken` is how many of these events the log already has.
    """

    def __init__(
        self, dispatcher: WebhookDispatcher, *, run_id: str, already_taken: int = 0
    ) -> None:
        if not run_id:
            raise WebhookError("run_id is empty")
        if not 0 <= already_taken <= len(dispatcher.attempts):
            raise WebhookError(f"already_taken {already_taken} is not a count of tries made")
        self._dispatcher = dispatcher
        self._run_id = run_id
        self._taken = already_taken

    def take(self) -> tuple[Envelope, ...]:
        """The envelopes of the tries not yet taken, in the order the tries ran."""
        fresh = self._dispatcher.attempts_since(self._taken)
        envelopes = tuple(
            self._envelope(attempt, seq) for seq, attempt in enumerate(fresh, start=self._taken)
        )
        self._taken += len(fresh)
        return envelopes

    def _envelope(self, attempt: DeliveryAttempt, seq: int) -> Envelope:
        whole, rest = divmod(attempt.sim_ts, self._dispatcher.tick_hz)
        since_epoch = timedelta(
            seconds=self._dispatcher.sim_epoch_unix_s + whole,
            microseconds=rest * 1_000_000 // self._dispatcher.tick_hz,
        )
        return Envelope(
            specversion="1.0",
            id=f"{self._run_id}-api-{seq}",
            source=_DELIVERY_SOURCE,
            type=WEBHOOK_DELIVERY_SUBJECT,
            time=_UNIX_EPOCH + since_epoch,
            datacontenttype="application/json",
            subject=attempt.subscription_id,
            dataschema=_DELIVERY_DATASCHEMA,
            twinflowsimts=str(attempt.sim_ts),
            twinflowrunid=self._run_id,
            twinflowproducerid="api",
            twinflowseq=str(seq),
            twinflowcausationid=attempt.event_id,
            data=attempt.payload(),
        )
