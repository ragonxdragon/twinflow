"""Health scoring and the time it takes to detect a fault.

docs/design/iot-fleet.md 5.13. A device's health score is computed from the
failure modes active on it. Each mode carries three ratings from 1 to 10 and
a confidence:

    S  severity     how bad the failure is
    O  occurrence   a band lookup on the measured incident rate
    D  detection    a band lookup on how much of the P-F interval the
                    detector uses before it fires

    RPN = S * O * D
    health_score = 100 * PROD over active modes of (1 - min(1, RPN / 1000) * c)

The product runs over the modes sorted by `mode_id`, every time, from
nothing. Floating-point multiplication is not associative, so a product in
arrival order would make the score depend on the order the modes were raised
in (D-03).

O and D are measured, and a new device has no measurements. Until a mode has
enough history, its rating comes from a prior, its confidence is cut by a
penalty, and the score says which prior it used.

`MttdAccountant` pairs each injected fault with the detection that found it.
Its summary always carries the detection rate and the count of faults never
detected beside the mean, since a mean over detected faults alone hides the
ones nobody found. `MttdAccountant.score` gives the other figures
variability-and-faults.md C.6 asks for: precision, recall, F1, and the false
alarms per 1,000 operating hours.

The Action Priority rating method of 5.13 is not built. `HealthConfig`
refuses `method: action_priority` by name.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

RATING_MIN = 1
RATING_MAX = 10
RPN_MAX = RATING_MAX**3

PriorKind = Literal["detection", "occurrence"]


class HealthError(ValueError):
    """A health-scoring input that cannot be scored as given."""


class MissingPriorError(HealthError):
    """A mode has too little history to rate and no prior to fall back on."""


class LeakageError(HealthError):
    """A detection came before its fault could be detected from the signal."""


# Configuration.


class HealthConfig(BaseModel):
    """The `fleet.health` and `fleet.fmea.method` settings (6.7)."""

    model_config = ConfigDict(frozen=True)

    degraded_below: float = Field(default=70.0, ge=0, le=100)
    recovered_above: float = Field(default=75.0, ge=0, le=100)
    failed_below: float = Field(default=40.0, ge=0, le=100)
    hysteresis_band: float = Field(default=5.0, gt=0)
    dwell_s: float = Field(default=300.0, gt=0)
    #: Device-hours of history before the measured occurrence table replaces the prior.
    min_occurrence_observations: float = Field(default=168.0, gt=0)
    #: Matched detections before the measured detection table replaces the prior.
    min_detection_events: int = Field(default=10, gt=0)
    prior_confidence_penalty: float = Field(default=0.5, gt=0, le=1)
    carry_history: bool = False
    method: str = "rpn"

    @model_validator(mode="after")
    def _consistent(self) -> HealthConfig:
        if self.method != "rpn":
            raise HealthError(
                f"fleet.fmea.method {self.method!r} is not built; the one method is 'rpn'"
            )
        if self.recovered_above != self.degraded_below + self.hysteresis_band:
            raise HealthError(
                "recovered_above must equal degraded_below + hysteresis_band, got "
                f"{self.recovered_above} against {self.degraded_below} + {self.hysteresis_band}"
            )
        if not self.failed_below < self.degraded_below:
            raise HealthError("failed_below must be below degraded_below")
        return self


# Rating tables.


class RatingBand(BaseModel):
    """Every value up to and including `upper` rates `rating`."""

    model_config = ConfigDict(frozen=True)

    upper: float
    rating: int = Field(ge=RATING_MIN, le=RATING_MAX)


class _BandTable(BaseModel):
    """A lookup from a measured value to a rating. The last band has no upper bound."""

    model_config = ConfigDict(frozen=True)

    bands: tuple[RatingBand, ...]

    @model_validator(mode="after")
    def _ordered(self) -> _BandTable:
        if not self.bands:
            raise HealthError("a rating table needs at least one band")
        uppers = [band.upper for band in self.bands]
        if any(later <= earlier for earlier, later in zip(uppers, uppers[1:], strict=False)):
            raise HealthError("the bands of a rating table must rise")
        ratings = [band.rating for band in self.bands]
        if any(later < earlier for earlier, later in zip(ratings, ratings[1:], strict=False)):
            raise HealthError("a higher measured value must never rate lower")
        if not math.isinf(uppers[-1]):
            raise HealthError("the last band of a rating table must have no upper bound")
        return self

    def rate(self, value: float) -> int:
        """The rating of one measured value. A function of the value and nothing else."""
        if math.isnan(value) or value < 0:
            raise HealthError(f"a rating table reads a value of zero or more, got {value}")
        for band in self.bands:
            if value <= band.upper:
                return band.rating
        raise AssertionError("unreachable: the last band has no upper bound")


def _bands(edges: Sequence[float]) -> tuple[RatingBand, ...]:
    uppers = [*edges, math.inf]
    return tuple(RatingBand(upper=upper, rating=i + 1) for i, upper in enumerate(uppers))


class OccurrenceTable(_BandTable):
    """Incidents per device-hour to O. Ten bands in the default.

    The default edges are defined by this repository and come from no
    published table. An adopting organization replaces them with its own.
    """

    @classmethod
    def default(cls) -> OccurrenceTable:
        return cls(bands=_bands([1e-6, 1e-5, 1e-4, 3e-4, 1e-3, 3e-3, 1e-2, 3e-2, 1e-1]))


class DetectionTable(_BandTable):
    """`MTTD_p90 / pf_interval` to D. Ten bands in the default.

    Detection inside 1% of the P-F interval rates 1, and detection after the
    functional failure rates 10, as 3.6 fixes. The eight edges between are
    defined by this repository and come from no published table.
    """

    @classmethod
    def default(cls) -> DetectionTable:
        return cls(bands=_bands([0.01, 0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1.0]))


class OccurrencePriorEntry(BaseModel):
    """The cold-start O of one mode on one device type, and where it came from."""

    model_config = ConfigDict(frozen=True)

    mode_id: str
    device_type: str
    rating: int = Field(ge=RATING_MIN, le=RATING_MAX)
    basis: str = Field(min_length=1)


class OccurrencePrior(BaseModel):
    """Cold-start occurrence ratings, one per `(mode_id, device_type)`."""

    model_config = ConfigDict(frozen=True)

    entries: tuple[OccurrencePriorEntry, ...] = ()

    def rating(self, mode_id: str, device_type: str) -> int:
        for entry in self.entries:
            if entry.mode_id == mode_id and entry.device_type == device_type:
                return entry.rating
        raise MissingPriorError(
            f"mode {mode_id!r} on device type {device_type!r} has no occurrence history "
            "and no occurrence prior"
        )


class DetectionPriorEntry(BaseModel):
    """The cold-start D of one detector on one mode, and where it came from."""

    model_config = ConfigDict(frozen=True)

    detector_id: str
    mode_id: str
    rating: int = Field(ge=RATING_MIN, le=RATING_MAX)
    basis: str = Field(min_length=1)


class DetectionPrior(BaseModel):
    """Cold-start detection ratings, one per `(detector_id, mode_id)`."""

    model_config = ConfigDict(frozen=True)

    entries: tuple[DetectionPriorEntry, ...] = ()

    def rating(self, detector_id: str, mode_id: str) -> int:
        for entry in self.entries:
            if entry.detector_id == detector_id and entry.mode_id == mode_id:
                return entry.rating
        raise MissingPriorError(
            f"detector {detector_id!r} on mode {mode_id!r} has no detection history "
            "and no detection prior"
        )


# The score.


class OccurrenceHistory(BaseModel):
    """What has been measured of one mode on one device type, over the trailing window."""

    model_config = ConfigDict(frozen=True)

    device_hours: float = Field(ge=0)
    incidents: int = Field(ge=0)


class DetectionHistory(BaseModel):
    """What has been measured of one detector on one mode."""

    model_config = ConfigDict(frozen=True)

    matched_detections: int = Field(ge=0)
    mttd_p90_s: float | None = Field(default=None, ge=0)
    pf_interval_s: float = Field(gt=0)


class FmeaMode(BaseModel):
    """One failure mode active on a device, as a detector raised it."""

    model_config = ConfigDict(frozen=True)

    mode_id: str = Field(min_length=1)
    detector_id: str = Field(min_length=1)
    severity: int = Field(ge=RATING_MIN, le=RATING_MAX)
    #: The detector's confidence in the mode, in (0, 1].
    confidence: float = Field(gt=0, le=1)
    evidence: str = ""
    occurrence_history: OccurrenceHistory | None = None
    detection_history: DetectionHistory | None = None


class RatedMode(BaseModel):
    """One active mode with its ratings, as `fleet.health.scored.v1` carries it."""

    model_config = ConfigDict(frozen=True)

    mode_id: str
    detector_id: str
    s: int
    o: int
    d: int
    rpn: int
    #: The confidence the score used: the detector's, cut by the penalty when
    #: a prior supplied a rating.
    confidence: float
    evidence: str
    prior_used: tuple[PriorKind, ...]


class HealthScore(BaseModel):
    """The health of one device: the payload of `fleet.health.scored.v1`.

    The registry adds the lifecycle state and whether it changed.
    """

    model_config = ConfigDict(frozen=True)

    subject: Literal["fleet.health.scored.v1"] = "fleet.health.scored.v1"
    device_id: str
    health_score: float
    method: Literal["rpn"] = "rpn"
    #: Sorted by `mode_id`, the order the product was taken in.
    active_modes: tuple[RatedMode, ...]
    #: Which priors any mode used, sorted. Empty when every rating was measured.
    prior_used: tuple[PriorKind, ...]

    @property
    def max_severity(self) -> int:
        return max((mode.s for mode in self.active_modes), default=0)


def health_product(factors: Sequence[tuple[str, int, float]]) -> float:
    """`100 * PROD (1 - min(1, rpn / 1000) * c)` over `(mode_id, rpn, c)`.

    The factors are sorted by `mode_id` here, so the caller's order cannot
    reach the result.
    """
    score = 100.0
    for _mode_id, rpn, confidence in sorted(factors, key=lambda factor: factor[0]):
        score *= 1.0 - min(1.0, rpn / RPN_MAX) * confidence
    return score


class HealthScorer:
    """Scores a device from the failure modes active on it (5.13)."""

    def __init__(
        self,
        *,
        config: HealthConfig | None = None,
        occurrence_table: OccurrenceTable | None = None,
        detection_table: DetectionTable | None = None,
        occurrence_prior: OccurrencePrior | None = None,
        detection_prior: DetectionPrior | None = None,
    ) -> None:
        self.config = config or HealthConfig()
        self.occurrence_table = occurrence_table or OccurrenceTable.default()
        self.detection_table = detection_table or DetectionTable.default()
        self.occurrence_prior = occurrence_prior or OccurrencePrior()
        self.detection_prior = detection_prior or DetectionPrior()

    def rate(self, device_type: str, mode: FmeaMode) -> RatedMode:
        """The ratings of one mode, from measurement where there is enough of it."""
        used: list[PriorKind] = []
        history = mode.occurrence_history
        if history is not None and history.device_hours >= self.config.min_occurrence_observations:
            o = self.occurrence_table.rate(history.incidents / history.device_hours)
        else:
            o = self.occurrence_prior.rating(mode.mode_id, device_type)
            used.append("occurrence")
        detected = mode.detection_history
        if (
            detected is not None
            and detected.matched_detections >= self.config.min_detection_events
            and detected.mttd_p90_s is not None
        ):
            d = self.detection_table.rate(detected.mttd_p90_s / detected.pf_interval_s)
        else:
            d = self.detection_prior.rating(mode.detector_id, mode.mode_id)
            used.append("detection")
        confidence = mode.confidence
        if used:
            confidence *= self.config.prior_confidence_penalty
        return RatedMode(
            mode_id=mode.mode_id,
            detector_id=mode.detector_id,
            s=mode.severity,
            o=o,
            d=d,
            rpn=mode.severity * o * d,
            confidence=confidence,
            evidence=mode.evidence,
            prior_used=tuple(sorted(used)),
        )

    def score(
        self, device_id: str, device_type: str, active_modes: Sequence[FmeaMode]
    ) -> HealthScore:
        """The health score of one device, recomputed from its whole active set."""
        ids = [mode.mode_id for mode in active_modes]
        repeated = sorted({mode_id for mode_id in ids if ids.count(mode_id) > 1})
        if repeated:
            raise HealthError(f"device {device_id!r} lists a mode more than once: {repeated}")
        rated = sorted(
            (self.rate(device_type, mode) for mode in active_modes), key=lambda m: m.mode_id
        )
        priors: set[PriorKind] = {kind for mode in rated for kind in mode.prior_used}
        return HealthScore(
            device_id=device_id,
            health_score=health_product([(m.mode_id, m.rpn, m.confidence) for m in rated]),
            active_modes=tuple(rated),
            prior_used=tuple(sorted(priors)),
        )


def rpn_collisions() -> dict[int, int]:
    """How many of the 1000 ordered rating triples share each RPN value.

    10 x 2 x 5 and 2 x 10 x 5 both give 100, and a severity of 10 is not the
    risk an occurrence of 10 is. The count is the demonstration of 5.13.
    """
    counts: dict[int, int] = {}
    ratings = range(RATING_MIN, RATING_MAX + 1)
    for s in ratings:
        for o in ratings:
            for d in ratings:
                counts[s * o * d] = counts.get(s * o * d, 0) + 1
    return dict(sorted(counts.items()))


# Time to detect.


def _fields(record: Mapping[str, Any], names: Sequence[str], what: str) -> tuple[Any, ...]:
    """The values of `names` in a payload, refusing a payload that lacks one."""
    missing = [name for name in names if name not in record]
    if missing:
        raise HealthError(f"{what} has no {missing[0]!r}")
    return tuple(record[name] for name in names)


class InjectedFault(BaseModel):
    """The fields of `iot.fault.injected.v1` and `iot.fault.cleared.v1` that scoring reads.

    Ground truth. A detector never sees one.
    """

    model_config = ConfigDict(frozen=True)

    instance_id: str
    #: The fault class, such as F-MECH-BEARING.
    fault_id: str
    device_id: str
    mode_id: str
    inject_sim_ts: float
    #: The earliest instant the effect stands clear of the noise.
    detectable_from_sim_ts: float
    clear_sim_ts: float | None = None
    #: The channel of a sensor fault. None for a fault of an edge node.
    channel_id: str | None = None

    @model_validator(mode="after")
    def _ordered(self) -> InjectedFault:
        if self.detectable_from_sim_ts < self.inject_sim_ts:
            raise HealthError("a fault cannot be detectable before it is injected")
        if self.clear_sim_ts is not None and self.clear_sim_ts < self.inject_sim_ts:
            raise HealthError("a fault cannot clear before it is injected")
        return self

    @classmethod
    def from_record(
        cls, record: Mapping[str, Any], *, clear_sim_ts: float | None = None
    ) -> InjectedFault:
        """One payload of `iot.fault.injected.v1`, as scoring reads it.

        `record` is a mapping `schemas/iot/fault_injected/v1.json` takes.
        `clear_sim_ts` is the instant of the `iot.fault.cleared.v1` of the
        fault, and None for a fault that does not clear. A payload whose
        `detectable_from_sim_ts` is null is refused: the effect of that
        fault never stands clear of the noise, and scoring a detection
        needs the instant.
        """
        fields = _fields(
            record,
            ("instance_id", "fault_id", "device_id", "mode_id", "inject_sim_ts", "channel_id"),
            "an injected fault record",
        )
        detectable = _fields(record, ("detectable_from_sim_ts",), "an injected fault record")[0]
        if detectable is None:
            raise HealthError(
                f"{fields[0]} has a null detectable_from_sim_ts: its effect never stands "
                "clear of the noise, and a fault that is scored needs the instant"
            )
        return cls(
            instance_id=fields[0],
            fault_id=fields[1],
            device_id=fields[2],
            mode_id=fields[3],
            inject_sim_ts=fields[4],
            detectable_from_sim_ts=detectable,
            clear_sim_ts=clear_sim_ts,
            channel_id=fields[5],
        )


class DetectedFault(BaseModel):
    """The fields of `fleet.fault.detected.v1` that scoring reads."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    detector_id: str
    device_id: str
    mode_id_guess: str
    detect_sim_ts: float
    confidence: float = Field(default=1.0, gt=0, le=1)
    #: The channel the alarm is about. None for one that names no channel.
    channel_id: str | None = None

    @classmethod
    def from_record(cls, record: Mapping[str, Any], *, event_id: str) -> DetectedFault:
        """One payload of `fleet.fault.detected.v1`, as scoring reads it.

        `record` is a mapping `schemas/fleet/fault_detected/v1.json` takes.
        The payload has no id of its own, so the caller names the event. A
        null confidence is read as 1, the default of this model.
        """
        fields = _fields(
            record,
            (
                "detector_id",
                "device_id",
                "mode_id_guess",
                "detect_sim_ts",
                "confidence",
                "channel_id",
            ),
            "a detected fault record",
        )
        return cls(
            event_id=event_id,
            detector_id=fields[0],
            device_id=fields[1],
            mode_id_guess=fields[2],
            detect_sim_ts=fields[3],
            confidence=1.0 if fields[4] is None else fields[4],
            channel_id=fields[5],
        )


