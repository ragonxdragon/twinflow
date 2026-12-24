"""Signal models: the code that samples a channel a catalog entry declares.

WP-P3-03, docs/design/iot-fleet.md 5.2 step 2 and 5.3. A catalog channel
names a signal-model kind and gives it a baseline block, a noise block, and
parameters. `bind_channel` looks the kind up in a registry, hands the channel
to the model registered for it, and returns a `BoundChannel` that samples.
Nothing in that chain knows the sensor type, so a new type that reuses a
kind is a catalog entry and no code.

A model answers one question: the noise-free level at one instant, given the
time and what the twin reports. The bound channel adds the noise. Keeping
the two apart is what lets one noise rule serve every kind, and it keeps the
noise-free level available as ground truth.

docs/design/variability-and-faults.md B.10 writes a reading as one sum:
baseline, unit offset, drift, noise, and fault overlay, quantized to the
resolution. The level is the baseline term, with its lag when the kind has
one. The bound channel adds the unit offset of its device, the drift term,
and the noise term, white or colored, and it rounds a value to the channel's
resolution when asked. The fault overlay is `twinflow.sensors.faults`,
which acts on the sample this module returns. A channel that
declares a drift of a kind nothing here samples, or a degradation rate, or a
unit offset the caller gave no value for, is refused at bind, since sampling
it without that term would give a series the entry does not describe.

Four of the twelve kinds of section 3.2 are registered here:

    steady_state     the baseline, with no dynamics
    duty_cycled      a level chosen by the twin state, approached with a
                     settling time constant
    first_order_lag  dx/dt = (x_env - x) / tau + k * load
    counter          a register that accumulates a rate and wraps at its
                     rollover

`duty_cycled` and `first_order_lag` step exactly. Between two samples the
state, the load, and the environment are taken as constant at the values of
the later sample, and the level moves by the closed-form solution over the
gap. Two steps of half the gap land where one step of the whole gap does.

`counter` takes the same view of a gap: the rate of the later sample holds
over it. Its baseline is a rate, in units of the channel a second, and its
level is the register: the whole counts accumulated so far, each the size of
the channel's `resolution`, wrapped at `rollover`. The register never goes
down except where it wraps, which is why a counter channel declares no
noise, no drift, and no unit offset, and is refused at bind when it does.
The design gives the kind as a "monotone non-decreasing accumulator with
rollover" and no more, so the rate, the hold, and the size of a count are
ASSUMPTIONS of this module. The count is kept in a float, which holds every
whole number up to 2^53, so a `rollover` or a `start` above 2^53 counts is
refused, and so is a register with no rollover once it passes that many.

The parameter names below are this module's. The design says a kind's
parameters are validated by its model and does not list them.

    steady_state     baseline {kind: constant, value}
    duty_cycled      baseline {kind: by_state, <state>: level, ...}
                     params   {settling_s}, default 0
    first_order_lag  baseline {kind: constant, value} or {kind: environment}
                     params   {tau_s, gain_per_load}, gain default 0
    counter          baseline {kind: constant, value} or
                              {kind: by_state, <state>: rate, ...}
                     params   {rollover, start, rate_per_load}; no rollover
                              by default, start and rate_per_load default 0
                     the channel declares a resolution, the size of a count
    noise            {kind: gaussian, sigma}, {kind: ar1, phi, sigma},
                     or {kind: none}
    drift            {kind: wiener, per_day, sigma_per_sqrt_day}
                     or {kind: none, why}

A parameter a model does not know is refused by name, so a misspelled one
cannot leave a channel on a default.

The noise and drift families are those of variability-and-faults.md B.1.
`ar1(phi, sigma)` is `n[k] = phi * n[k-1] + e[k]` with `e` normal of standard
deviation `sigma`, one step per sample. Its first value is drawn from the
stationary distribution, of variance `sigma^2 / (1 - phi^2)`, so a series
has no warm-up. `wiener` is a slope of `per_day` with a random walk of
`sigma_per_sqrt_day` on it, zero at the channel's first sample. The walk's
increment over a gap is normal with variance `sigma^2 * gap_in_days`, so its
spread at an instant does not depend on the sample period. B.10 says the
sign of the slope is drawn per device. It is the sign of the first draw of
the drift stream.

Both generators are injected, and `twinflow.rng.generator_for` is the only
place one is built. The noise stream is `noise_stream(channel, device_id)`,
which is `sensor.<measurand>.<device_id>.noise` (5.29), and the drift stream
is `drift_stream(channel, device_id)`, with `.drift` in place of `.noise`.
A Gaussian or AR(1) noise block takes one noise draw per sample, and `kind:
none` takes none. A Wiener drift takes one drift draw per sample.

The unit offset is `normal(0, unit_offset_sigma)`, drawn once per device and
carried in every sample. `provision_unit_offsets` draws the offsets of one
device from `unit_offset_stream(device_id)`, which is
`provision.device.<device_id>.unit_offset` (5.29), and `bind_channel` takes
the offset of the channel it binds.

`BoundChannel.quantize` is the rounding of step 4. It is a separate call and
`sample` does not make it, because step 4 comes after the fault transforms of
step 3 and those act on the sample this module returns. It rounds to the
nearest multiple of `resolution`, to the even one on a tie, and it does not
clip to `range`: B.10 says a reading is never clipped.

The deadband of step 5 is `twinflow.sensors.deadband`. The
entry-point group of 5.3 is not read, so a model registers through
`register_signal_model` only.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Protocol

from twinflow.config import nearest
from twinflow.sensors.catalog import (
    SIGNAL_MODEL_KINDS,
    CatalogBlock,
    CatalogChannel,
    CatalogEntry,
)

__all__ = [
    "SIGNAL_MODELS",
    "BoundChannel",
    "ChannelSample",
    "SampleContext",
    "SignalModel",
    "SignalModelError",
    "SignalModelRegistry",
    "bind_channel",
    "drift_stream",
    "noise_sd",
    "noise_stream",
    "provision_unit_offsets",
    "register_signal_model",
    "unit_offset_stream",
]


class SignalModelError(ValueError):
    """A channel a model cannot sample as declared, or a sample it cannot take."""


@dataclass(frozen=True, slots=True)
class SampleContext:
    """What a model may read for one sample: the instant, and what the twin reports."""

    #: Sim time of the sample, seconds.
    at_s: float
    #: The state of the subsystem the channel is attached to, such as `running`.
    state: str | None = None
    #: The load on that subsystem, in the unit the channel's gain is written for.
    load: float = 0.0
    #: The value the measured quantity has in the surroundings, for a channel
    #: that moves toward it.
    environment: float | None = None


@dataclass(frozen=True, slots=True)
class ChannelSample:
    """One sample of one channel, before any fault is applied."""

    at_s: float
    #: The noise-free level. Ground truth: a detector does not read it.
    level: float
    #: The level with the device's unit offset and the channel's drift and
    #: noise on it.
    clean_value: float
    unit: str
    #: The drift term alone. Ground truth, like the level.
    drift: float = 0.0
    #: The offset of this device, the same in every sample. Ground truth.
    unit_offset: float = 0.0
    #: The noise term alone. Ground truth, like the level.
    noise: float = 0.0


class SignalModel(Protocol):
    """The noise-free level of one channel. An instance holds one channel's state."""

    def level(self, ctx: SampleContext) -> float: ...


