"""The device registry: what the fleet knows about each device, projected from events.

docs/design/iot-fleet.md 3.3 and 3.4. Config declares a device as a
`DeviceSpec`. Everything else the registry knows it learned from an event,
and a `DeviceRecord` is the result of applying those events in order. The
same events give the same records, so a registry can be thrown away and
rebuilt from the log, and a checkpoint is a shortcut and not a second source.

Events are applied in the canonical total order `(sim_ts, producer_id, seq)`
(D-07). `apply` refuses an event that sorts at or before the last one, and
`replay` sorts a batch before applying it.

The lifecycle is the registry's own, and it is not the device agent's
connection state:

    unprovisioned -> enrolled -> healthy <-> degraded -> failed
    any state -> quarantined, any state -> retired

`healthy` and `degraded` are separated by a hysteresis band and a dwell time,
so a score sitting on a threshold does not flap (INV-HS-6). Three choices
here go past what 3.4 states, and each is the narrow reading:

- A device leaves `failed` the way it leaves `degraded`: its score holds at
  or above `recovered_above` for the dwell time.
- `quarantined` is left only by retiring the device.
- An enrolled device becomes `healthy` at its first score, unless that score
  fails it.

The registry reads these subjects: `fleet.device.enrolled.v1`,
`fleet.cert.issued.v1`, `fleet.cert.renewed.v1`, `fleet.cert.revoked.v1`,
`fleet.health.scored.v1`, `fleet.compliance.violation.v1`,
`iot.device.boot.v1`, `iot.device.state.v1`, `iot.device.hold.v1`,
`iot.device.buffer.v1`, and `iot.device.config.reported.v1`. It also reads
`fleet.device.retired.v1`, the operator action of 3.4, which the schema
inventory of 4.10 does not list yet. The `updating` flag is set by the OTA
events of 4.7, which nothing publishes yet, so it stays false.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from twinflow.fleet.health import HealthConfig, HealthScore

LifecycleState = Literal[
    "unprovisioned", "enrolled", "healthy", "degraded", "failed", "quarantined", "retired"
]

#: A mode this severe fails the device whatever its score (3.4).
FAILING_SEVERITY = 9

_ID = r"^[a-z0-9][a-z0-9-]{2,63}$"


class RegistryError(ValueError):
    """An event or a spec the registry cannot apply."""


class DeviceSpec(BaseModel):
    """A device as config declares it (3.3)."""

    model_config = ConfigDict(frozen=True)

    device_id: str = Field(pattern=_ID)
    edge_node_id: str = Field(pattern=_ID)
    type_id: str = Field(min_length=1)
    serial: str = Field(min_length=1)
    hardware_rev: str = ""
    uns_path: str = Field(min_length=1)
    edge_tier: int = Field(default=0, ge=0, le=3)
    physical: bool = False
    desired_config_hash: str | None = None


class DeviceRecord(BaseModel):
    """A device as the registry projects it: the spec, then what events said."""

    model_config = ConfigDict(frozen=True)

    device_id: str
    edge_node_id: str
    type_id: str
    serial: str
    hardware_rev: str
    uns_path: str
    edge_tier: int
    physical: bool
    firmware_version: str | None = None
    firmware_hash: str | None = None
    ota_slot: Literal["a", "b"] | None = None
    cert_fingerprint: str | None = None
    cert_not_after: float | None = None
    cert_revoked: bool = False
    lifecycle_state: LifecycleState = "unprovisioned"
    updating: bool = False
    hold_until: float | None = None
    health_score: float | None = None
    desired_config_hash: str | None = None
    reported_config_hash: str | None = None
    reported_version: int | None = None
    last_seen: float | None = None
    boot_count: int = 0
    crash_loop_count: int = 0
    brownout_count: int = 0
    sf_dropped_records: int = 0
    # Projection metadata.
    events_applied: int = 0
    lifecycle_transitions: int = 0
    #: The state a sustained score is moving the device toward, and since when.
    pending_state: LifecycleState | None = None
    pending_since: float | None = None

    @property
    def config_drift(self) -> bool:
        """Whether the device reports a config other than the one wanted."""
        return (
            self.desired_config_hash is not None
            and self.reported_config_hash is not None
            and self.desired_config_hash != self.reported_config_hash
        )

    def held(self, now: float) -> bool:
        """Whether the device is holding off reconnecting at `now`."""
        return self.hold_until is not None and now < self.hold_until


# Events.


class _Event(BaseModel):
    model_config = ConfigDict(frozen=True)

    sim_ts: float
    producer_id: str = Field(min_length=1)
    seq: int = Field(ge=0)
    device_id: str

    @property
    def order(self) -> tuple[float, str, int]:
        return (self.sim_ts, self.producer_id, self.seq)


class DeviceEnrolled(_Event):
    subject: Literal["fleet.device.enrolled.v1"] = "fleet.device.enrolled.v1"
    serial: str
    cert_fingerprint: str
    uns_path: str
    edge_node_id: str
    assigned_by_policy: str = ""


class CertIssued(_Event):
    subject: Literal["fleet.cert.issued.v1"] = "fleet.cert.issued.v1"
    fingerprint: str
    not_before: float
    not_after: float


class CertRenewed(_Event):
    subject: Literal["fleet.cert.renewed.v1"] = "fleet.cert.renewed.v1"
    old_fingerprint: str
    fingerprint: str
    not_before: float
    not_after: float


class CertRevoked(_Event):
    subject: Literal["fleet.cert.revoked.v1"] = "fleet.cert.revoked.v1"
    fingerprint: str
    reason: str
    crl_version: int = 0


class HealthScored(_Event):
    subject: Literal["fleet.health.scored.v1"] = "fleet.health.scored.v1"
    score: HealthScore


class ComplianceViolation(_Event):
    subject: Literal["fleet.compliance.violation.v1"] = "fleet.compliance.violation.v1"
    rule_id: str
    path: str
    severity: int = Field(ge=1, le=10)
    remediation: str


class DeviceRetired(_Event):
    subject: Literal["fleet.device.retired.v1"] = "fleet.device.retired.v1"
    retired_by: str


class DeviceBooted(_Event):
    subject: Literal["iot.device.boot.v1"] = "iot.device.boot.v1"
    reset_reason: str
    #: How long the device had been up when it reset, seconds. None when
    #: the device reports none, as on its first boot.
    uptime_before_reset_s: float | None = Field(default=None, ge=0)
    boot_count: int = Field(ge=0)
    crash_loop_count: int = Field(ge=0)
    brownout_count: int = Field(ge=0)
    #: The low-water mark of the heap before the reset, bytes. None when
    #: the device reports none.
    free_heap_min_bytes: int | None = Field(default=None, ge=0)
    firmware_version: str
    firmware_hash: str
    ota_slot: Literal["a", "b"]


class DeviceStateChanged(_Event):
    subject: Literal["iot.device.state.v1"] = "iot.device.state.v1"
    from_state: str
    to_state: str
    reason: str


class DeviceHeld(_Event):
    subject: Literal["iot.device.hold.v1"] = "iot.device.hold.v1"
    consecutive_failures: int = Field(ge=0)
    hold_until_sim_ts: float


class DeviceBufferReported(_Event):
    subject: Literal["iot.device.buffer.v1"] = "iot.device.buffer.v1"
    buffered_records: int = Field(ge=0)
    dropped_records_total: int = Field(ge=0)


class DeviceConfigReported(_Event):
    subject: Literal["iot.device.config.reported.v1"] = "iot.device.config.reported.v1"
    reported_version: int = Field(ge=0)
    config_hash: str


RegistryEvent = Annotated[
    DeviceEnrolled
    | CertIssued
    | CertRenewed
    | CertRevoked
    | HealthScored
    | ComplianceViolation
    | DeviceRetired
    | DeviceBooted
    | DeviceStateChanged
    | DeviceHeld
    | DeviceBufferReported
    | DeviceConfigReported,
    Field(discriminator="subject"),
]

#: The remediation of a compliance violation that quarantines its device.
QUARANTINE = "quarantine"
#: The state-change reason that marks two sessions on one client id (5.9).
DUPLICATE_CLIENT_ID = "duplicate_client_id"


class RegistryCheckpoint(BaseModel):
    """A registry at one instant, so a replay can start after it."""

    model_config = ConfigDict(frozen=True)

    records: tuple[DeviceRecord, ...]
    last_order: tuple[float, str, int] | None


class DeviceRegistry:
    """The event-sourced projection over `iot.device.*` and `fleet.*` events."""

    def __init__(self, specs: Sequence[DeviceSpec], *, config: HealthConfig | None = None) -> None:
        self.config = config or HealthConfig()
        self._records: dict[str, DeviceRecord] = {}
        self._last_order: tuple[float, str, int] | None = None
        for spec in sorted(specs, key=lambda s: s.device_id):
            if spec.device_id in self._records:
                raise RegistryError(f"device id {spec.device_id!r} is declared twice")
            self._records[spec.device_id] = DeviceRecord(**spec.model_dump())
        for name in ("serial", "uns_path"):
            values = [getattr(record, name) for record in self._records.values()]
            repeated = sorted({value for value in values if values.count(value) > 1})
            if repeated:
                raise RegistryError(f"{name} must be unique in the fleet, repeated: {repeated}")

    # -- reads ----------------------------------------------------------------

    def get(self, device_id: str) -> DeviceRecord:
        try:
            return self._records[device_id]
        except KeyError:
            raise RegistryError(f"device {device_id!r} is not in the registry") from None

    def records(self) -> tuple[DeviceRecord, ...]:
        """Every record, sorted by device id."""
        return tuple(self._records[device_id] for device_id in sorted(self._records))

    def in_state(self, state: LifecycleState) -> tuple[DeviceRecord, ...]:
        return tuple(record for record in self.records() if record.lifecycle_state == state)

    def checkpoint(self) -> RegistryCheckpoint:
        return RegistryCheckpoint(records=self.records(), last_order=self._last_order)

    @classmethod
    def restore(
        cls, checkpoint: RegistryCheckpoint, *, config: HealthConfig | None = None
    ) -> DeviceRegistry:
        registry = cls((), config=config)
        registry._records = {record.device_id: record for record in checkpoint.records}
        registry._last_order = checkpoint.last_order
        return registry

    # -- writes ---------------------------------------------------------------

    def replay(self, events: Iterable[RegistryEvent]) -> None:
        """Apply a batch in the canonical total order."""
        for event in sorted(events, key=lambda e: e.order):
            self.apply(event)

    def apply(self, event: RegistryEvent) -> DeviceRecord:
        """Apply one event and return the record it left."""
        if self._last_order is not None and event.order <= self._last_order:
            raise RegistryError(
                f"{event.subject} at {event.order} does not sort after the last applied "
                f"event at {self._last_order}"
            )
        record = self.get(event.device_id)
        updated = self._project(record, event)
        if updated.lifecycle_state != record.lifecycle_state:
            updated = updated.model_copy(
                update={"lifecycle_transitions": record.lifecycle_transitions + 1}
            )
        updated = updated.model_copy(update={"events_applied": record.events_applied + 1})
        self._records[event.device_id] = updated
        self._last_order = event.order
        return updated

    def _project(self, record: DeviceRecord, event: RegistryEvent) -> DeviceRecord:
        if record.lifecycle_state == "retired":
            # A retired device keeps its last record. A late event from it is
            # counted and changes nothing.
            return record
        if isinstance(event, DeviceRetired):
            return record.model_copy(
                update={
                    "lifecycle_state": "retired",
                    "cert_revoked": record.cert_fingerprint is not None,
                    "pending_state": None,
                    "pending_since": None,
                }
            )
        if isinstance(event, DeviceEnrolled):
            return self._enroll(record, event)
        if isinstance(event, CertIssued | CertRenewed):
            return record.model_copy(
                update={
                    "cert_fingerprint": event.fingerprint,
                    "cert_not_after": event.not_after,
                    "cert_revoked": False,
                }
            )
        if isinstance(event, CertRevoked):
            if event.fingerprint != record.cert_fingerprint:
                # A revocation of a certificate the device no longer holds.
                return record
            return _quarantined(record.model_copy(update={"cert_revoked": True}))
        if isinstance(event, ComplianceViolation):
            return _quarantined(record) if event.remediation == QUARANTINE else record
        if isinstance(event, HealthScored):
            return self._score(record, event)
        seen = record.model_copy(update={"last_seen": event.sim_ts})
        if isinstance(event, DeviceBooted):
            return seen.model_copy(
                update={
                    "boot_count": max(record.boot_count, event.boot_count),
                    "crash_loop_count": max(record.crash_loop_count, event.crash_loop_count),
                    "brownout_count": max(record.brownout_count, event.brownout_count),
                    "firmware_version": event.firmware_version,
                    "firmware_hash": event.firmware_hash,
                    "ota_slot": event.ota_slot,
                }
            )
        if isinstance(event, DeviceStateChanged):
            return _quarantined(seen) if event.reason == DUPLICATE_CLIENT_ID else seen
        if isinstance(event, DeviceHeld):
            return seen.model_copy(update={"hold_until": event.hold_until_sim_ts})
        if isinstance(event, DeviceBufferReported):
            return seen.model_copy(
                update={
                    "sf_dropped_records": max(
                        record.sf_dropped_records, event.dropped_records_total
                    )
                }
            )
        return seen.model_copy(
            update={
                "reported_config_hash": event.config_hash,
                "reported_version": event.reported_version,
            }
        )

    @staticmethod
    def _enroll(record: DeviceRecord, event: DeviceEnrolled) -> DeviceRecord:
        if event.serial != record.serial:
            raise RegistryError(
                f"device {record.device_id!r} was declared with serial {record.serial!r} "
                f"and enrolled with {event.serial!r}"
            )
        update: dict[str, object] = {"cert_fingerprint": event.cert_fingerprint}
        if record.lifecycle_state == "unprovisioned":
            update["lifecycle_state"] = "enrolled"
        return record.model_copy(update=update)

    def _score(self, record: DeviceRecord, event: HealthScored) -> DeviceRecord:
        score = event.score.health_score
        scored = record.model_copy(update={"health_score": score})
        state = record.lifecycle_state
        if state in ("unprovisioned", "quarantined"):
            return scored
        config = self.config
        if score < config.failed_below or event.score.max_severity >= FAILING_SEVERITY:
            return scored.model_copy(
                update={"lifecycle_state": "failed", "pending_state": None, "pending_since": None}
            )
        if state == "enrolled":
            return scored.model_copy(update={"lifecycle_state": "healthy"})
        if state == "healthy":
            target: LifecycleState | None = "degraded" if score < config.degraded_below else None
        else:
            target = "healthy" if score >= config.recovered_above else None
        if target is None:
            return scored.model_copy(update={"pending_state": None, "pending_since": None})
        if record.pending_state != target or record.pending_since is None:
            return scored.model_copy(
                update={"pending_state": target, "pending_since": event.sim_ts}
            )
        if event.sim_ts - record.pending_since >= config.dwell_s:
            return scored.model_copy(
                update={"lifecycle_state": target, "pending_state": None, "pending_since": None}
            )
        return scored


def _quarantined(record: DeviceRecord) -> DeviceRecord:
    return record.model_copy(
        update={"lifecycle_state": "quarantined", "pending_state": None, "pending_since": None}
    )
