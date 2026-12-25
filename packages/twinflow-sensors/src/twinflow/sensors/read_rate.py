"""A portal whose read rate degrades: the fault class F-DEV-READRATE.

docs/design/variability-and-faults.md C.4 gives the class the signature
"Portal read rate shifts down", a ramp or a step for its onset, the
parameters `delta_rate` and `ramp_h`, a p-chart per portal for its detector,
and "the true read rate series" for its ground truth.
docs/design/iot-fleet.md 5.12 lists the mode `degraded_read_rate` for the
class, and 3.1 declares it on the read channel of the portal reader.

A `DegradedPortal` holds the pass of one portal, as `read_probability`
gives it, and the instances of the fault. The caller draws each pass from
the stream of the portal as it does with no fault, with `draw_reads`, and
hands the count of reads to `observe`. A pass that read is lost with the
chance that takes the read rate of the portal down by the fall of the
instance. A pass that missed stays a miss.

That is rule R6 of C.1: the fault gates a read and takes no draw of the
portal, so the clean passes of a portal are the same with the fault and
without it. Each active instance takes one draw a pass from a stream of its
own, `fault.F-DEV-READRATE.<instance>.progression`, whether the pass read
or not, so its draws do not depend on what the portal read.

The fall of an instance is `delta_rate` times the share of `ramp_h` hours
gone since its onset, and `delta_rate` from the end of the ramp until the
instance clears. A `ramp_h` of 0 is a step.

Five things here are an ASSUMPTION of this module. `delta_rate` is the size
of the fall, as a difference of two read probabilities: 3.1 writes the mode
with a ratio, `p_multiplier`, and the names of C.4 are the ones taken here,
as they are for the faults of a channel. The ramp is a straight line. A
lost pass reports no read at all, so the fault removes a pass and not some
of its rounds. The falls of two instances active on one pass add, the rate
stops at zero, and the instances thin the pass in the order of their
onsets and then of their ids. And the detectable instant of C.3, which is
the earliest instant the effect is beyond `k` noise standard deviations,
is taken against the share of passes read in a subgroup: a read is one
Bernoulli outcome with no noise term, so the caller gives the count of
passes a chart point holds and the deviation is that of the share at the
clean rate.

Not here: the passes and their instants, which are the caller's. The
p-chart, which is in `twinflow.lss`. A fault schedule entry for the mode:
no portal entry ships in the catalog, so `load_fault_schedule` does not
list it. The physical causes of 5.25 that lower a read rate through the
link, which `twinflow.sensors.diagnose` tells from a device fault.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.read_zone import PassRead

__all__ = [
    "DEGRADED_READ_RATE_MODE_ID",
    "READRATE_FAULT_ID",
    "DegradedPortal",
    "ObservedPass",
    "ReadRateFaultError",
    "read_rate_fall",
]

READRATE_FAULT_ID = "F-DEV-READRATE"
DEGRADED_READ_RATE_MODE_ID = "degraded_read_rate"

_PARAMS = ("delta_rate", "ramp_h")
_HOUR_S = 3600.0


class ReadRateFaultError(ValueError):
    """A read rate fault, a pass, or a question about one that is refused."""


def _number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


def _params(fault: FaultInstance) -> tuple[float, float]:
    """Check one instance and read its fall and the seconds of its ramp."""
    if fault.mode_id != DEGRADED_READ_RATE_MODE_ID:
        raise ReadRateFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a read rate fault is of "
            f"the mode {DEGRADED_READ_RATE_MODE_ID}"
        )
    given = dict(fault.params)
    unknown = sorted(set(given) - set(_PARAMS))
    missing = sorted(set(_PARAMS) - set(given))
    if unknown or missing:
        raise ReadRateFaultError(
            f"{fault.instance_id} takes the parameters {', '.join(_PARAMS)}; "
            f"missing {missing}, not known {unknown}"
        )
    delta_rate, ramp_h = given["delta_rate"], given["ramp_h"]
    if not _number(delta_rate) or not 0.0 < delta_rate <= 1.0:
        raise ReadRateFaultError(
            f"{fault.instance_id} has a delta_rate of {delta_rate!r}; it is the fall of a "
            f"read probability, above 0 and at most 1"
        )
    if not _number(ramp_h) or ramp_h < 0.0:
        raise ReadRateFaultError(
            f"{fault.instance_id} has a ramp_h of {ramp_h!r}; it is a finite number of "
            f"hours of 0 or more"
        )
    return float(delta_rate), float(ramp_h) * _HOUR_S


def read_rate_fall(fault: FaultInstance, at_s: float) -> float:
    """How far one instance takes a read rate down at one instant.

    Zero before the onset and from the instant the instance clears.
    """
    delta_rate, ramp_s = _params(fault)
    if not fault.active(at_s):
        return 0.0
    if ramp_s == 0.0:
        return delta_rate
    return delta_rate * min(1.0, (at_s - fault.onset_s) / ramp_s)


@dataclass(frozen=True, slots=True)
class ObservedPass:
    """One pass of a tag through a portal, as the portal reports it, and its answer key.

    `reads` is what the portal reports. The three fields after it are ground
    truth, which never travels with a read.
    """

    portal_id: str
    #: Sim time of the pass, seconds.
    at_s: float
    #: Rounds that read the tag. Zero is a miss.
    reads: int
    #: Rounds that read the tag before any fault acted.
    clean_reads: int
    #: The chance a pass at this instant yields a read, with the faults on.
    true_rate: float
    #: The instances active on the pass, in the order they acted.
    instance_ids: tuple[str, ...]

    @property
    def read(self) -> bool:
        """Whether the portal reports the tag."""
        return self.reads > 0

    @property
    def lost(self) -> bool:
        """Whether a fault took a read the clean pass had."""
        return self.clean_reads > 0 and self.reads == 0


class DegradedPortal:
    """One portal, the pass it watches, and the read rate faults that act on it.

    `model` is the pass as `read_probability` gives it. `streams` maps a
    stream name to its generator, and an instance asks for its stream at the
    first pass it is active on.
    """

    def __init__(
        self,
        portal_id: str,
        model: PassRead,
        faults: Sequence[FaultInstance],
        streams: Callable[[str], Any],
    ) -> None:
        if not isinstance(portal_id, str) or not portal_id:
            raise ReadRateFaultError(f"a portal has an id, and got {portal_id!r}")
        if not _number(model.p_read) or not 0.0 <= model.p_read <= 1.0:
            raise ReadRateFaultError(
                f"{portal_id} reads a pass with a probability of {model.p_read!r}, which is not one"
            )
        self.portal_id = portal_id
        self.model = model
        self._streams = streams
        self._rngs: dict[str, Any] = {}
        self._last_s = -math.inf
        seen: set[str] = set()
        for fault in faults:
            delta_rate, _ = _params(fault)
            if fault.instance_id in seen:
                raise ReadRateFaultError(f"{fault.instance_id} is on {portal_id} twice")
            seen.add(fault.instance_id)
            if delta_rate > model.p_read:
                raise ReadRateFaultError(
                    f"{fault.instance_id} takes {delta_rate:g} off the read rate of "
                    f"{portal_id}, which is {model.p_read:g}; a rate does not fall under zero"
                )
        self.faults: tuple[FaultInstance, ...] = tuple(
            sorted(faults, key=lambda fault: (fault.onset_s, fault.instance_id.encode()))
        )

    @property
    def clean_rate(self) -> float:
        """The chance a pass yields a read with no fault on."""
        return self.model.p_read

    def fall(self, at_s: float) -> float:
        """How far the faults take the read rate down at one instant, together."""
        total = sum(read_rate_fall(fault, at_s) for fault in self.faults)
        return min(self.clean_rate, total)

    def true_rate(self, at_s: float) -> float:
        """The chance a pass at one instant yields a read, with the faults on."""
        return self.clean_rate - self.fall(at_s)

    def observe(self, at_s: float, reads: int) -> ObservedPass:
        """Take one clean pass, and return what the portal reports of it.

        `reads` is the count `draw_reads` gave for the pass. The passes of a
        portal come in time order.
        """
        if not _number(at_s):
            raise ReadRateFaultError(f"a pass is at a finite instant, and got {at_s!r}")
        if isinstance(reads, bool) or not isinstance(reads, int) or reads < 0:
            raise ReadRateFaultError(
                f"a pass has a whole number of reads of 0 or more, and got {reads!r}"
            )
        if at_s < self._last_s:
            raise ReadRateFaultError(
                f"{self.portal_id} takes its passes in time order: {at_s:g} s is before "
                f"{self._last_s:g} s"
            )
        self._last_s = float(at_s)
        remaining = self.clean_rate
        kept = True
        active: list[str] = []
        for fault in self.faults:
            if not fault.active(at_s):
                continue
            active.append(fault.instance_id)
            fall = min(read_rate_fall(fault, at_s), remaining)
            keep = (remaining - fall) / remaining if remaining > 0.0 else 1.0
            remaining -= fall
            if float(self._rng(fault.instance_id).random()) >= keep:
                kept = False
        return ObservedPass(
            portal_id=self.portal_id,
            at_s=float(at_s),
            reads=reads if kept else 0,
            clean_reads=reads,
            true_rate=remaining,
            instance_ids=tuple(active),
        )

    def detectable_from(
        self, instance_id: str, *, subgroup_passes: int, k: float = 3.0
    ) -> float | None:
        """The earliest instant the fall of one instance is beyond `k` deviations.

        The deviation is that of the share of passes read in a subgroup of
        `subgroup_passes` at the clean rate. The instance is taken alone.
        None when its fall never reaches that, or reaches it at or after
        the instant the instance clears.
        """
        fault = next((one for one in self.faults if one.instance_id == instance_id), None)
        if fault is None:
            raise ReadRateFaultError(f"{instance_id} is no fault of {self.portal_id}")
        if (
            isinstance(subgroup_passes, bool)
            or not isinstance(subgroup_passes, int)
            or subgroup_passes < 1
        ):
            raise ReadRateFaultError(
                f"a subgroup holds a whole number of passes of 1 or more, "
                f"and got {subgroup_passes!r}"
            )
        if not _number(k) or k <= 0.0:
            raise ReadRateFaultError(f"k is a finite number above 0, and got {k!r}")
        delta_rate, ramp_s = _params(fault)
        rate = self.clean_rate
        threshold = k * math.sqrt(rate * (1.0 - rate) / subgroup_passes)
        if delta_rate < threshold:
            return None
        instant = fault.onset_s + ramp_s * threshold / delta_rate
        if fault.clear_s is not None and instant >= fault.clear_s:
            return None
        return instant

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """One record an instance: what it is, when it acts, and the rate it leaves."""
        records = []
        for fault in self.faults:
            delta_rate, ramp_s = _params(fault)
            records.append(
                {
                    "fault_id": READRATE_FAULT_ID,
                    "mode_id": fault.mode_id,
                    "instance_id": fault.instance_id,
                    "portal_id": self.portal_id,
                    "onset_s": fault.onset_s,
                    "clear_s": fault.clear_s,
                    "delta_rate": delta_rate,
                    "ramp_h": ramp_s / _HOUR_S,
                    "clean_rate": self.clean_rate,
                    "degraded_rate": self.clean_rate - delta_rate,
                }
            )
        return tuple(records)

    def _rng(self, instance_id: str) -> Any:
        if instance_id not in self._rngs:
            self._rngs[instance_id] = self._streams(fault_stream(READRATE_FAULT_ID, instance_id))
        return self._rngs[instance_id]