#: Builds the model of one channel. `owner` is `type_id.channel_id`, for messages.
ModelFactory = Callable[[CatalogChannel, str], SignalModel]


class SignalModelRegistry:
    """The models registered for the signal-model kinds, one per kind."""

    def __init__(self) -> None:
        self._factories: dict[str, ModelFactory] = {}

    def register(self, kind: str) -> Callable[[ModelFactory], ModelFactory]:
        """Register the decorated factory for one kind. A kind has one provider."""
        if kind not in SIGNAL_MODEL_KINDS:
            raise SignalModelError(
                f"{kind!r} is not a signal-model kind; "
                f"the kinds are {', '.join(SIGNAL_MODEL_KINDS)}"
            )

        def decorator(factory: ModelFactory) -> ModelFactory:
            if kind in self._factories:
                raise SignalModelError(
                    f"signal-model kind {kind!r} has two providers: "
                    f"{_provider(self._factories[kind])} and {_provider(factory)}"
                )
            self._factories[kind] = factory
            return factory

        return decorator

    def kinds(self) -> tuple[str, ...]:
        """The kinds that have a model, in the order of `SIGNAL_MODEL_KINDS`."""
        return tuple(kind for kind in SIGNAL_MODEL_KINDS if kind in self._factories)

    def build(self, channel: CatalogChannel, owner: str) -> SignalModel:
        """A new model for one channel, holding no state from any other."""
        factory = self._factories.get(channel.signal_kind)
        if factory is None:
            raise SignalModelError(
                f"{owner} uses the kind {channel.signal_kind!r}, which has no model; "
                f"the kinds with one are {', '.join(self.kinds()) or 'none'}"
            )
        return factory(channel, owner)


