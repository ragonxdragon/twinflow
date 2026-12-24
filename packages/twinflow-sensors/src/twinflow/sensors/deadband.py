"""The tier-0 deadband: which samples of a channel a device publishes.

WP-P3-03, docs/design/iot-fleet.md 5.2 step 5 and 2.6. A device samples a
channel on a cadence and publishes a sample only when it says something: the
value moved, or enough time passed that silence would read as a dead device.
The deadband is the last step of the sampling chain, after the fault
transforms of step 3 and the rounding of step 4, so it sees the value the
device would report.

A `DeadbandPolicy` has one of three kinds, the three 2.6 names:

    none      every sample is published.
    absolute  `value` is a width in the unit of the channel.
    percent   `value` is a percentage of the span of the channel's `range`.

`max_publish_interval_s` is the heartbeat. A sample inside the band is
published anyway once that long has passed since the last one published.

A `DeadbandFilter` holds the state of one channel of one device. `offer`
takes each sample in time order and returns a `DeadbandDecision`, published
or not, with the reason. The rule, in the order it is applied:

    no_deadband   the policy is of kind none.
    first         nothing was published before.
    change        the value is further than the band from the last value
                  PUBLISHED, or one of the two is not a number and the
                  other is.
    interval      `max_publish_interval_s` has passed since the last publish.
    inside_band   none of the above. The sample is suppressed.

The comparison is with the last value published and not with the last value
sampled. Against the last sample, a channel creeping by less than the band
each sample is never published and its drift never leaves the device.

Every sample offered is counted. `BufferCounters` carries the five terms of
INV-SF-1: `generated == published + dropped + buffered + deadbanded`. A
suppressed sample is a counted disposition of a generated record, which is
what makes the suppression rate a measurement and not a restatement of the
configuration. The filter moves `generated`, `published`, and `deadbanded`.
`dropped` and `buffered` belong to store-and-forward, which is not built, so
they stay at zero here.

A suppressed sample is still a sample. The decision carries its value, and
the caller writes it to the ground-truth stream whether it was published or
not (5.2 step 5).

Four rules are this module's and not the design's. A value has to move by
MORE than the band, so a move of exactly the band is suppressed. A percent
band is a percentage of the span of the channel's `range`, and a channel with
no range refuses one, because the design does not say what else it would be a
percentage of. A change between a number and not-a-number is always
published. A sample a device did not report, the `None` of a dropout, is not
offered: nothing was generated.

Not here: store-and-forward and its drop policy, the aggregation of tier 1,
the `edge:` configuration block that names a default policy, and the
`iot.device.buffer.v1` event that publishes the counters.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from twinflow.config import nearest
from twinflow.sensors.catalog import CatalogEntry

__all__ = [
    "BufferCounters",
    "DeadbandDecision",
    "DeadbandError",
    "DeadbandFilter",
    "DeadbandKind",
    "DeadbandPolicy",
    "deadband_for",
]


class DeadbandError(ValueError):
    """A deadband that cannot be applied as declared, or a sample it cannot take."""


class DeadbandKind(StrEnum):
    """What the `value` of a policy is measured in."""

    NONE = "none"
    ABSOLUTE = "absolute"
    PERCENT = "percent"


_POLICY_KEYS = ("kind", "value", "max_publish_interval_s")


def _finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DeadbandError(f"a deadband has {name} {value!r}, which is not a number")
    return float(value)


def _kind(raw: Any) -> DeadbandKind:
    try:
        return DeadbandKind(raw)
    except ValueError:
        kinds = [kind.value for kind in DeadbandKind]
        hint = nearest(str(raw), kinds)
        raise DeadbandError(
            f"a deadband has the kind {raw!r}; "
            + (f"did you mean {hint!r}?" if hint else f"the kinds are {', '.join(kinds)}")
        ) from None


@dataclass(frozen=True, slots=True)
class DeadbandPolicy:
    """How far a value has to move, and how long silence may last."""

    kind: DeadbandKind = DeadbandKind.NONE
    #: A width in the unit of the channel, or a percentage of its range. Zero
    #: for the kind none.
    value: float = 0.0
    #: The longest a channel stays silent, in seconds. None for no heartbeat.
    max_publish_interval_s: float | None = None

    def __post_init__(self) -> None:
        # A kind given as its text, as a configuration block gives it, is
        # taken as the kind it names.
        object.__setattr__(self, "kind", _kind(self.kind))
        value = _finite("value", self.value)
        if self.kind is DeadbandKind.NONE:
            if value != 0:
                raise DeadbandError(
                    f"a deadband of kind none has the value {value:g}, which nothing reads"
                )
        elif not value > 0:
            raise DeadbandError(
                f"a deadband of kind {self.kind.value} has the value {value:g}, "
                "which is not above 0"
            )
        if self.kind is DeadbandKind.PERCENT and value > 100:
            raise DeadbandError(
                f"a percent deadband has the value {value:g}, which is more than the whole range"
            )
        if self.max_publish_interval_s is not None:
            interval = _finite("max_publish_interval_s", self.max_publish_interval_s)
            if not interval > 0:
                raise DeadbandError(
                    f"a deadband has a max_publish_interval_s of {interval:g}, which is not above 0"
                )

    @classmethod
    def from_mapping(cls, block: Mapping[str, Any]) -> DeadbandPolicy:
        """The policy a configuration block declares.

        The block has the keys of the design's `deadband.default`: `kind`,
        `value`, and `max_publish_interval_s`. Another key is refused by name.
        """
        for key in block:
            if key not in _POLICY_KEYS:
                hint = nearest(str(key), list(_POLICY_KEYS))
                raise DeadbandError(
                    f"a deadband has a key {key!r} it does not read; "
                    + (f"did you mean {hint!r}?" if hint else f"it reads {', '.join(_POLICY_KEYS)}")
                )
        if "kind" not in block:
            raise DeadbandError("a deadband needs a kind: none, absolute, or percent")
        return cls(
            kind=_kind(block["kind"]),
            value=block.get("value", 0.0),
            max_publish_interval_s=block.get("max_publish_interval_s"),
        )

    def band(self, span: float | None = None) -> float:
        """The width a value has to move past, in the unit of the channel.

        `span` is the width of the channel's range, which a percent policy is
        a percentage of. Zero for the kind none.
        """
        if self.kind is DeadbandKind.NONE:
            return 0.0
        if self.kind is DeadbandKind.ABSOLUTE:
            return float(self.value)
        if span is None:
            raise DeadbandError(
                "a percent deadband is a percentage of the range of its channel, "
                "and no range was given"
            )
        if not (math.isfinite(span) and span > 0):
            raise DeadbandError(f"a percent deadband was given a range {span:g} wide")
        return float(self.value) / 100.0 * span


@dataclass(slots=True)
class BufferCounters:
    """What became of every record a device generated: the five terms of INV-SF-1."""

    generated: int = 0
    published: int = 0
    dropped: int = 0
    buffered: int = 0
    deadbanded: int = 0

    @property
    def balanced(self) -> bool:
        """Whether every generated record is accounted for once."""
        return self.generated == self.published + self.dropped + self.buffered + self.deadbanded

    @property
    def suppression_rate(self) -> float | None:
        """The share of generated records the deadband suppressed. None before the first."""
        if self.generated == 0:
            return None
        return self.deadbanded / self.generated


@dataclass(frozen=True, slots=True)
class DeadbandDecision:
    """One sample, and whether the device publishes it."""

    at_s: float
    value: float
    published: bool
    #: `no_deadband`, `first`, `change`, or `interval` for a published sample,
    #: and `inside_band` for a suppressed one.
    reason: str
    #: The last value published before this sample. None for the first.
    reference: float | None = None


class DeadbandFilter:
    """The deadband of one channel of one device, applied to its samples in time order.

    `span` is the width of the channel's range, for a percent policy.
    `counters` is the device's `BufferCounters`. Several channels of one
    device share one, and a filter given none keeps its own.
    """

    def __init__(
        self,
        policy: DeadbandPolicy,
        *,
        span: float | None = None,
        counters: BufferCounters | None = None,
    ) -> None:
        self._policy = policy
        self._band = policy.band(span)
        self._counters = counters if counters is not None else BufferCounters()
        self._last_at: float | None = None
        self._published_at: float | None = None
        self._published: float | None = None

    @property
    def policy(self) -> DeadbandPolicy:
        return self._policy

    @property
    def band(self) -> float:
        """The width a value has to move past, in the unit of the channel."""
        return self._band

    @property
    def counters(self) -> BufferCounters:
        return self._counters

    def offer(self, at_s: float, value: float) -> DeadbandDecision:
        """Whether the sample at `at_s` is published, and why."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DeadbandError(
                f"a deadband was offered {value!r} at {at_s:g} s; a sample the device did "
                "not report is not generated and is not offered"
            )
        if self._last_at is not None and at_s < self._last_at:
            raise DeadbandError(
                f"a deadband was offered a sample at {at_s:g} s after one at "
                f"{self._last_at:g} s; samples go in time order"
            )
        self._last_at = at_s
        reason = self._reason(at_s, float(value))
        published = reason != "inside_band"
        reference = self._published
        self._counters.generated += 1
        if published:
            self._counters.published += 1
            self._published = float(value)
            self._published_at = at_s
        else:
            self._counters.deadbanded += 1
        return DeadbandDecision(at_s, float(value), published, reason, reference)

    def _reason(self, at_s: float, value: float) -> str:
        if self._policy.kind is DeadbandKind.NONE:
            return "no_deadband"
        if self._published is None or self._published_at is None:
            return "first"
        if math.isnan(value) or math.isnan(self._published):
            if math.isnan(value) != math.isnan(self._published):
                return "change"
        elif abs(value - self._published) > self._band:
            return "change"
        interval = self._policy.max_publish_interval_s
        if interval is not None and at_s - self._published_at >= interval:
            return "interval"
        return "inside_band"


def deadband_for(
    entry: CatalogEntry,
    channel_id: str,
    policy: DeadbandPolicy,
    *,
    counters: BufferCounters | None = None,
) -> DeadbandFilter:
    """The filter of one catalog channel, with the span its `range` declares.

    A percent policy on a channel that declares no range is refused with the
    channel named.
    """
    channel = entry.channel(channel_id)
    span = None if channel.range is None else channel.range[1] - channel.range[0]
    if policy.kind is DeadbandKind.PERCENT and span is None:
        raise DeadbandError(
            f"{entry.type_id}.{channel_id} declares no range, and a percent deadband is a "
            "percentage of one; give the channel a range or use an absolute deadband"
        )
    return DeadbandFilter(policy, span=span, counters=counters)