MatchKind = Literal["false_positive", "leakage", "miss", "repeat", "true_positive"]


class FaultMatch(BaseModel):
    """One pairing outcome: the payload of `fleet.fault.matched.v1`."""

    model_config = ConfigDict(frozen=True)

    subject: Literal["fleet.fault.matched.v1"] = "fleet.fault.matched.v1"
    match_kind: MatchKind
    detected_event_id: str | None
    injected_fault_id: str | None
    fault_class: str | None
    #: Seconds from `detectable_from_sim_ts` to the detection. None for a miss
    #: and for a false positive. A repeat names the fault found before it and
    #: gives the seconds from the instant that fault was detectable.
    latency_s: float | None


class Mttd(BaseModel):
    """Time to detect over one fault class: the payload of `fleet.mttd.v1`.

    `detection_rate` and `censored_n` are never absent (INV-MTTD-1). The
    latency figures are over detected faults, and they are None when no fault
    of the class was detected.

    variability-and-faults.md C.6 asks for the mean twice: from the start of
    the effect, which holds the whole wait, and from the instant the effect
    can be seen, which lets faults of different severities be compared.
    """

    model_config = ConfigDict(frozen=True)

    subject: Literal["fleet.mttd.v1"] = "fleet.mttd.v1"
    fault_class: str
    n_injected: int
    n_detected: int
    detection_rate: float
    #: The mean from `inject_sim_ts`, where the effect starts. It is never
    #: below `mttd_mean_s`.
    mttd_from_onset_mean_s: float | None
    #: This mean and the three figures below are from `detectable_from_sim_ts`.
    mttd_mean_s: float | None
    p50_s: float | None
    p90_s: float | None
    max_s: float | None
    #: Injected faults with no detection by the end of the run.
    censored_n: int