def _provider(factory: ModelFactory) -> str:
    return f"{factory.__module__}.{getattr(factory, '__qualname__', repr(factory))}"


#: The registry `bind_channel` reads unless it is handed another.
SIGNAL_MODELS = SignalModelRegistry()
register_signal_model = SIGNAL_MODELS.register


def noise_stream(channel: CatalogChannel, device_id: str) -> str:
    """The name of the RNG stream one device's channel draws its noise from."""
    return f"sensor.{channel.measurand}.{device_id}.noise"


def drift_stream(channel: CatalogChannel, device_id: str) -> str:
    """The name of the RNG stream one device's channel draws its drift from."""
    return f"sensor.{channel.measurand}.{device_id}.drift"


def noise_sd(entry: CatalogEntry, channel_id: str) -> float:
    """The standard deviation of the noise term of one channel.

    The `sigma` of Gaussian noise, the stationary standard deviation
    `sigma / sqrt(1 - phi^2)` of AR(1) noise, and 0 for a channel that
    declares none.
    """
    return _noise(entry.channel(channel_id).noise, f"{entry.type_id}.{channel_id}").sd


def unit_offset_stream(device_id: str) -> str:
    """The name of the RNG stream one device's unit offsets are drawn from."""
    return f"provision.device.{device_id}.unit_offset"


def provision_unit_offsets(entry: CatalogEntry, rng: Any) -> dict[str, float]:
    """The unit offset of each channel of one device, drawn once.

    `rng` is the generator of the device's `unit_offset_stream`. One draw is
    taken per channel in the order the entry declares them, whether or not
    the channel declares a `unit_offset_sigma`, so giving one channel a sigma
    leaves the offset of every other channel where it was. A channel with no
    sigma has an offset of 0.
    """
    offsets: dict[str, float] = {}
    for channel in entry.channels:
        draw = float(rng.normal(0.0, 1.0))
        offsets[channel.channel_id] = draw * (channel.unit_offset_sigma or 0.0)
    return offsets


