"""The alarm manager: a raw finding stream turned into one an operator can read.

docs/design/dashboard-replay.md 2.3 and 5.6.2. Every finding passes through
five decisions, and the manager is the one place each is made:

    key      (rule_id, entity kind, entity id), the identity dedupe and shelving use
    dedupe   a repeat of a key inside the window folds into its row and raises `count`
    chatter  a key that flips between active and clear too often is flagged
    rate     findings in the last ten minutes of sim time, metered per role
    shelf    an operator hides a key for a bounded time, with a reason, and it returns

The state the manager returns holds two laws at construction (section 3.7), so
a state that breaks either cannot be built:

- `V9a`: `totals.ingested` equals the sum of `count` over the rows. Dedupe
  folds a repeat into a row and never drops it.
- `V9b`: every row has one placement, `visible`, `grouped` or `shelved`, and
  the three counts sum to the row count.

Time is the sim time each call carries. It never runs backward: a call with a
`sim_time` before the last one is refused. `shelve` and `unshelve` carry no
time in the design's API, so they act at the last time the manager was given.

The two default thresholds, a target of one finding per ten minutes and a
flood line of ten, are the figures section 5.6.3 attributes to the UK Health
and Safety Executive sheet Better alarm handling (Chemicals Sheet No 6, March
2000), which quotes EEMUA Publication 191 (1999). The design ships them at
confidence tier C, and the standards behind them are unread there and here.

The design leaves these open, and this module chooses:

- The design names a package `twinflow-alarms`. The code is this module, which
  is where work package WP-P3-14 in `roadmap.yaml` places it.
- This package may not import the finding of `twinflow.lss`, so `AlarmFinding`
  carries the fields the manager reads and nothing else. Its `kind` is the
  ten-value enum of section 3.6.
- A key clears through `clear`, which is not an ingest event and adds to no
  count. The first finding on a key is not a transition.
- Dedupe measures from the row's `last_sim_time`, so a steady repeat stays one
  row. A row keeps the most severe severity it has folded. A repeat of the
  same key under another `kind` opens its own row, because the kind picks the
  role.
- The rate counts every ingest event routed to the role, folded or not, and
  leaves out an event whose key is on the shelf when it arrives.
- A role floods when its rate is above the threshold, since the quoted source
  accepts "no more than ten". There is no hysteresis.
- While a role floods, every row routed to it that is not shelved is placed
  `grouped`. Outside a flood `groups` is empty. The design's clause that
  groups also appear "when dedupe fires" defines no group for a single folded
  row, and it is not built.
- A finding under a rule muted in `suppressed_rules` creates no row and is not
  an ingest event. It is counted against its rule in `suppressed_by_design`.
- Only a shelf that expires sets the returned-from-shelf marker. Shelving the
  key again resets it.
- Rows sort by `(severity_rank, chattering, -last_sim_time, finding_id)`. The
  class rank that leads the design's sort key is a presentation ordering
  (section 5.6.4), and `twinflow.dashboard` holds it.

Not built: the operator lifecycle `state` of section 3.6 (acknowledged,
resolved), for which the API of section 2.3 has no call; the evidence window;
publishing `alarm.state.v1`; and reading the config from `dashboard.yaml`.
"""

from __future__ import annotations

import math
import warnings
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AlarmFindingKind = Literal[
    "spc_violation",
    "capability_shortfall",
    "msa_failure",
    "sop_violation",
    "fleet_health",
    "twin_divergence",
    "process_mining_deviation",
    "safety",
    "security",
    "other",
]

#: The ten finding kinds of section 3.6, in the order that section lists them.
ALARM_FINDING_KINDS: tuple[str, ...] = get_args(AlarmFindingKind)

AlarmSeverity = Literal["critical", "high", "medium", "low", "info"]

#: Rank 1 is the most severe, as in the severity table of section 5.12.1.
ALARM_SEVERITY_RANK: dict[str, int] = {
    "critical": 1,
    "high": 2,
    "medium": 3,
    "low": 4,
    "info": 5,
}

AlarmDisplayState = Literal["visible", "grouped", "shelved"]