class DetectionScore(BaseModel):
    """What the alarms on one fault class were worth, or on all of them.

    variability-and-faults.md C.6. `n_alarms` is every alarm: the ones that
    found a fault, the false ones, and the leaked ones. Precision is over all
    of them, so an alarm that fired before its fault could be seen counts
    against it.
    """

    model_config = ConfigDict(frozen=True)

    #: None for the score over every class.
    fault_class: str | None
    n_faults: int
    n_alarms: int
    true_positives: int
    #: A second alarm on a found fault is one of these (F.5).
    false_positives: int
    false_negatives: int
    #: Alarms before the fault could be seen. The expected count is zero.
    leakage: int
    #: None when there was no alarm.
    precision: float | None
    #: None when there was no fault to find.
    recall: float | None
    #: None when there was neither.
    f1: float | None
    false_alarms_per_1000_h: float


class ExcludedFault(BaseModel):
    """A fault left out of recall, and why."""

    model_config = ConfigDict(frozen=True)

    instance_id: str
    fault_class: str
    reason: str


class DetectionReport(BaseModel):
    """The scores of one run, by fault class and over all of them."""

    model_config = ConfigDict(frozen=True)

    #: The hours the watched devices ran, added over the devices.
    operating_hours: float
    overall: DetectionScore
    #: Sorted by class: each class with a fault or an alarm.
    by_class: tuple[DetectionScore, ...]
    #: Sorted by instance id.
    excluded: tuple[ExcludedFault, ...]