class BoundChannel:
    """One channel of one device, ready to sample.

    It holds the model's state, so two devices of one type each bind their
    own. Samples are taken in time order.
    """

    def __init__(
        self, owner: str, channel: CatalogChannel, model: SignalModel, unit_offset: float = 0.0
    ) -> None:
        if channel.degradation is not None and channel.degradation.rate_per_day:
            raise SignalModelError(
                f"{owner} declares a degradation rate of "
                f"{channel.degradation.rate_per_day:g} a day, which nothing here applies"
            )
        self._owner = owner
        self._channel = channel
        self._model = model
        self._noise = _noise(channel.noise, owner)
        self._drift = _drift(channel.drift, owner)
        self._unit_offset = unit_offset

    @property
    def channel(self) -> CatalogChannel:
        return self._channel

    @property
    def unit_offset(self) -> float:
        """The offset this device carries on the channel, in the channel's unit."""
        return self._unit_offset

    @property
    def drifts(self) -> bool:
        """Whether the channel has a drift term, and so needs a drift generator."""
        return self._drift is not None

    def sample(self, ctx: SampleContext, rng: Any, drift_rng: Any = None) -> ChannelSample:
        """One sample at `ctx`.

        `rng` is the generator of the channel's noise stream. `drift_rng` is
        the generator of its drift stream, and a channel that drifts needs it.
        """
        level = self._model.level(ctx)
        if not math.isfinite(level):
            raise SignalModelError(f"{self._owner} has a level of {level} at {ctx.at_s} s")
        drift = 0.0
        if self._drift is not None:
            if drift_rng is None:
                raise SignalModelError(
                    f"{self._owner} drifts, and no generator was given for its drift stream"
                )
            drift = self._drift.value(ctx.at_s, drift_rng)
        noise = self._noise.draw(rng)
        return ChannelSample(
            at_s=ctx.at_s,
            level=level,
            clean_value=level + self._unit_offset + drift + noise,
            unit=self._channel.unit,
            drift=drift,
            unit_offset=self._unit_offset,
            noise=noise,
        )

    def quantize(self, value: float) -> float:
        """`value` on the grid of the channel's resolution.

        The nearest multiple of `resolution`, and the even multiple when two
        are equally near. The arithmetic is decimal, on the shortest text
        that reads back as each float, so 0.3 on a grid of 0.1 is 0.3 and
        not 0.30000000000000004. A channel with no resolution returns the
        value as given, and so does a value that is not finite. Nothing is
        clipped to the channel's range.
        """
        resolution = self._channel.resolution
        if resolution is None or not math.isfinite(value):
            return value
        step = Decimal(repr(resolution))
        steps = (Decimal(repr(value)) / step).to_integral_value(rounding=ROUND_HALF_EVEN)
        return float(steps * step)

    def series(
        self, contexts: Sequence[SampleContext], rng: Any, drift_rng: Any = None
    ) -> tuple[ChannelSample, ...]:
        """One sample per context, in the order given."""
        return tuple(self.sample(ctx, rng, drift_rng) for ctx in contexts)


def bind_channel(
    entry: CatalogEntry,
    channel_id: str,
    *,
    unit_offset: float | None = None,
    registry: SignalModelRegistry = SIGNAL_MODELS,
) -> BoundChannel:
    """Bind one channel of a catalog entry to the model registered for its kind.

    `unit_offset` is the offset of the device being bound, from
    `provision_unit_offsets`. A channel that declares a `unit_offset_sigma`
    needs it, and a channel that declares none takes none.

    Raises `SignalModelError` when the kind has no model, when the model
    refuses the channel's baseline, noise, or parameters, or when the unit
    offset does not fit what the channel declares.
    """
    channel = entry.channel(channel_id)
    owner = f"{entry.type_id}.{channel_id}"
    offset = _unit_offset(channel, unit_offset, owner)
    return BoundChannel(owner, channel, registry.build(channel, owner), offset)


def _unit_offset(channel: CatalogChannel, unit_offset: float | None, owner: str) -> float:
    """The offset to bind with, or a refusal when it does not fit the channel."""
    if channel.unit_offset_sigma:
        if unit_offset is None:
            raise SignalModelError(
                f"{owner} declares a unit_offset_sigma of {channel.unit_offset_sigma:g}, and "
                "no unit offset was given for the device; draw one with provision_unit_offsets"
            )
        if not math.isfinite(unit_offset):
            raise SignalModelError(f"{owner} was given a unit offset of {unit_offset}")
        return float(unit_offset)
    if unit_offset:
        raise SignalModelError(
            f"{owner} declares no unit_offset_sigma, and a unit offset of {unit_offset:g} "
            "was given for the device"
        )
    return 0.0