AlarmGroupField = Literal["entity_ref", "kind", "rule_id"]

ShelfAction = Literal["shelved", "unshelved", "expired"]

#: The rolling window of the rate meter. The rate is a count per ten minutes,
#: so the window is part of the unit and is not a setting.
RATE_WINDOW_SECONDS = 600.0

#: Above this a shelf duration draws a warning (section 6.2), and above
#: `_SHELVE_LIMIT_SECONDS` the config is refused.
_SHELVE_WARN_SECONDS = 28_800
_SHELVE_LIMIT_SECONDS = 86_400

_Name = Annotated[str, Field(min_length=1)]

_DEFAULT_ROUTING: dict[AlarmFindingKind, str] = {
    "spc_violation": "controls",
    "capability_shortfall": "supervisor",
    "msa_failure": "supervisor",
    "sop_violation": "supervisor",
    "fleet_health": "controls",
    "twin_divergence": "controls",
    "process_mining_deviation": "supervisor",
    "safety": "supervisor",
    "security": "supervisor",
    "other": "supervisor",
}


class AlarmError(ValueError):
    """A finding, a time, or an operator action the alarm manager cannot honor."""


class AlarmKey(NamedTuple):
    """The identity of an alarm: one rule on one entity."""

    rule_id: str
    entity_kind: str
    entity_id: str


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AlarmFinding(_Frozen):
    """The fields of a finding the alarm manager reads."""

    finding_id: _Name
    kind: AlarmFindingKind
    severity: AlarmSeverity
    rule_id: _Name
    entity_kind: _Name
    entity_id: _Name

    @property
    def key(self) -> AlarmKey:
        return AlarmKey(self.rule_id, self.entity_kind, self.entity_id)


class AlarmConfig(_Frozen):
    """The `dashboard.alarms` block of section 6.2, with its cross-field rules."""

    roles: tuple[_Name, ...] = ("controls", "picker", "supervisor")
    routing: dict[AlarmFindingKind, str] = Field(default_factory=lambda: dict(_DEFAULT_ROUTING))
    flood_threshold_per_10min: int = Field(default=10, ge=1)
    target_rate_per_10min: int = Field(default=1, ge=0)
    dedupe_window_seconds: int = Field(default=30, ge=0)
    chatter_transitions: int = Field(default=3, ge=2)
    chatter_window_seconds: int = Field(default=60, ge=1)
    shelve_max_seconds: int = Field(default=_SHELVE_WARN_SECONDS, ge=60, le=_SHELVE_LIMIT_SECONDS)
    shelve_reason_required: bool = True
    group_by: tuple[AlarmGroupField, ...] = ("entity_ref", "kind", "rule_id")
    #: Rules muted by design: rule id to the reason. Section 6.2 shows no key
    #: for this list, and step 7 of section 5.6.2 needs one.
    suppressed_rules: dict[_Name, str] = Field(default_factory=dict)

    @field_validator("roles")
    @classmethod
    def _roles_sorted_and_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("roles is empty; a rate is metered against a role, so one is needed")
        ordered = tuple(sorted(value))
        for before, after in zip(ordered, ordered[1:], strict=False):
            if before == after:
                raise ValueError(f"role {after!r} is listed twice")
        return ordered

    @field_validator("routing")
    @classmethod
    def _routing_sorted(cls, value: dict[AlarmFindingKind, str]) -> dict[AlarmFindingKind, str]:
        return {kind: value[kind] for kind in sorted(value)}

    @field_validator("suppressed_rules")
    @classmethod
    def _suppressed_sorted_with_reasons(cls, value: dict[str, str]) -> dict[str, str]:
        for rule_id in sorted(value):
            if not value[rule_id].strip():
                raise ValueError(f"suppressed rule {rule_id!r} has no reason")
        return {rule_id: value[rule_id] for rule_id in sorted(value)}

    @field_validator("group_by")
    @classmethod
    def _group_by_unique(cls, value: tuple[AlarmGroupField, ...]) -> tuple[AlarmGroupField, ...]:
        if not value:
            raise ValueError("group_by is empty; a group needs one field to group on")
        if len(sorted(value)) != len(dict.fromkeys(value)):
            raise ValueError("group_by names a field twice")
        return value

    @model_validator(mode="after")
    def _cross_field_rules(self) -> AlarmConfig:
        for kind in ALARM_FINDING_KINDS:
            if kind not in self.routing:
                raise ValueError(
                    f"routing has no row for kind {kind!r}; an unrouted finding is metered "
                    f"against no role"
                )
        for kind, role in self.routing.items():
            if role not in self.roles:
                raise ValueError(f"routing sends kind {kind!r} to {role!r}, which is not a role")
        if self.target_rate_per_10min > self.flood_threshold_per_10min:
            raise ValueError(
                f"target_rate_per_10min {self.target_rate_per_10min} is above "
                f"flood_threshold_per_10min {self.flood_threshold_per_10min}"
            )
        if self.shelve_max_seconds > _SHELVE_WARN_SECONDS:
            warnings.warn(
                f"shelve_max_seconds {self.shelve_max_seconds} is above 8 hours; a shelf "
                f"that never ends is the failure shelving with an expiry prevents",
                UserWarning,
                stacklevel=2,
            )
        return self