def _detection_score(
    fault_class: str | None, kinds: Sequence[MatchKind], operating_hours: float
) -> DetectionScore:
    found = kinds.count("true_positive")
    # A repeat is an alarm F.5 calls false, whatever the accountant names it.
    false = kinds.count("false_positive") + kinds.count("repeat")
    leaked = kinds.count("leakage")
    missed = kinds.count("miss")
    alarms, faults = found + false + leaked, found + missed
    return DetectionScore(
        fault_class=fault_class,
        n_faults=faults,
        n_alarms=alarms,
        true_positives=found,
        false_positives=false,
        false_negatives=missed,
        leakage=leaked,
        precision=found / alarms if alarms else None,
        recall=found / faults if faults else None,
        f1=2 * found / (alarms + faults) if alarms + faults else None,
        false_alarms_per_1000_h=1000.0 * false / operating_hours,
    )


class MttdConfig(BaseModel):
    """The `fleet.mttd` settings (6.7)."""

    model_config = ConfigDict(frozen=True)

    match_window_s: float = Field(default=3600.0, gt=0)
    grace_s: float = Field(default=300.0, ge=0)
    leakage_is_fatal: bool = True
    #: Whether a detection in the window of a fault that is found already is
    #: a false positive, which is what variability-and-faults.md F.5 asks
    #: for. 6.7 does not list this setting.
    repeat_is_false_positive: bool = True


