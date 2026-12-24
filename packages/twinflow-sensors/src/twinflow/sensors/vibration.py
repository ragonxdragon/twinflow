"""A conveyor motor's vibration channel, and the bearing fault that degrades it.

WP-P3-05. The channel reports the vibration RMS of one window, in mm/s. The
level depends on whether the motor is running, which is why a raw series
follows the shift pattern before it follows anything about the bearing.

`BearingFault` is one instance of F-MECH-BEARING from the fault catalog of
docs/design/variability-and-faults.md C.5: a power-law ramp from onset to
failure, with the parameters `onset_time`, `time_to_failure_h`, and
`severity_exponent`. The fault raises the level only while the motor runs. A
stopped motor does not load its bearing.

The channel keeps the answer key apart from the reading (5.12 of
docs/design/iot-fleet.md). `VibrationSeries.observed` is what a detector may
read. `VibrationSeries.clean` and `BearingGroundTruth` are ground truth: the
noise-free level, the instant the fault can first be told from the noise, and
the instant the clean running level reaches the alarm limit. Both instants
are closed forms of the fault's parameters and the channel's, so the truth a
prediction is scored against is computed and not read off a noisy series.

Every level here is a modeling assumption of this repository. No measured
motor is behind the defaults.

The noise generator is injected. `twinflow.rng.generator_for` is the only
place in the workspace that constructs a bit generator, and the stream is
`sensor.vibration.<device_id>.noise` (5.29). The fault consumes no draw: it
moves the clean level, and the noise is drawn the same with it or without it
(rule R6).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: The fault class this module models.
BEARING_FAULT_ID = "F-MECH-BEARING"

#: The parameter a reading is published under. The unit lives in the name.
VIBRATION_PARAMETER = "vibration_rms_mm_s"

MOTOR_RUNNING = "running"
MOTOR_IDLE = "idle"


class VibrationError(ValueError):
    """A vibration channel or a bearing fault that cannot be simulated as given."""


@dataclass(frozen=True, slots=True)
class VibrationChannelConfig:
    """One vibration channel: its levels, its noise, and its alarm limit."""

    device_id: str
    #: Clean RMS of a healthy motor while it runs, mm/s.
    running_rms: float = 2.0
    #: Clean RMS while the motor is stopped: what the floor transmits, mm/s.
    idle_rms: float = 0.2
    #: Standard deviation of the noise on one window's RMS, mm/s.
    noise_sd: float = 0.15
    #: Seconds between windows.
    sample_period_s: float = 900.0
    #: The running RMS at which the channel alarms, mm/s.
    alarm_limit_rms: float = 4.5
    #: How many noise standard deviations an effect has to reach before it
    #: counts as detectable (`scoring.detectability_k`).
    detectability_k: float = 3.0

    def __post_init__(self) -> None:
        if not 0 <= self.idle_rms < self.running_rms < self.alarm_limit_rms:
            raise VibrationError(
                "the levels must satisfy 0 <= idle_rms < running_rms < alarm_limit_rms, got "
                f"{self.idle_rms}, {self.running_rms}, {self.alarm_limit_rms}"
            )
        if not self.noise_sd > 0 or not self.sample_period_s > 0 or not self.detectability_k > 0:
            raise VibrationError("noise_sd, sample_period_s, and detectability_k must be positive")


@dataclass(frozen=True, slots=True)
class BearingFault:
    """One F-MECH-BEARING instance: a power-law ramp from onset to failure."""

    instance_id: str
    #: Sim time of injection, seconds.
    onset_s: float
    time_to_failure_h: float
    #: 1 is a straight ramp. Above 1 the wear accelerates toward failure.
    severity_exponent: float
    #: The clean running RMS at the instant of failure, mm/s.
    failure_rms: float

    def __post_init__(self) -> None:
        if not self.time_to_failure_h > 0:
            raise VibrationError("time_to_failure_h must be positive")
        if not self.severity_exponent > 0:
            raise VibrationError("severity_exponent must be positive")

    @property
    def time_to_failure_s(self) -> float:
        return self.time_to_failure_h * 3600.0

    @property
    def failure_s(self) -> float:
        return self.onset_s + self.time_to_failure_s

    def severity(self, at_s: float) -> float:
        """How far the bearing is from onset to failure, from 0 to 1."""
        progress = (at_s - self.onset_s) / self.time_to_failure_s
        if progress <= 0:
            return 0.0
        return min(1.0, progress) ** self.severity_exponent

    def time_of_severity(self, severity: float) -> float:
        """The instant the fault reaches one severity, the inverse of `severity`."""
        if not 0 <= severity <= 1:
            raise VibrationError(f"severity runs from 0 to 1, got {severity}")
        return self.onset_s + self.time_to_failure_s * severity ** (1 / self.severity_exponent)


@dataclass(frozen=True, slots=True)
class BearingGroundTruth:
    """The answer key of one fault instance. A detector never reads it.

    The fields follow the ground-truth record of variability-and-faults.md C.3
    where that record has them. `alarm_crossing_s` is the instant the clean
    running level reaches the channel's alarm limit: the true crossing time a
    time-to-threshold prediction is scored against.
    """

    fault_id: str
    instance_id: str
    device_id: str
    onset_profile: str
    t_inject: float
    t_failure: float
    parameters: dict[str, float]
    detectable_from: float
    alarm_crossing_s: float


@dataclass(frozen=True, slots=True)
class VibrationSeries:
    """A run of one channel: what was observed, and the answer key beside it."""

    device_id: str
    times: tuple[float, ...]
    #: The twin state of each window: `running` or `idle`.
    states: tuple[str, ...]
    #: The reading of each window. This is all a detector sees.
    observed: tuple[float, ...]
    #: Ground truth: the noise-free level of each window.
    clean: tuple[float, ...]


class MotorVibration:
    """The vibration channel of one conveyor motor."""

    def __init__(self, config: VibrationChannelConfig) -> None:
        self._config = config

    @property
    def config(self) -> VibrationChannelConfig:
        return self._config

    def clean_rms(self, at_s: float, state: str, fault: BearingFault | None = None) -> float:
        """The noise-free RMS of one window."""
        if state == MOTOR_IDLE:
            return self._config.idle_rms
        if state != MOTOR_RUNNING:
            raise VibrationError(f"a motor is {MOTOR_RUNNING!r} or {MOTOR_IDLE!r}, got {state!r}")
        if fault is None:
            return self._config.running_rms
        self._check(fault)
        rise = fault.failure_rms - self._config.running_rms
        return self._config.running_rms + rise * fault.severity(at_s)

    def series(
        self,
        states: Sequence[str],
        rng: Any,
        *,
        start_s: float = 0.0,
        fault: BearingFault | None = None,
    ) -> VibrationSeries:
        """One reading per window, in the twin states given.

        One noise draw is taken per window, in window order, whether or not a
        fault is present, so a faulted run and its fault-free twin at the same
        seed differ by the fault's effect and by nothing else.
        """
        period = self._config.sample_period_s
        times = tuple(start_s + period * i for i in range(len(states)))
        clean = tuple(
            self.clean_rms(at, state, fault) for at, state in zip(times, states, strict=True)
        )
        observed = tuple(level + float(rng.normal(0.0, self._config.noise_sd)) for level in clean)
        return VibrationSeries(
            device_id=self._config.device_id,
            times=times,
            states=tuple(states),
            observed=observed,
            clean=clean,
        )

    def ground_truth(self, fault: BearingFault) -> BearingGroundTruth:
        """The answer key of one fault on this channel."""
        self._check(fault)
        config = self._config
        rise = fault.failure_rms - config.running_rms
        detectable = min(1.0, config.detectability_k * config.noise_sd / rise)
        crossing = (config.alarm_limit_rms - config.running_rms) / rise
        return BearingGroundTruth(
            fault_id=BEARING_FAULT_ID,
            instance_id=fault.instance_id,
            device_id=config.device_id,
            onset_profile="ramp",
            t_inject=fault.onset_s,
            t_failure=fault.failure_s,
            parameters={
                "time_to_failure_h": fault.time_to_failure_h,
                "severity_exponent": fault.severity_exponent,
                "failure_rms": fault.failure_rms,
            },
            detectable_from=fault.time_of_severity(detectable),
            alarm_crossing_s=fault.time_of_severity(crossing),
        )

    def _check(self, fault: BearingFault) -> None:
        if not fault.failure_rms > self._config.alarm_limit_rms:
            raise VibrationError(
                f"a bearing fails at {fault.failure_rms} mm/s, which does not pass the alarm "
                f"limit of {self._config.alarm_limit_rms} mm/s, so the alarm would never ring"
            )


def shift_schedule(
    days: int, *, sample_period_s: float, first_day_hours: float, last_day_hours: float
) -> tuple[str, ...]:
    """A duty schedule whose running hours change from the first day to the last.

    Each day the motor runs one block from 06:00, for a number of hours that
    moves in equal steps from `first_day_hours` to `last_day_hours`, and is
    idle for the rest. A schedule that lengthens through a peak season is the
    case where a raw vibration series trends upward with nothing wrong.
    """
    if days < 1:
        raise VibrationError("a schedule needs at least one day")
    per_day = 86400.0 / sample_period_s
    if per_day != int(per_day):
        raise VibrationError("sample_period_s must divide a day")
    for hours in (first_day_hours, last_day_hours):
        if not 0 < hours <= 18:
            raise VibrationError("a day's running block is above 0 and at most 18 hours")
    states: list[str] = []
    for day in range(days):
        share = day / (days - 1) if days > 1 else 0.0
        hours = first_day_hours + (last_day_hours - first_day_hours) * share
        start = 6 * 3600.0
        end = start + hours * 3600.0
        for i in range(int(per_day)):
            second = i * sample_period_s
            states.append(MOTOR_RUNNING if start <= second < end else MOTOR_IDLE)
    return tuple(states)