class AlarmRow(_Frozen):
    """One row of the findings list: a finding and every repeat folded into it."""

    finding_id: str
    kind: AlarmFindingKind
    severity: AlarmSeverity
    rule_id: str
    entity_kind: str
    entity_id: str
    role: str
    display_state: AlarmDisplayState
    count: int = Field(ge=1)
    first_sim_time: float
    last_sim_time: float
    #: The id of the last finding folded in, which is where the newest evidence is.
    last_finding_id: str
    active: bool
    chattering: bool
    #: Transitions of the row's key inside the chatter window, as of the state's time.
    transitions: int = Field(ge=0)
    returned_from_shelf: bool

    @property
    def key(self) -> AlarmKey:
        return AlarmKey(self.rule_id, self.entity_kind, self.entity_id)

    @model_validator(mode="after")
    def _v8(self) -> AlarmRow:
        if self.first_sim_time > self.last_sim_time:
            raise ValueError(
                f"V8: row {self.finding_id!r} has first_sim_time {self.first_sim_time} after "
                f"last_sim_time {self.last_sim_time}"
            )
        return self


class AlarmGroup(_Frozen):
    """Rows that share the `group_by` fields, listed while a role floods.

    A field left out of `group_by` is None here.
    """

    entity_kind: str | None
    entity_id: str | None
    kind: AlarmFindingKind | None
    rule_id: str | None
    #: Sorted by `(severity_rank, first_sim_time, finding_id)`.
    finding_ids: tuple[str, ...]
    member_count: int = Field(ge=1)
    #: One entry per severity, most severe first, zeros included.
    severity_histogram: dict[AlarmSeverity, int]
    roles: tuple[str, ...]


class ShelfEntry(_Frozen):
    """One key on the shelf, with who put it there, why, and when it returns."""

    key: AlarmKey
    shelved_at_sim_time: float
    until_sim_time: float
    reason: str
    actor: str


class ShelfAudit(_Frozen):
    """One line of the shelf's audit trail. An expiry has no actor."""

    action: ShelfAction
    key: AlarmKey
    sim_time: float
    actor: str | None
    reason: str
    until_sim_time: float | None


class FloodVerdict(_Frozen):
    """Whether one role's rate is above the flood line at one time."""

    role: str
    sim_time: float
    rate_per_10min: float
    flood_threshold_per_10min: int
    flooding: bool


class RoleRate(_Frozen):
    rate_per_10min: float
    flooding: bool


class SuppressedRule(_Frozen):
    """A rule muted in config, its reason, and how many findings it held back."""

    rule_id: str
    reason: str
    held_back: int = Field(ge=0)


class AlarmTotals(_Frozen):
    ingested: int = Field(ge=0)
    rows: int = Field(ge=0)
    visible_rows: int = Field(ge=0)
    grouped_rows: int = Field(ge=0)
    shelved_rows: int = Field(ge=0)


