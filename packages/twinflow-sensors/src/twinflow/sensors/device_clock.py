"""The clock of an edge node: a skew, resyncs, and the clock drift fault.

WP-P3-04, docs/design/variability-and-faults.md B.11 and C.4, and
docs/design/iot-fleet.md 4.4 and 5.12. B.11 gives a device clock a skew drawn
once for the device from `normal(0, 12)` parts per million, and says
F-DEV-CLOCKDRIFT is an extreme value of the same mechanism. C.4 gives that
fault class the parameters `skew_ppm`, `resync_interval_s`, `jump_s`, and
`auth_tolerance_s`, an onset that is a ramp and then a step at the resync,
and an answer key of the instance plus the computed time at which the skew
crosses `auth_tolerance_s`. 4.4 has a resync step end a clock epoch, so the
time a device reports never goes back inside one.

`clock_trajectory` turns a skew, a resync period, and the clock faults of
one node into the offset of its clock from sim time, before the run starts.
The offset is a line in each stretch between two events, and it takes no
draw: the one draw of a clock is its skew, which `provision_skew_ppm` takes
from the stream 5.29 of iot-fleet.md names for it. The trajectory holds the
steps the clock takes, the epoch each one opens, and for each fault with a
tolerance the instant the offset reaches it.

A `DeviceClock` is that trajectory laid over the clock of the run. It has
the shape of the `Clock` port, so an `EdgeNodeSession` reads it and stamps
its payloads with the time the node believes. It is not a `Clock` by
contract: the port never runs backwards, and this reading goes back at a
resync of a clock that ran fast.

Six things here are an ASSUMPTION of this module. C.4 does not say which
parameter belongs to which of the four modes the mapping table of 5.12
lists, and two modes are built: `clock_drift_ppm` takes `skew_ppm`, and
`clock_step` takes `jump_s`. The `skew_ppm` of an instance is the skew of
the clock while the instance is active, in place of the skew of the device
and not on top of it. The `resync_interval_s` of an instance is the resync
period of the node while the instance is active, counted from the onset,
in place of the period the caller gave. A resync sets the offset to zero
exactly. The clock is in step with sim time when the run starts. And the
skew stream is addressed with the edge node id, since the clock that stamps
a payload is the clock of the session, which 4.1 makes one for each edge
node.

Not here: the `wiener` term of B.11, which the design gives no size. The
modes `sntp_unreachable` and `rtc_corrupt`. The draw of the stream
`device.clock.<device_id>.step`, so a resync leaves no residual. The time
gate of 5.7 and anything a token or a certificate does with the clock, so
`auth_tolerance_s` moves no behavior and is read for the answer key alone.
The `iot.device.clock.v1` event. The detectors C.4 names.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.kernel import Clock, SimInstant
from twinflow.sensors.faults import FaultInstance

__all__ = [
    "BASELINE_SKEW_SIGMA_PPM",
    "CLOCKDRIFT_FAULT_ID",
    "CLOCK_DRIFT_MODE_ID",
    "CLOCK_STEP_MODE_ID",
    "RESYNC_CAUSE",
    "ClockFaultError",
    "ClockPiece",
    "ClockStep",
    "ClockTrajectory",
    "DeviceClock",
    "ToleranceCrossing",
    "clock_epoch_id",
    "clock_skew_stream",
    "clock_trajectory",
    "provision_skew_ppm",
]

#: The fault class of variability-and-faults.md C.4.
CLOCKDRIFT_FAULT_ID = "F-DEV-CLOCKDRIFT"
#: Two modes of the clock drift row of iot-fleet.md 5.12.
CLOCK_DRIFT_MODE_ID = "clock_drift_ppm"
CLOCK_STEP_MODE_ID = "clock_step"
#: The standard deviation of the skew a device is provisioned with, in parts
#: per million, from the clock offset row of variability-and-faults.md B.11.
BASELINE_SKEW_SIGMA_PPM = 12.0
#: The `cause` of a step a resync made. A step a fault made carries its mode id.
RESYNC_CAUSE = "resync"

_PPM = 1e-6
_REQUIRED_OF_MODE = {
    CLOCK_DRIFT_MODE_ID: "skew_ppm",
    CLOCK_STEP_MODE_ID: "jump_s",
}
_OPTIONAL = ("resync_interval_s", "auth_tolerance_s")
# The order two events at one instant are taken in: a fault clears, then the
# clock resyncs, then a fault starts. A step at the instant of a resync stays.
_CLEAR, _RESYNC, _ONSET = 0, 1, 2


class ClockFaultError(ValueError):
    """A clock, a clock fault instance, or an instant that is refused."""


@dataclass(frozen=True, slots=True)
class ClockPiece:
    """One stretch of a clock between two events: where it starts and how it runs."""

    #: Sim time the stretch starts, seconds.
    start_s: float
    #: The clock minus sim time at the start, seconds.
    offset_s: float
    #: How fast the offset grows through the stretch, parts per million.
    skew_ppm: float
    #: The clock epoch the stretch is in. A step opens the next one.
    epoch: int


@dataclass(frozen=True, slots=True)
class ClockStep:
    """One instant a clock is set: a resync, or the step of a fault."""

    #: Sim time of the step, seconds.
    at_s: float
    #: The clock after the step minus the clock before it, seconds.
    step_s: float
    #: The clock epoch the step opens.
    epoch: int
    #: `RESYNC_CAUSE`, or the mode id of the fault that stepped the clock.
    cause: str
    #: The fault that stepped the clock. None for a resync.
    instance_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToleranceCrossing:
    """The answer key of one clock fault: when its offset reaches the tolerance."""

    instance_id: str
    mode_id: str
    #: The `auth_tolerance_s` of the instance, seconds.
    auth_tolerance_s: float
    #: Sim time the size of the offset first reaches the tolerance while the
    #: instance is active, seconds. None when it never does.
    crossed_s: float | None

    @property
    def fault_id(self) -> str:
        return CLOCKDRIFT_FAULT_ID


@dataclass(frozen=True, slots=True)
class ClockTrajectory:
    """The offset of one clock from sim time, from the start of a run to its end."""

    #: The stretches of the clock in time order. The first starts at zero.
    pieces: tuple[ClockPiece, ...]
    #: Every step the clock takes, in time order.
    steps: tuple[ClockStep, ...]
    #: One for each fault that states an `auth_tolerance_s`, in order of onset.
    crossings: tuple[ToleranceCrossing, ...]
    #: The end of the run, seconds. The trajectory is not known past it.
    until_s: float

    def _piece(self, at_s: float) -> ClockPiece:
        if not (math.isfinite(at_s) and 0.0 <= at_s <= self.until_s):
            raise ClockFaultError(
                f"the clock is known from 0 s to {self.until_s:g} s, and was asked for {at_s}"
            )
        starts = [piece.start_s for piece in self.pieces]
        return self.pieces[bisect_right(starts, at_s) - 1]

    def offset_s(self, at_s: float) -> float:
        """The clock minus sim time at `at_s`, seconds. At a step, the offset after it."""
        piece = self._piece(at_s)
        return piece.offset_s + piece.skew_ppm * _PPM * (at_s - piece.start_s)

    def device_s(self, at_s: float) -> float:
        """What the clock reads at sim time `at_s`, seconds."""
        return at_s + self.offset_s(at_s)

    def epoch(self, at_s: float) -> int:
        """The clock epoch `at_s` is in. At a step, the epoch it opens."""
        return self._piece(at_s).epoch


def clock_skew_stream(device_id: str) -> str:
    """The name of the stream the skew of one clock is drawn from, once."""
    return f"provision.device.{device_id}.clock_skew_ppm"


def provision_skew_ppm(streams: Callable[[str], Any], device_id: str) -> float:
    """Draw the skew of one clock, in parts per million.

    One draw of `normal(0, 12)` from the stream `clock_skew_stream` names.
    `streams` maps a stream name to its generator.
    """
    rng = streams(clock_skew_stream(device_id))
    return float(rng.normal(0.0, BASELINE_SKEW_SIGMA_PPM))


def clock_epoch_id(device_id: str, epoch: int) -> str:
    """The `clock_epoch_id` of iot-fleet.md 4.4, such as `portal-dock3-a:3`."""
    return f"{device_id}:{epoch}"


def _number(owner: str, name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ClockFaultError(f"{owner} has a {name} of {value!r}; it is a finite number")
    return float(value)


def _skew(owner: str, value: object) -> float:
    skew_ppm = _number(owner, "skew_ppm", value)
    if not abs(skew_ppm) < 1.0 / _PPM:
        raise ClockFaultError(
            f"{owner} has a skew_ppm of {skew_ppm:g}; a clock that still runs forward has a "
            "skew between -1,000,000 and 1,000,000 parts per million"
        )
    return skew_ppm


def _positive(owner: str, name: str, value: object) -> float:
    read = _number(owner, name, value)
    if not read > 0.0:
        raise ClockFaultError(f"{owner} has a {name} of {read:g}; it is above 0 seconds")
    return read


def _params(fault: FaultInstance) -> dict[str, float]:
    """Check the parameters of one instance and read them."""
    if fault.mode_id not in _REQUIRED_OF_MODE:
        raise ClockFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a clock fault is one of "
            f"{', '.join(sorted(_REQUIRED_OF_MODE))}"
        )
    required = _REQUIRED_OF_MODE[fault.mode_id]
    names = (required, *_OPTIONAL)
    given = dict(fault.params)
    unknown = sorted(set(given) - set(names))
    if unknown or required not in given:
        raise ClockFaultError(
            f"a {fault.mode_id} instance takes {required} and may take "
            f"{' and '.join(_OPTIONAL)}; {fault.instance_id} gives "
            f"{', '.join(sorted(given)) or 'none'}"
        )
    if fault.onset_s < 0.0:
        raise ClockFaultError(
            f"{fault.instance_id} starts at {fault.onset_s:g} s, before the run does"
        )
    read: dict[str, float] = {}
    if required == "skew_ppm":
        read[required] = _skew(fault.instance_id, given[required])
    else:
        read[required] = _number(fault.instance_id, required, given[required])
        if read[required] == 0.0:
            raise ClockFaultError(f"{fault.instance_id} has a jump_s of 0, which is no step")
    for name in _OPTIONAL:
        if name in given:
            read[name] = _positive(fault.instance_id, name, given[name])
    return read


def _crossing(
    fault: FaultInstance, tolerance_s: float, pieces: Sequence[ClockPiece], end_s: float
) -> float | None:
    """The first instant from the onset to `end_s` the offset is as large as the tolerance."""
    for index, piece in enumerate(pieces):
        next_s = pieces[index + 1].start_s if index + 1 < len(pieces) else end_s
        from_s = max(piece.start_s, fault.onset_s)
        to_s = min(next_s, end_s)
        if not from_s < to_s:
            continue
        rate = piece.skew_ppm * _PPM
        offset_s = piece.offset_s + rate * (from_s - piece.start_s)
        if abs(offset_s) >= tolerance_s:
            return from_s
        if rate == 0.0:
            continue
        reached_s = from_s + (math.copysign(tolerance_s, rate) - offset_s) / rate
        if reached_s < to_s:
            return reached_s
    return None


def clock_trajectory(
    *,
    until_s: float,
    skew_ppm: float = 0.0,
    resync_interval_s: float | None = None,
    faults: Sequence[FaultInstance] = (),
) -> ClockTrajectory:
    """The offset of one clock from sim time over a run that ends at `until_s`.

    `skew_ppm` is the skew of the device, as `provision_skew_ppm` draws it.
    `resync_interval_s` is how often the node sets its clock, counted from
    the start of the run, and None is a node that never does. `faults` are
    the clock faults of the node. Two that are active at one instant are
    refused.

    An event at `until_s` itself is not taken.
    """
    if not (math.isfinite(until_s) and until_s > 0.0):
        raise ClockFaultError(f"a run ends at a finite instant after 0 s, and got {until_s}")
    base_skew_ppm = _skew("the clock", skew_ppm)
    base_resync_s = (
        None
        if resync_interval_s is None
        else _positive("the clock", "resync_interval_s", resync_interval_s)
    )
    ordered = sorted(faults, key=lambda fault: (fault.onset_s, fault.instance_id.encode()))
    params = {fault.instance_id: _params(fault) for fault in ordered}
    if len(params) != len(ordered):
        raise ClockFaultError("two clock faults share an instance id")
    for earlier, later in zip(ordered, ordered[1:], strict=False):
        if earlier.clear_s is None or later.onset_s < earlier.clear_s:
            raise ClockFaultError(
                f"{earlier.instance_id} is still active when {later.instance_id} starts at "
                f"{later.onset_s:g} s, and one clock has one clock fault at a time"
            )

    def end_of(fault: FaultInstance) -> float:
        return until_s if fault.clear_s is None else min(until_s, fault.clear_s)

    events: list[tuple[float, int, FaultInstance | None]] = []
    own_resync = [fault for fault in ordered if "resync_interval_s" in params[fault.instance_id]]
    if base_resync_s is not None:
        count = 1
        while (at_s := count * base_resync_s) < until_s:
            if not any(fault.active(at_s) for fault in own_resync):
                events.append((at_s, _RESYNC, None))
            count += 1
    for fault in own_resync:
        period_s = params[fault.instance_id]["resync_interval_s"]
        count = 1
        while (at_s := fault.onset_s + count * period_s) < end_of(fault):
            events.append((at_s, _RESYNC, None))
            count += 1
    for fault in ordered:
        if fault.onset_s < until_s:
            events.append((fault.onset_s, _ONSET, fault))
        if fault.clear_s is not None and fault.clear_s < until_s:
            events.append((fault.clear_s, _CLEAR, fault))
    events.sort(key=lambda event: (event[0], event[1]))

    pieces = [ClockPiece(0.0, 0.0, base_skew_ppm, 0)]
    steps: list[ClockStep] = []
    for at_s, kind, fault in events:
        last = pieces[-1]
        before_s = last.offset_s + last.skew_ppm * _PPM * (at_s - last.start_s)
        if fault is None:
            epoch = last.epoch + 1
            pieces.append(ClockPiece(at_s, 0.0, last.skew_ppm, epoch))
            steps.append(ClockStep(at_s, -before_s, epoch, RESYNC_CAUSE))
        elif fault.mode_id == CLOCK_DRIFT_MODE_ID:
            now_ppm = params[fault.instance_id]["skew_ppm"] if kind == _ONSET else base_skew_ppm
            pieces.append(ClockPiece(at_s, before_s, now_ppm, last.epoch))
        elif kind == _ONSET:
            jump_s = params[fault.instance_id]["jump_s"]
            epoch = last.epoch + 1
            pieces.append(ClockPiece(at_s, before_s + jump_s, last.skew_ppm, epoch))
            steps.append(ClockStep(at_s, jump_s, epoch, fault.mode_id, fault.instance_id))

    crossings = tuple(
        ToleranceCrossing(
            fault.instance_id,
            fault.mode_id,
            params[fault.instance_id]["auth_tolerance_s"],
            _crossing(fault, params[fault.instance_id]["auth_tolerance_s"], pieces, end_of(fault)),
        )
        for fault in ordered
        if "auth_tolerance_s" in params[fault.instance_id]
    )
    return ClockTrajectory(tuple(pieces), tuple(steps), crossings, until_s)


class DeviceClock:
    """The clock an edge node believes: the clock of the run plus a trajectory.

    It has the three members of the `Clock` port, so a session takes it as
    its clock. `now` is the reading of `clock` moved by the offset of
    `trajectory` at that instant, to the nearest tick. Inside one clock
    epoch the reading never goes back. At a resync of a clock that ran fast
    it does, which the port forbids and a device does.

    A reading before tick zero is refused, since an instant is never
    negative.
    """

    def __init__(self, clock: Clock, trajectory: ClockTrajectory) -> None:
        self._clock = clock
        self._trajectory = trajectory

    @property
    def clock(self) -> Clock:
        """The clock of the run, which this one drifts from."""
        return self._clock

    @property
    def trajectory(self) -> ClockTrajectory:
        return self._trajectory

    @property
    def tick_hz(self) -> int:
        return self._clock.tick_hz

    def _true_s(self) -> float:
        return int(self._clock.now()) / self._clock.tick_hz

    def offset_s(self) -> float:
        """The reading minus sim time now, seconds, before it is rounded to a tick."""
        return self._trajectory.offset_s(self._true_s())

    def epoch(self) -> int:
        """The clock epoch the node is in now."""
        return self._trajectory.epoch(self._true_s())

    def now(self) -> SimInstant:
        """What the node believes the instant is."""
        ticks = int(self._clock.now()) + round(self.offset_s() * self._clock.tick_hz)
        if ticks < 0:
            raise ClockFaultError(
                f"the clock reads {ticks} ticks at {self._true_s():g} s, before tick zero"
            )
        return SimInstant(ticks)

    def timeout(self, duration: int) -> SimInstant:
        """The instant, on this clock, a timeout of `duration` ticks expires."""
        return SimInstant(int(self.now()) + int(duration))