class MttdAccountant:
    """Pairs injected faults with detections and reports the time to detect.

    A detection matches the earliest unmatched fault on the same device whose
    mode is compatible and whose window holds the detection. The window opens
    at injection. It closes `grace_s` after the fault clears, or, for a fault
    that never clears, `match_window_s` after it became detectable.

    When the fault and the detection both name a channel, it has to be the
    same one: variability-and-faults.md C.6 pairs an alarm with a fault of
    its own stream. When either names none, the device and the mode decide.

    A match earlier than `detectable_from_sim_ts` is leakage: the detector
    fired before the signal could have told it anything. It raises by default
    and is otherwise recorded, and it is never counted as a detection.

    A detection that fits no unmatched fault is a false positive, a second
    one inside the window of a found fault included: variability-and-faults.md
    F.5 has two alarms inside one window be one of each. With
    `repeat_is_false_positive` off, such a detection is a `repeat` when it
    fits a fault a detection matched before it, the earliest one if there
    are several. A repeat is not counted as a detection, so the summaries
    are the same with the setting on or off. The outcome is an ASSUMPTION
    of this module and is for reading what the false positives are. It
    departs from F.5, so a published count takes the default.
    """

    def __init__(
        self,
        *,
        config: MttdConfig | None = None,
        compatible_modes: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.config = config or MttdConfig()
        #: A guessed mode to the true modes it may stand for, beyond itself.
        self._compatible = {
            guess: tuple(sorted(modes)) for guess, modes in (compatible_modes or {}).items()
        }

    def _is_compatible(self, guess: str, mode_id: str) -> bool:
        return guess == mode_id or mode_id in self._compatible.get(guess, ())

    def _window_end(self, fault: InjectedFault) -> float:
        if fault.clear_sim_ts is not None:
            return fault.clear_sim_ts + self.config.grace_s
        return fault.detectable_from_sim_ts + self.config.match_window_s

    def _fits(self, fault: InjectedFault, detection: DetectedFault) -> bool:
        return (
            fault.device_id == detection.device_id
            and (
                fault.channel_id is None
                or detection.channel_id is None
                or fault.channel_id == detection.channel_id
            )
            and self._is_compatible(detection.mode_id_guess, fault.mode_id)
            and fault.inject_sim_ts <= detection.detect_sim_ts <= self._window_end(fault)
        )

    def match(
        self, injected: Sequence[InjectedFault], detections: Sequence[DetectedFault]
    ) -> tuple[FaultMatch, ...]:
        """One outcome per detection, then one miss per fault nothing matched."""
        faults = sorted(injected, key=lambda f: (f.inject_sim_ts, f.instance_id))
        ids = [fault.instance_id for fault in faults]
        if len(set(ids)) != len(ids):
            raise HealthError("two injected faults share an instance id")
        matched: set[str] = set()
        outcomes: list[FaultMatch] = []
        for detection in sorted(detections, key=lambda d: (d.detect_sim_ts, d.event_id)):
            found = next(
                (
                    fault
                    for fault in faults
                    if fault.instance_id not in matched and self._fits(fault, detection)
                ),
                None,
            )
            if found is None:
                outcomes.append(self._unmatched(faults, matched, detection))
                continue
            latency = detection.detect_sim_ts - found.detectable_from_sim_ts
            if latency < 0:
                if self.config.leakage_is_fatal:
                    raise LeakageError(
                        f"detection {detection.event_id!r} fired {-latency} s before fault "
                        f"{found.instance_id!r} could be detected"
                    )
                outcomes.append(
                    FaultMatch(
                        match_kind="leakage",
                        detected_event_id=detection.event_id,
                        injected_fault_id=found.instance_id,
                        fault_class=found.fault_id,
                        latency_s=latency,
                    )
                )
                continue
            matched.add(found.instance_id)
            outcomes.append(
                FaultMatch(
                    match_kind="true_positive",
                    detected_event_id=detection.event_id,
                    injected_fault_id=found.instance_id,
                    fault_class=found.fault_id,
                    latency_s=latency,
                )
            )
        outcomes.extend(
            FaultMatch(
                match_kind="miss",
                detected_event_id=None,
                injected_fault_id=fault.instance_id,
                fault_class=fault.fault_id,
                latency_s=None,
            )
            for fault in faults
            if fault.instance_id not in matched
        )
        return tuple(outcomes)

    def _unmatched(
        self, faults: Sequence[InjectedFault], matched: set[str], detection: DetectedFault
    ) -> FaultMatch:
        """The outcome of a detection no unmatched fault fits."""
        again = None
        if not self.config.repeat_is_false_positive:
            again = next(
                (
                    fault
                    for fault in faults
                    if fault.instance_id in matched and self._fits(fault, detection)
                ),
                None,
            )
        if again is None:
            return FaultMatch(
                match_kind="false_positive",
                detected_event_id=detection.event_id,
                injected_fault_id=None,
                fault_class=None,
                latency_s=None,
            )
        return FaultMatch(
            match_kind="repeat",
            detected_event_id=detection.event_id,
            injected_fault_id=again.instance_id,
            fault_class=again.fault_id,
            latency_s=detection.detect_sim_ts - again.detectable_from_sim_ts,
        )

    def summarize(
        self, injected: Sequence[InjectedFault], detections: Sequence[DetectedFault]
    ) -> tuple[Mttd, ...]:
        """One `fleet.mttd.v1` per fault class, sorted by class."""
        outcomes = self.match(injected, detections)
        #: Seconds from the start of each fault's effect to when it can be seen.
        unseen_s = {
            fault.instance_id: fault.detectable_from_sim_ts - fault.inject_sim_ts
            for fault in injected
        }
        summaries = []
        for fault_class in sorted({fault.fault_id for fault in injected}):
            n_injected = sum(1 for fault in injected if fault.fault_id == fault_class)
            waits = [
                (outcome.latency_s, unseen_s[outcome.injected_fault_id])
                for outcome in outcomes
                if outcome.match_kind == "true_positive"
                and outcome.fault_class == fault_class
                and outcome.latency_s is not None
                and outcome.injected_fault_id is not None
            ]
            values = np.asarray([seen for seen, _ in waits], dtype=float)
            from_onset = np.asarray([seen + unseen for seen, unseen in waits], dtype=float)
            found = len(waits)
            summaries.append(
                Mttd(
                    fault_class=fault_class,
                    n_injected=n_injected,
                    n_detected=found,
                    detection_rate=found / n_injected,
                    mttd_from_onset_mean_s=float(from_onset.mean()) if found else None,
                    mttd_mean_s=float(values.mean()) if found else None,
                    p50_s=float(np.percentile(values, 50)) if found else None,
                    p90_s=float(np.percentile(values, 90)) if found else None,
                    max_s=float(values.max()) if found else None,
                    censored_n=n_injected - found,
                )
            )
        return tuple(summaries)

    def score(
        self,
        injected: Sequence[InjectedFault],
        detections: Sequence[DetectedFault],
        *,
        operating_hours: Mapping[str, float],
        guess_classes: Mapping[str, str],
        monitored: Collection[tuple[str, str | None]] | None = None,
    ) -> DetectionReport:
        """Precision, recall, F1, and false alarms per 1,000 operating hours.

        `operating_hours` gives the hours each watched device ran. The rate
        is over their sum, so ten devices for a day are 240 hours. A class
        has the same hours as the whole, since every device was watched for
        it.

        `guess_classes` gives the fault class of each mode a detector
        guesses. An alarm that finds no fault is counted against the class
        it guessed.

        `monitored` holds the `(device_id, channel_id)` streams a detector
        reads, with a channel of None for a device as a whole. A fault on any
        other stream is left out of the matching and of recall, and the
        report names it with the reason (F.5). With no `monitored`, each
        device of `operating_hours` is watched on every stream.

        The sum over devices, the class of a false alarm, and the leaked
        alarm that counts against precision are each an ASSUMPTION of this
        module. C.6 gives none of the three.
        """
        for device_id, hours in operating_hours.items():
            if not math.isfinite(hours) or hours < 0:
                raise HealthError(f"{device_id} ran {hours} hours, which is not a length of time")
        total_h = math.fsum(operating_hours.values())
        if not total_h > 0:
            raise HealthError("no device ran, so there are no operating hours to score over")
        for detection in detections:
            if detection.device_id not in operating_hours:
                raise HealthError(
                    f"{detection.event_id} is an alarm on {detection.device_id}, which has no "
                    "operating hours"
                )
            if detection.mode_id_guess not in guess_classes:
                raise HealthError(
                    f"{detection.event_id} guesses {detection.mode_id_guess!r}, and "
                    "guess_classes gives no class for it"
                )
        watched: list[InjectedFault] = []
        excluded: list[ExcludedFault] = []
        for fault in injected:
            stream = (fault.device_id, fault.channel_id)
            if fault.device_id not in operating_hours:
                reason = f"{fault.device_id} has no operating hours"
            elif monitored is not None and stream not in monitored:
                part = "as a whole" if fault.channel_id is None else f"channel {fault.channel_id}"
                reason = f"no detector reads {fault.device_id} {part}"
            else:
                watched.append(fault)
                continue
            excluded.append(
                ExcludedFault(
                    instance_id=fault.instance_id, fault_class=fault.fault_id, reason=reason
                )
            )
        guessed = {
            detection.event_id: guess_classes[detection.mode_id_guess] for detection in detections
        }
        if len(guessed) != len(detections):
            raise HealthError("two detections share an event id")
        kinds: dict[str, list[MatchKind]] = {}
        for outcome in self.match(watched, detections):
            if outcome.match_kind in ("false_positive", "repeat"):
                owner = guessed[str(outcome.detected_event_id)]
            else:
                owner = str(outcome.fault_class)
            kinds.setdefault(owner, []).append(outcome.match_kind)
        return DetectionReport(
            operating_hours=total_h,
            overall=_detection_score(
                None, [kind for each in kinds.values() for kind in each], total_h
            ),
            by_class=tuple(
                _detection_score(fault_class, kinds[fault_class], total_h)
                for fault_class in sorted(kinds)
            ),
            excluded=tuple(sorted(excluded, key=lambda one: one.instance_id)),
        )