class AlarmState(_Frozen):
    """The alarm view of section 3.7 with its rows, as of `sim_time`."""

    sim_time: float
    rows: tuple[AlarmRow, ...]
    #: One entry per configured role, in role order.
    rates: dict[str, RoleRate]
    #: The sum over roles. `flooding` here is true when any one role floods:
    #: the sum is never compared with a single-position threshold (section 3.7).
    aggregate: RoleRate
    target_rate_per_10min: int
    flood_threshold_per_10min: int
    flooding_roles: tuple[str, ...]
    groups: tuple[AlarmGroup, ...]
    shelved: tuple[ShelfEntry, ...]
    suppressed_by_design: tuple[SuppressedRule, ...]
    totals: AlarmTotals

    @model_validator(mode="after")
    def _v9(self) -> AlarmState:
        folded = sum(row.count for row in self.rows)
        if self.totals.ingested != folded:
            raise ValueError(
                f"V9a: totals.ingested is {self.totals.ingested} and the rows' counts sum "
                f"to {folded}"
            )
        placed = {
            placement: sum(1 for row in self.rows if row.display_state == placement)
            for placement in ("visible", "grouped", "shelved")
        }
        totals = self.totals
        if (
            totals.rows != len(self.rows)
            or totals.visible_rows != placed["visible"]
            or totals.grouped_rows != placed["grouped"]
            or totals.shelved_rows != placed["shelved"]
        ):
            raise ValueError(
                f"V9b: totals {totals.rows} = {totals.visible_rows} + {totals.grouped_rows} + "
                f"{totals.shelved_rows} do not match the rows, which place as "
                f"{placed['visible']} + {placed['grouped']} + {placed['shelved']} of "
                f"{len(self.rows)}"
            )
        return self


@dataclass
class _Row:
    finding_id: str
    kind: AlarmFindingKind
    severity: AlarmSeverity
    key: AlarmKey
    role: str
    first_sim_time: float
    last_sim_time: float
    last_finding_id: str
    count: int = 1
    returned_from_shelf: bool = False


@dataclass
class _KeyState:
    active: bool = True
    #: Times of the transitions still inside the chatter window, oldest first.
    transitions: deque[float] = field(default_factory=deque)
    row_ids: list[str] = field(default_factory=list)