# Reading a block's parameters.


def _only(pairs: Sequence[tuple[str, Any]], allowed: Sequence[str], owner: str, where: str) -> None:
    for name, _ in pairs:
        if name not in allowed:
            hint = nearest(name, list(allowed))
            known = ", ".join(allowed) or "none"
            raise SignalModelError(
                f"{owner} {where} has the parameter {name!r}, which its model does not read"
                + (f"; did you mean {hint!r}?" if hint else f"; it reads: {known}")
            )


def _number(value: Any, name: str, owner: str, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SignalModelError(f"{owner} {where} needs a number for {name!r}, got {value!r}")
    if not math.isfinite(value):
        raise SignalModelError(f"{owner} {where} has {name!r} of {value}, which is not finite")
    return float(value)


def _required(block: CatalogBlock, name: str, owner: str, where: str) -> float:
    value = block.get(name)
    if value is None:
        raise SignalModelError(f"{owner} {where} of kind {block.kind!r} needs {name!r}")
    return _number(value, name, owner, where)


def _param(
    pairs: Sequence[tuple[str, Any]], name: str, owner: str, default: float | None = None
) -> float:
    for key, value in pairs:
        if key == name:
            return _number(value, name, owner, "signal_model.params")
    if default is None:
        raise SignalModelError(f"{owner} signal_model.params needs {name!r}")
    return default


class _NoNoise:
    sd = 0.0

    def draw(self, rng: Any) -> float:
        return 0.0


class _GaussianNoise:
    def __init__(self, sigma: float) -> None:
        self._sigma = sigma
        self.sd = sigma

    def draw(self, rng: Any) -> float:
        return float(rng.normal(0.0, self._sigma))


class _Ar1Noise:
    """`n[k] = phi * n[k-1] + e[k]`, started from its stationary distribution."""

    def __init__(self, phi: float, sigma: float) -> None:
        self._phi = phi
        self._sigma = sigma
        self._last: float | None = None
        #: The standard deviation of the stationary distribution.
        self.sd = sigma / math.sqrt(1.0 - phi**2)

    def draw(self, rng: Any) -> float:
        if self._last is None:
            self._last = float(rng.normal(0.0, self.sd))
        else:
            self._last = self._phi * self._last + float(rng.normal(0.0, self._sigma))
        return self._last


def _sigma(block: CatalogBlock, name: str, owner: str, where: str) -> float:
    sigma = _required(block, name, owner, where)
    if sigma < 0:
        raise SignalModelError(f"{owner} {where} has a {name} of {sigma:g}, which is below zero")
    return sigma


def _noise(noise: CatalogBlock, owner: str) -> _NoNoise | _GaussianNoise | _Ar1Noise:
    if noise.kind == "none":
        _only(noise.params, (), owner, "noise")
        return _NoNoise()
    if noise.kind == "gaussian":
        _only(noise.params, ("sigma",), owner, "noise")
        return _GaussianNoise(_sigma(noise, "sigma", owner, "noise"))
    if noise.kind == "ar1":
        _only(noise.params, ("phi", "sigma"), owner, "noise")
        phi = _required(noise, "phi", owner, "noise")
        if not -1.0 < phi < 1.0:
            raise SignalModelError(
                f"{owner} noise has a phi of {phi:g}; an ar1 with phi outside -1 to 1 "
                "has no stationary variance"
            )
        return _Ar1Noise(phi, _sigma(noise, "sigma", owner, "noise"))
    raise SignalModelError(
        f"{owner} has noise of kind {noise.kind!r}, which nothing here samples; "
        "the kinds are gaussian, ar1, and none"
    )


class _WienerDrift:
    """A slope with a random walk on it, zero at the first sample."""

    def __init__(self, per_day: float, sigma_per_sqrt_day: float, owner: str) -> None:
        self._per_day = per_day
        self._sigma = sigma_per_sqrt_day
        self._owner = owner
        self._sign = 0.0
        self._start_s = 0.0
        self._last_s: float | None = None
        self._walk = 0.0

    def value(self, at_s: float, rng: Any) -> float:
        draw = float(rng.normal(0.0, 1.0))
        if self._last_s is None:
            # The one draw of the first sample picks the sign of the slope.
            self._sign = 1.0 if draw >= 0.0 else -1.0
            self._start_s = at_s
        else:
            gap_days = _gap(self._owner, self._last_s, at_s) / 86400.0
            self._walk += self._sigma * math.sqrt(gap_days) * draw
        self._last_s = at_s
        return self._sign * self._per_day * (at_s - self._start_s) / 86400.0 + self._walk


def _drift(drift: CatalogBlock, owner: str) -> _WienerDrift | None:
    if drift.kind == "none":
        _only(drift.params, ("why",), owner, "drift")
        return None
    if drift.kind == "wiener":
        _only(drift.params, ("per_day", "sigma_per_sqrt_day"), owner, "drift")
        return _WienerDrift(
            _required(drift, "per_day", owner, "drift"),
            _sigma(drift, "sigma_per_sqrt_day", owner, "drift"),
            owner,
        )
    raise SignalModelError(
        f"{owner} declares a drift of kind {drift.kind!r}, which nothing here samples; "
        "a series without it would not be the one the entry describes"
    )


def _gap(owner: str, last_s: float, at_s: float) -> float:
    if at_s < last_s:
        raise SignalModelError(
            f"{owner} is sampled at {at_s:g} s after {last_s:g} s; samples go in time order"
        )
    return at_s - last_s


# The models.


@register_signal_model("steady_state")
class _SteadyState:
    """The baseline, with no dynamics."""

    def __init__(self, channel: CatalogChannel, owner: str) -> None:
        if channel.baseline.kind != "constant":
            raise SignalModelError(
                f"{owner} is steady_state with a baseline of kind {channel.baseline.kind!r}; "
                "a steady_state channel has a constant baseline"
            )
        _only(channel.baseline.params, ("value",), owner, "baseline")
        _only(channel.signal_params, (), owner, "signal_model.params")
        self._value = _required(channel.baseline, "value", owner, "baseline")

    def level(self, ctx: SampleContext) -> float:
        return self._value


@register_signal_model("duty_cycled")
class _DutyCycled:
    """A level chosen by the twin state, approached with a settling time constant."""

    def __init__(self, channel: CatalogChannel, owner: str) -> None:
        if channel.baseline.kind != "by_state":
            raise SignalModelError(
                f"{owner} is duty_cycled with a baseline of kind {channel.baseline.kind!r}; "
                "a duty_cycled channel has a by_state baseline, one level per state"
            )
        if not channel.baseline.params:
            raise SignalModelError(f"{owner} baseline of kind 'by_state' names no state")
        _only(channel.signal_params, ("settling_s",), owner, "signal_model.params")
        self._owner = owner
        self._levels = tuple(
            (state, _number(level, state, owner, "baseline"))
            for state, level in channel.baseline.params
        )
        self._settling_s = _param(channel.signal_params, "settling_s", owner, default=0.0)
        if self._settling_s < 0:
            raise SignalModelError(f"{owner} has a settling_s of {self._settling_s:g}, below zero")
        self._last: tuple[float, float] | None = None

    def level(self, ctx: SampleContext) -> float:
        target = self._target(ctx.state)
        level = target
        if self._last is not None:
            last_s, last_level = self._last
            gap = _gap(self._owner, last_s, ctx.at_s)
            if self._settling_s > 0:
                level = target + (last_level - target) * math.exp(-gap / self._settling_s)
        self._last = (ctx.at_s, level)
        return level

    def _target(self, state: str | None) -> float:
        for name, level in self._levels:
            if name == state:
                return level
        states = ", ".join(name for name, _ in self._levels)
        raise SignalModelError(
            f"{self._owner} has no level for the state {state!r}; its states are {states}"
        )


@register_signal_model("first_order_lag")
class _FirstOrderLag:
    """`dx/dt = (x_env - x) / tau + k * load`, stepped exactly between samples."""

    def __init__(self, channel: CatalogChannel, owner: str) -> None:
        baseline = channel.baseline
        if baseline.kind == "constant":
            _only(baseline.params, ("value",), owner, "baseline")
            self._fixed: float | None = _required(baseline, "value", owner, "baseline")
        elif baseline.kind == "environment":
            _only(baseline.params, (), owner, "baseline")
            self._fixed = None
        else:
            raise SignalModelError(
                f"{owner} is first_order_lag with a baseline of kind {baseline.kind!r}; "
                "its baseline is constant, or environment to follow what the twin reports"
            )
        _only(channel.signal_params, ("gain_per_load", "tau_s"), owner, "signal_model.params")
        self._owner = owner
        self._tau_s = _param(channel.signal_params, "tau_s", owner)
        if not self._tau_s > 0:
            raise SignalModelError(f"{owner} has a tau_s of {self._tau_s:g}, which is not above 0")
        self._gain = _param(channel.signal_params, "gain_per_load", owner, default=0.0)
        self._last: tuple[float, float] | None = None

    def level(self, ctx: SampleContext) -> float:
        settled = self._settled(ctx)
        level = settled
        if self._last is not None:
            last_s, last_level = self._last
            gap = _gap(self._owner, last_s, ctx.at_s)
            level = settled + (last_level - settled) * math.exp(-gap / self._tau_s)
        self._last = (ctx.at_s, level)
        return level

    def _settled(self, ctx: SampleContext) -> float:
        """Where the level comes to rest under the inputs of one context."""
        environment = self._fixed if self._fixed is not None else ctx.environment
        if environment is None:
            raise SignalModelError(
                f"{self._owner} follows the environment, and the sample at {ctx.at_s:g} s has none"
            )
        return environment + self._gain * ctx.load * self._tau_s


#: A count this close to complete is counted. Ten sums of 0.1 come to a hair
#: under 1, and a register that showed 0 for them would be one count behind.
_COUNT_SLACK = 1e-9

#: A float holds every whole number up to this many counts and not beyond, so
#: a register is exact up to here.
_EXACT_COUNTS = 2**53


@register_signal_model("counter")
class _Counter:
    """A register that accumulates a rate and wraps at its rollover."""

    def __init__(self, channel: CatalogChannel, owner: str) -> None:
        baseline = channel.baseline
        if baseline.kind == "constant":
            _only(baseline.params, ("value",), owner, "baseline")
            self._rates: tuple[tuple[str | None, float], ...] = (
                (None, _required(baseline, "value", owner, "baseline")),
            )
        elif baseline.kind == "by_state":
            if not baseline.params:
                raise SignalModelError(f"{owner} baseline of kind 'by_state' names no state")
            self._rates = tuple(
                (state, _number(rate, state, owner, "baseline")) for state, rate in baseline.params
            )
        else:
            raise SignalModelError(
                f"{owner} is a counter with a baseline of kind {baseline.kind!r}; its "
                "baseline is its rate, constant or by_state with one rate per state"
            )
        for state, rate in self._rates:
            if rate < 0:
                where = "" if state is None else f" in the state {state!r}"
                raise SignalModelError(
                    f"{owner} has a rate of {rate:g}{where}; a counter does not count down"
                )
        _only(
            channel.signal_params,
            ("rate_per_load", "rollover", "start"),
            owner,
            "signal_model.params",
        )
        if channel.noise.kind != "none" or channel.drift.kind != "none":
            raise SignalModelError(
                f"{owner} is a counter with noise of kind {channel.noise.kind!r} and drift of "
                f"kind {channel.drift.kind!r}; either would make its register go down, so a "
                "counter declares none of both"
            )
        if channel.unit_offset_sigma:
            raise SignalModelError(
                f"{owner} is a counter with a unit_offset_sigma of "
                f"{channel.unit_offset_sigma:g}; a register starts at its start value"
            )
        if channel.resolution is None or not channel.resolution > 0:
            raise SignalModelError(
                f"{owner} is a counter with a resolution of {channel.resolution}; the "
                "resolution is the size of one count, and a counter needs one above 0"
            )
        self._owner = owner
        self._step = float(channel.resolution)
        self._gain = _param(channel.signal_params, "rate_per_load", owner, default=0.0)
        if self._gain < 0:
            raise SignalModelError(
                f"{owner} has a rate_per_load of {self._gain:g}; a counter does not count down"
            )
        self._modulus = self._whole(channel.signal_params, "rollover", minimum=1)
        start = self._whole(channel.signal_params, "start", minimum=0)
        self._counts = float(start or 0)
        if self._modulus is not None and self._counts >= self._modulus:
            raise SignalModelError(
                f"{owner} starts at {self._counts * self._step:g}, which is not below its "
                f"rollover of {self._modulus * self._step:g}"
            )
        self._last_s: float | None = None

    def level(self, ctx: SampleContext) -> float:
        rate = self._rate(ctx)
        if self._last_s is not None:
            gap = _gap(self._owner, self._last_s, ctx.at_s)
            self._counts += rate * gap / self._step
            if self._modulus is not None:
                # Kept below the rollover, so the count stays exact however
                # long the run is.
                self._counts %= self._modulus
        self._last_s = ctx.at_s
        if self._counts >= _EXACT_COUNTS:
            raise SignalModelError(
                f"{self._owner} holds {self._counts:g} counts at {ctx.at_s:g} s, and a "
                "register is exact up to 2^53 counts; give the channel a rollover"
            )
        whole = math.floor(self._counts + _COUNT_SLACK)
        if self._modulus is not None:
            whole %= self._modulus
        return whole * self._step

    def _rate(self, ctx: SampleContext) -> float:
        """Units a second under one context: the rate of its state, and the load's share."""
        rate = self._gain * ctx.load
        for state, base in self._rates:
            if state is None or state == ctx.state:
                rate += base
                break
        else:
            states = ", ".join(str(state) for state, _ in self._rates)
            raise SignalModelError(
                f"{self._owner} has no rate for the state {ctx.state!r}; its states are {states}"
            )
        if not rate >= 0 or not math.isfinite(rate):
            raise SignalModelError(
                f"{self._owner} has a rate of {rate:g} at {ctx.at_s:g} s under a load of "
                f"{ctx.load:g}; a counter does not count down"
            )
        return rate

    def _whole(self, pairs: Sequence[tuple[str, Any]], name: str, *, minimum: int) -> int | None:
        """A parameter given in the channel's unit, as a whole number of counts."""
        if all(key != name for key, _ in pairs):
            return None
        value = _param(pairs, name, self._owner)
        counts = value / self._step
        whole = round(counts)
        if abs(counts - whole) > _COUNT_SLACK or whole < minimum:
            raise SignalModelError(
                f"{self._owner} has a {name} of {value:g}; it is a whole number of counts of "
                f"{self._step:g}, and {minimum} of them or more"
            )
        if whole > _EXACT_COUNTS:
            raise SignalModelError(
                f"{self._owner} has a {name} of {value:g}, which is above 2^53 counts; a "
                "register is exact up to there"
            )
        return whole
