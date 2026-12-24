"""The rate of a register that counts up and wraps.

A counter channel publishes a running total. What a consumer wants from it is
a rate: pulses a second from an encoder, or energy a second from a meter. The
rate between two readings is the count gained over the time between them, and
a register of a fixed width goes back to zero when it is full, so the gain
across a wrap is taken modulo the rollover.

`docs/design/sensor-catalog.md` row 8 describes the encoder this is written
for: speed comes from the counts in an interval, so the smallest change in
speed a reading can show is one count over that interval. `speed_step_rpm`
is that step. It is the same at every speed, so it is a larger share of a
slow speed than of a fast one.

ASSUMPTION: the register wraps at most once between two readings. Two readings
do not say how many times a register wrapped between them, so a register that
gains a whole rollover or more in one interval reads low by that many
rollovers, and nothing here can tell.

A register with no rollover that reads lower than it did is refused. That is
a counter that was reset, and the caller says so with `reset`.

`register_stalled` is the check for a register that stopped counting: it
gained nothing over an interval in which the speed the device reports gives
at least one count. A register that stops while the shaft stands still gives
the check nothing to find until the shaft turns again.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

__all__ = [
    "CounterRate",
    "CounterRateError",
    "CounterRateMeter",
    "register_stalled",
    "revolutions_per_minute",
    "speed_step_rpm",
]

_SECONDS_PER_MINUTE = 60.0


class CounterRateError(ValueError):
    """A reading, or a setting, that no rate can be taken from."""


@dataclass(frozen=True, slots=True)
class CounterRate:
    """What two readings of a register give."""

    #: The instant of the later reading, in seconds.
    at_s: float
    #: The time between the two readings, in seconds.
    interval_s: float
    #: The counts gained between the two readings.
    counts: int
    #: The counts gained in a second.
    rate: float
    #: Whether the register went through its rollover between the readings.
    wrapped: bool


class CounterRateMeter:
    """Takes the readings of one register in time order and gives its rate.

    `rollover` is the count at which the register goes back to zero, so a
    register of 32 bits has a rollover of 2^32. With none, the register is
    taken to count up without limit.
    """

    def __init__(self, *, rollover: int | None = None) -> None:
        if rollover is not None and (
            isinstance(rollover, bool) or not isinstance(rollover, int) or rollover < 2
        ):
            raise CounterRateError(
                f"a rollover is a whole number of at least 2, and this one is {rollover!r}"
            )
        self._rollover = rollover
        self._last: tuple[float, int] | None = None

    @property
    def rollover(self) -> int | None:
        """The count at which the register goes back to zero, or None."""
        return self._rollover

    def reset(self) -> None:
        """Forget the last reading, so the next one starts a new interval."""
        self._last = None

    def observe(self, at_s: float, count: int) -> CounterRate | None:
        """Take one reading. The first gives None, and each later one a rate.

        Raises `CounterRateError` for a count that is not a whole number, is
        negative, or is at or above the rollover, for an instant that is not
        finite or is not after the last one, and for a count below the last
        one on a register with no rollover. A refused reading changes
        nothing.
        """
        if isinstance(count, bool) or not isinstance(count, int):
            raise CounterRateError(f"a count is a whole number, and this one is {count!r}")
        if count < 0:
            raise CounterRateError(f"a count is not negative, and this one is {count}")
        if self._rollover is not None and count >= self._rollover:
            raise CounterRateError(
                f"a count of {count} is at or above the rollover of {self._rollover}, "
                "which the register never shows"
            )
        if not math.isfinite(at_s):
            raise CounterRateError(f"a reading is taken at a finite instant, not at {at_s!r}")
        last = self._last
        if last is None:
            self._last = (at_s, count)
            return None
        last_s, last_count = last
        if at_s <= last_s:
            raise CounterRateError(
                f"a reading at {at_s} s is not after the last one at {last_s} s, "
                "and readings are taken in time order"
            )
        wrapped = count < last_count
        if wrapped and self._rollover is None:
            raise CounterRateError(
                f"the count went back from {last_count} to {count} and the register has "
                "no rollover. A register that was reset starts again with reset()"
            )
        gained = count - last_count
        if wrapped and self._rollover is not None:
            gained += self._rollover
        interval_s = at_s - last_s
        self._last = (at_s, count)
        return CounterRate(
            at_s=at_s,
            interval_s=interval_s,
            counts=gained,
            rate=gained / interval_s,
            wrapped=wrapped,
        )


def _positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise CounterRateError(f"{name} is a finite number above zero, and this one is {value!r}")
    return float(value)


def revolutions_per_minute(rate: float, *, counts_per_revolution: float) -> float:
    """The speed of a shaft, from the counts its encoder gains in a second."""
    if isinstance(rate, bool) or not math.isfinite(rate) or rate < 0:
        raise CounterRateError(
            f"a count rate is a finite number of at least zero, and this one is {rate!r}"
        )
    per_revolution = _positive(counts_per_revolution, "counts_per_revolution")
    return rate * _SECONDS_PER_MINUTE / per_revolution


def speed_step_rpm(interval_s: float, *, counts_per_revolution: float) -> float:
    """The change in speed that one count more in the interval shows.

    A speed taken from the counts in an interval is a whole number of these
    steps. The step does not change with the speed.
    """
    interval = _positive(interval_s, "interval_s")
    per_revolution = _positive(counts_per_revolution, "counts_per_revolution")
    return _SECONDS_PER_MINUTE / (per_revolution * interval)


def register_stalled(
    rate: CounterRate, reported_rpm: float, *, counts_per_revolution: float
) -> bool:
    """Whether the register gained nothing while the speed reported says it turned.

    True when `rate` holds no count and a shaft at `reported_rpm` gives at
    least one count over the interval of `rate`. A speed too slow to give one
    count in the interval is not told from a shaft that stands still.
    """
    if isinstance(reported_rpm, bool) or not math.isfinite(reported_rpm) or reported_rpm < 0:
        raise CounterRateError(
            f"a reported speed is a finite number of at least zero, and this one is "
            f"{reported_rpm!r}"
        )
    step = speed_step_rpm(rate.interval_s, counts_per_revolution=counts_per_revolution)
    return rate.counts == 0 and reported_rpm >= step