class AlarmManager:
    """Dedupe, chatter detection, per-role rate metering, flood grouping, and the shelf."""

    def __init__(self, config: AlarmConfig | None = None) -> None:
        self._config = config if config is not None else AlarmConfig()
        self._now = 0.0
        self._rows: dict[str, _Row] = {}
        #: The newest row of each key and kind, which is the one a repeat folds into.
        self._open: dict[tuple[AlarmKey, str], str] = {}
        #: Every finding id accepted, mapped to the row that holds it.
        self._seen: dict[str, str] = {}
        self._keys: dict[AlarmKey, _KeyState] = {}
        self._meter: dict[str, deque[float]] = {role: deque() for role in self._config.roles}
        self._shelf: dict[AlarmKey, ShelfEntry] = {}
        self._audit: list[ShelfAudit] = []
        self._ingested = 0
        self._held_back: dict[str, int] = dict.fromkeys(self._config.suppressed_rules, 0)

    @property
    def config(self) -> AlarmConfig:
        return self._config

    @property
    def sim_time(self) -> float:
        """The last sim time the manager was given."""
        return self._now

    @property
    def audit(self) -> tuple[ShelfAudit, ...]:
        """Every shelve, unshelve and expiry, in the order it happened."""
        return tuple(self._audit)

    def ingest(self, finding: AlarmFinding, *, sim_time: float) -> AlarmState:
        """Take one finding at `sim_time` and return the state after it."""
        self._advance(sim_time)
        if finding.rule_id in self._held_back:
            self._held_back[finding.rule_id] += 1
            return self.state()
        if finding.finding_id in self._seen:
            raise AlarmError(
                f"finding {finding.finding_id!r} was already ingested; taking it twice would "
                f"count one fact as two"
            )
        key = finding.key
        role = self._config.routing[finding.kind]
        self._ingested += 1

        key_state = self._keys.get(key)
        if key_state is None:
            key_state = _KeyState()
            self._keys[key] = key_state
        elif not key_state.active:
            key_state.active = True
            self._record_transition(key_state, sim_time)

        open_id = self._open.get((key, finding.kind))
        row = self._rows[open_id] if open_id is not None else None
        if row is not None and sim_time - row.last_sim_time <= self._config.dedupe_window_seconds:
            row.count += 1
            row.last_sim_time = sim_time
            row.last_finding_id = finding.finding_id
            if ALARM_SEVERITY_RANK[finding.severity] < ALARM_SEVERITY_RANK[row.severity]:
                row.severity = finding.severity
        else:
            row = _Row(
                finding_id=finding.finding_id,
                kind=finding.kind,
                severity=finding.severity,
                key=key,
                role=role,
                first_sim_time=sim_time,
                last_sim_time=sim_time,
                last_finding_id=finding.finding_id,
            )
            self._rows[row.finding_id] = row
            self._open[(key, finding.kind)] = row.finding_id
            key_state.row_ids.append(row.finding_id)
        self._seen[finding.finding_id] = row.finding_id

        if key not in self._shelf:
            self._meter[role].append(sim_time)
        return self.state()

    def clear(self, key: AlarmKey, *, sim_time: float) -> AlarmState:
        """Record that the condition behind `key` is gone at `sim_time`.

        A key that is already clear stays clear and no transition is counted.
        """
        self._advance(sim_time)
        key_state = self._known(key)
        if key_state.active:
            key_state.active = False
            self._record_transition(key_state, sim_time)
        return self.state()

    def advance(self, *, sim_time: float) -> AlarmState:
        """Move the clock to `sim_time` with no finding, so shelves due by then expire."""
        self._advance(sim_time)
        return self.state()

    def shelve(
        self, key: AlarmKey, *, until_sim_time: float, reason: str, actor: str
    ) -> AlarmState:
        """Hide every row of `key` until `until_sim_time`, at the manager's current time."""
        key = AlarmKey(*key)
        self._known(key)
        if key in self._shelf:
            raise AlarmError(
                f"key {tuple(key)} is already on the shelf until "
                f"{self._shelf[key].until_sim_time}; unshelve it first"
            )
        if not actor.strip():
            raise AlarmError("a shelf entry names who shelved the key, and actor is blank")
        if self._config.shelve_reason_required and not reason.strip():
            raise AlarmError(
                "shelving needs a reason; a shelf with no reason is silent suppression"
            )
        if not math.isfinite(until_sim_time) or until_sim_time <= self._now:
            raise AlarmError(
                f"until_sim_time {until_sim_time} is not after the current time {self._now}"
            )
        latest = self._now + self._config.shelve_max_seconds
        if until_sim_time > latest:
            raise AlarmError(
                f"until_sim_time {until_sim_time} is more than shelve_max_seconds "
                f"{self._config.shelve_max_seconds} after the current time {self._now}"
            )
        for row_id in self._keys[key].row_ids:
            self._rows[row_id].returned_from_shelf = False
        self._shelf[key] = ShelfEntry(
            key=key,
            shelved_at_sim_time=self._now,
            until_sim_time=until_sim_time,
            reason=reason,
            actor=actor,
        )
        self._audit.append(
            ShelfAudit(
                action="shelved",
                key=key,
                sim_time=self._now,
                actor=actor,
                reason=reason,
                until_sim_time=until_sim_time,
            )
        )
        return self.state()

    def unshelve(self, key: AlarmKey, *, actor: str) -> AlarmState:
        """Take `key` off the shelf before it expires, at the manager's current time."""
        key = AlarmKey(*key)
        if key not in self._shelf:
            raise AlarmError(f"key {tuple(key)} is not on the shelf")
        if not actor.strip():
            raise AlarmError("the audit trail names who unshelved the key, and actor is blank")
        entry = self._shelf.pop(key)
        self._audit.append(
            ShelfAudit(
                action="unshelved",
                key=key,
                sim_time=self._now,
                actor=actor,
                reason=entry.reason,
                until_sim_time=entry.until_sim_time,
            )
        )
        return self.state()

    def rate_per_10min(self, *, sim_time: float, role: str) -> float:
        """Findings routed to `role` in the ten minutes that end at `sim_time`.

        The window is `(sim_time - 600, sim_time]`. `sim_time` is at or after
        the manager's current time, and the call does not move the clock.
        """
        if role not in self._meter:
            raise AlarmError(
                f"role {role!r} is not configured; the roles are {', '.join(self._config.roles)}"
            )
        self._check_time(sim_time)
        return float(self._count(role, sim_time))

    def rates_per_10min(self, *, sim_time: float) -> dict[str, float]:
        """The rate of every configured role, in role order."""
        return {role: self.rate_per_10min(sim_time=sim_time, role=role) for role in self._meter}

    def flood(self, *, sim_time: float, role: str) -> FloodVerdict:
        """Whether `role` is above the flood line at `sim_time`."""
        rate = self.rate_per_10min(sim_time=sim_time, role=role)
        threshold = self._config.flood_threshold_per_10min
        return FloodVerdict(
            role=role,
            sim_time=sim_time,
            rate_per_10min=rate,
            flood_threshold_per_10min=threshold,
            flooding=rate > threshold,
        )

    def floods(self, *, sim_time: float) -> dict[str, FloodVerdict]:
        """The flood verdict of every configured role, in role order."""
        return {role: self.flood(sim_time=sim_time, role=role) for role in self._meter}

    def state(self) -> AlarmState:
        """The whole alarm state as of the manager's current time."""
        now = self._now
        config = self._config
        counts = {role: self._count(role, now) for role in self._meter}
        flooding = tuple(
            role for role in self._meter if counts[role] > config.flood_threshold_per_10min
        )
        rows = [self._row_view(row, flooding) for row in self._rows.values()]
        rows.sort(
            key=lambda row: (
                ALARM_SEVERITY_RANK[row.severity],
                row.chattering,
                -row.last_sim_time,
                row.finding_id,
            )
        )
        placed = {
            placement: sum(1 for row in rows if row.display_state == placement)
            for placement in ("visible", "grouped", "shelved")
        }
        return AlarmState(
            sim_time=now,
            rows=tuple(rows),
            rates={
                role: RoleRate(rate_per_10min=float(counts[role]), flooding=role in flooding)
                for role in self._meter
            },
            aggregate=RoleRate(rate_per_10min=float(sum(counts.values())), flooding=bool(flooding)),
            target_rate_per_10min=config.target_rate_per_10min,
            flood_threshold_per_10min=config.flood_threshold_per_10min,
            flooding_roles=flooding,
            groups=_groups([row for row in rows if row.display_state == "grouped"], config),
            shelved=tuple(
                sorted(self._shelf.values(), key=lambda entry: (entry.until_sim_time, entry.key))
            ),
            suppressed_by_design=tuple(
                SuppressedRule(
                    rule_id=rule_id,
                    reason=config.suppressed_rules[rule_id],
                    held_back=self._held_back[rule_id],
                )
                for rule_id in config.suppressed_rules
            ),
            totals=AlarmTotals(
                ingested=self._ingested,
                rows=len(rows),
                visible_rows=placed["visible"],
                grouped_rows=placed["grouped"],
                shelved_rows=placed["shelved"],
            ),
        )

    def _row_view(self, row: _Row, flooding: Sequence[str]) -> AlarmRow:
        key_state = self._keys[row.key]
        floor = self._now - self._config.chatter_window_seconds
        transitions = sum(1 for at in key_state.transitions if at > floor)
        display_state: AlarmDisplayState
        if row.key in self._shelf:
            display_state = "shelved"
        elif row.role in flooding:
            display_state = "grouped"
        else:
            display_state = "visible"
        return AlarmRow(
            finding_id=row.finding_id,
            kind=row.kind,
            severity=row.severity,
            rule_id=row.key.rule_id,
            entity_kind=row.key.entity_kind,
            entity_id=row.key.entity_id,
            role=row.role,
            display_state=display_state,
            count=row.count,
            first_sim_time=row.first_sim_time,
            last_sim_time=row.last_sim_time,
            last_finding_id=row.last_finding_id,
            active=key_state.active,
            chattering=transitions > self._config.chatter_transitions,
            transitions=transitions,
            returned_from_shelf=row.returned_from_shelf,
        )

    def _known(self, key: AlarmKey) -> _KeyState:
        key_state = self._keys.get(AlarmKey(*key))
        if key_state is None:
            raise AlarmError(f"key {tuple(key)} has no finding; there is no row to act on")
        return key_state

    def _check_time(self, sim_time: float) -> None:
        if not math.isfinite(sim_time) or sim_time < 0:
            raise AlarmError(f"sim_time {sim_time} is not a finite time at or after zero")
        if sim_time < self._now:
            raise AlarmError(
                f"sim_time {sim_time} is before {self._now}, the last time given; time does "
                f"not run backward"
            )

    def _advance(self, sim_time: float) -> None:
        self._check_time(sim_time)
        self._now = sim_time
        due = sorted(
            (entry.until_sim_time, key)
            for key, entry in self._shelf.items()
            if entry.until_sim_time <= sim_time
        )
        for until, key in due:
            entry = self._shelf.pop(key)
            for row_id in self._keys[key].row_ids:
                self._rows[row_id].returned_from_shelf = True
            self._audit.append(
                ShelfAudit(
                    action="expired",
                    key=key,
                    sim_time=until,
                    actor=None,
                    reason=entry.reason,
                    until_sim_time=until,
                )
            )
        floor = sim_time - RATE_WINDOW_SECONDS
        for times in self._meter.values():
            while times and times[0] <= floor:
                times.popleft()

    def _record_transition(self, key_state: _KeyState, sim_time: float) -> None:
        floor = sim_time - self._config.chatter_window_seconds
        while key_state.transitions and key_state.transitions[0] <= floor:
            key_state.transitions.popleft()
        key_state.transitions.append(sim_time)

    def _count(self, role: str, sim_time: float) -> int:
        floor = sim_time - RATE_WINDOW_SECONDS
        return sum(1 for at in self._meter[role] if at > floor)


def _groups(rows: Sequence[AlarmRow], config: AlarmConfig) -> tuple[AlarmGroup, ...]:
    """The grouped rows gathered by the `group_by` fields, worst group first."""
    by_entity = "entity_ref" in config.group_by
    by_kind = "kind" in config.group_by
    by_rule = "rule_id" in config.group_by
    members: dict[tuple[str, ...], list[AlarmRow]] = {}
    for row in rows:
        parts: list[str] = []
        for group_field in config.group_by:
            if group_field == "entity_ref":
                parts.extend((row.entity_kind, row.entity_id))
            elif group_field == "kind":
                parts.append(row.kind)
            else:
                parts.append(row.rule_id)
        members.setdefault(tuple(parts), []).append(row)

    def member_order(row: AlarmRow) -> tuple[int, float, str]:
        return (ALARM_SEVERITY_RANK[row.severity], row.first_sim_time, row.finding_id)

    ordered: list[tuple[tuple[int, float, tuple[str, ...]], AlarmGroup]] = []
    for group_key in sorted(members):
        group_rows = sorted(members[group_key], key=member_order)
        first = group_rows[0]
        histogram: dict[AlarmSeverity, int] = dict.fromkeys(get_args(AlarmSeverity), 0)
        for row in group_rows:
            histogram[row.severity] += 1
        group = AlarmGroup(
            entity_kind=first.entity_kind if by_entity else None,
            entity_id=first.entity_id if by_entity else None,
            kind=first.kind if by_kind else None,
            rule_id=first.rule_id if by_rule else None,
            finding_ids=tuple(row.finding_id for row in group_rows),
            member_count=len(group_rows),
            severity_histogram=histogram,
            roles=tuple(sorted(dict.fromkeys(row.role for row in group_rows))),
        )
        earliest = min(row.first_sim_time for row in group_rows)
        ordered.append(((ALARM_SEVERITY_RANK[first.severity], earliest, group_key), group))
    ordered.sort(key=lambda pair: pair[0])
    return tuple(group for _, group in ordered)
