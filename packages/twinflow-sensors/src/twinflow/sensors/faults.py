"""Fault transforms: the faults of one channel, applied to its samples.

WP-P3-04, docs/design/iot-fleet.md 5.2 step 3 and 5.12, and
docs/design/variability-and-faults.md C.1 and C.4. A catalog entry declares
failure modes. Each one names a `kind`, and a `FaultInjector` looks the kind
up in a registry, the way `bind_channel` looks up a signal-model kind. An
instance of a mode has an onset and may have an end, and while it is active
its transform changes the value of each sample.

This is the telemetry layer of C.1: a fault here changes what a channel
reports and nothing the twin does. A fault that changes the twin, such as
bearing wear, is the physical layer and is not a transform. The vibration
entry declares one, of kind `power_law_ramp`, which
`twinflow.sensors.vibration` models. An injector refuses a mode whose kind
has no transform and lists the kinds that have one.

A transform takes the clean sample and returns the value the device reports.
It never draws from the channel's noise stream or drift stream, which is
rule R6 of the variability design: the clean series of a channel is the same
with a fault and without one. A transform that needs randomness draws from
the stream of its instance, `fault_stream(catalog_id, instance_id)`, which
is `fault.<fault_id>.<instance_id>.progression` (5.2). The class id is in
the name once: an instance id that starts with it, as `F-DEV-DRIFT.0003`
does, gives the stream its serial.

Five kinds have a transform. Their parameters carry the names C.4 gives the
fault class each belongs to:

    drift        F-DEV-DRIFT    {drift_rate_per_day, sigma_per_sqrt_day, sign}
                 a slope from the onset, a random walk from the onset, or
                 both. `sign` is 1 or -1 and defaults to 1. The walk takes
                 one draw per active sample.
    stuck_at     F-DEV-STUCK    {mode, stuck_value}
                 `mode` is last, fixed, rail_high, rail_low, or nan. `last`
                 holds the value of the last sample before the onset, or of
                 the first sample when none came before. `fixed` holds
                 `stuck_value`. A rail is the bound of the channel's
                 `range`. `nan` reports not-a-number.
    calibration  F-DEV-CALIB    {gain_error, offset_error}
                 the value times `1 + gain_error`, plus `offset_error`.
    noise_up     F-DEV-NOISEUP  {sigma_multiplier, duty_cycle, burst_len_mean}
                 the noise term of the sample scaled by the multiplier. The
                 noise that is scaled is the channel's own. `duty_cycle` is
                 the share of active samples the noise is raised on. It
                 defaults to 1, which takes no draw. Below 1 it takes one
                 draw per active sample.
    dropout      F-DEV-DROP     {probability, burst_len_mean}
                 the sample is not reported, with this probability. It
                 defaults to 1, which mutes the channel and takes no draw.
                 Below 1 it takes one draw per active sample.

Intermittent faults. A `probability` or a `duty_cycle` below 1 makes the
fault act on some active samples and not on others. Without `burst_len_mean`
each sample is decided alone. With it the samples the fault acts on come in
runs whose length is geometric with that mean, at least 1, and the share of
samples acted on over a long run is still the `probability` or the
`duty_cycle`. The two-state chain behind it starts a run with probability
`f / (m * (1 - f))` and continues one with probability `1 - 1 / m`, for a
share `f` and a mean `m`. A share above `m / (m + 1)` would need a start
probability above 1 and is refused. The chain is off at the onset.

The parameters of an instance are the mode's catalog `params` with the
instance's own laid over them. A parameter a transform does not read is
refused by name when the injector is built.

The chain. When several faults are active on one sample, their transforms
run in the order the entry declares the modes (5.2 step 3), and two
instances of one mode run by onset, then by instance id. Each takes the
value the one before it returned. A dropped sample stays dropped, and every
active transform still takes its draws, so the draws of one instance do not
depend on another.

An `ObservedSample` carries the reported value beside the answer key: the
clean value, a tag `kind:mode_id` for each active fault, and the instance
ids. The answer key is ground truth. It goes to the ground-truth store and
never travels with the reading (5.12).

The detectable instant. C.3 defines `detectable_from` as the earliest sim
time at which the effect of a fault on the observed signal exceeds `k` noise
standard deviations, computed from the fault parameters and the declared
sensor model. `FaultInjector.detectable_from` is that instant for one
instance, taken alone, with the noise the channel declares:

    drift        with a slope, the instant the slope alone reaches the
                 threshold. With a walk and no slope, the instant the root
                 mean square of the walk reaches it.
    stuck_at     `fixed` and the rails: the onset when the held value is
                 further than the threshold from the level, and never
                 otherwise. `nan`: the onset. `last`: never, since a held
                 last value sits inside the noise and its signature is a
                 spread that collapses. `last` on a counter channel: the
                 first sample whose count is not the one held.
    calibration  the onset when `gain_error * level + offset_error` is
                 beyond the threshold, and never otherwise.
    noise_up     never: it moves the spread and leaves the level.
    dropout      the onset.

Never is None, and so is an instant at or after the instance clears.

A held register is the one case that needs the samples. A counter has no
noise, so its effect shows once the count goes past the one held, and that
waits for the shaft to turn. The caller gives `contexts`, the context of each
sample of the channel in time order from before the onset, and the counter
model of the channel is run over them. It takes no draw. The instant is that
of a sample and not of a count between two, because the channel reports at its
samples and nothing sooner. An instance held past the last context without a
change gives None. That a counter is read this way is an ASSUMPTION of this
module, since C.3 gives no rule for a fault.

`sensor_mode_compatibility` says which modes a detector's guess stands for
when its alarms are scored: every mode of the fault class it names. The rule
is an ASSUMPTION of this module, and the one
`twinflow.sensors.node_faults` makes for the faults of an edge node.

Not here: the `quality` of a reading, the rounding of step 4 (the caller
rounds the reported value with `BoundChannel.quantize`), and the
device-scope and network faults of
C.4, which act on a session and not on a sample. The fault schedule of C.2
is `twinflow.sensors.fault_schedule`, and gives an injector its instances. The
entry-point group of 5.3 is not read, so a transform registers through
`register_fault_mode` only.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from twinflow.config import nearest
from twinflow.sensors.catalog import (
    CatalogChannel,
    CatalogEntry,
    CatalogFailureMode,
    SensorCatalog,
)
from twinflow.sensors.signal_models import ChannelSample, SampleContext, bind_channel, noise_sd

__all__ = [
    "FAULT_TRANSFORMS",
    "FaultContext",
    "FaultInjector",
    "FaultInstance",
    "FaultTransform",
    "FaultTransformError",
    "FaultTransformRegistry",
    "ObservedSample",
    "detectable_instant",
    "fault_stream",
    "register_fault_mode",
    "sensor_mode_compatibility",
]

_DAY_S = 86400.0


class FaultTransformError(ValueError):
    """A fault an injector cannot apply as declared, or a sample it cannot take."""


@dataclass(frozen=True, slots=True)
class FaultInstance:
    """One instance of a failure mode on one device: when it acts and with what."""

    #: Unique in a run, such as `F-DEV-STUCK.0007`.
    instance_id: str
    #: A `failure_modes[].mode_id` of the device's catalog entry.
    mode_id: str
    #: Sim time the effect starts, seconds. The fault is active from this instant.
    onset_s: float
    #: Sim time the effect ends, seconds. The fault is not active at this
    #: instant. None for a fault that does not clear.
    clear_s: float | None = None
    #: Parameters of this instance, laid over the `params` the mode declares.
    params: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not math.isfinite(self.onset_s):
            raise FaultTransformError(f"{self.instance_id} has an onset of {self.onset_s}")
        if self.clear_s is not None and not self.clear_s > self.onset_s:
            raise FaultTransformError(
                f"{self.instance_id} clears at {self.clear_s:g} s, which is not after "
                f"its onset at {self.onset_s:g} s"
            )

    def active(self, at_s: float) -> bool:
        """Whether the fault acts on a sample taken at `at_s`."""
        return self.onset_s <= at_s and (self.clear_s is None or at_s < self.clear_s)


@dataclass(frozen=True, slots=True)
class ObservedSample:
    """One sample as the device reports it, with the answer key beside it."""

    at_s: float
    #: What the device reports. None when the sample was dropped.
    observed_value: float | None
    unit: str
    #: The value with no fault. Ground truth: a detector does not read it.
    clean_value: float
    #: `kind:mode_id` of each fault active on the sample, in chain order.
    #: Ground truth.
    fault_tags: tuple[str, ...] = ()
    #: The instance id of each fault active on the sample, in chain order.
    #: Ground truth.
    fault_instance_ids: tuple[str, ...] = ()


class FaultTransform(Protocol):
    """What one instance of a fault does to the samples of its channel."""

    #: Whether `apply` draws from the generator of the instance.
    draws: bool

    def idle(self, value: float | None, sample: ChannelSample) -> None:
        """See a sample the fault is not active on."""
        ...

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        """The value after this fault, given the value the chain holds so far.

        `value` is None once a sample is dropped. `rng` is the generator of
        the instance, or None for a transform that does not draw.
        """
        ...

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        """The earliest instant the effect of the fault is beyond `threshold`.

        `level` is the fault-free level of the channel, for a fault whose
        effect depends on it. None when the effect never gets there.
        """
        ...


@dataclass(frozen=True, slots=True)
class FaultContext:
    """What a transform factory is handed: the mode, the instance, and the channel."""

    mode: CatalogFailureMode
    instance: FaultInstance
    channel: CatalogChannel
    #: `type_id.channel_id mode_id (instance_id)`, for messages.
    owner: str
    #: The mode's catalog `params` with the instance's laid over them.
    params: Mapping[str, Any]


TransformFactory = Callable[[FaultContext], FaultTransform]


class FaultTransformRegistry:
    """The transforms registered for the fault kinds, one per kind."""

    def __init__(self) -> None:
        self._factories: dict[str, TransformFactory] = {}

    def register(self, kind: str) -> Callable[[TransformFactory], TransformFactory]:
        """Register the decorated factory for one kind. A kind has one provider."""

        def decorator(factory: TransformFactory) -> TransformFactory:
            if kind in self._factories:
                raise FaultTransformError(
                    f"fault kind {kind!r} has two providers: "
                    f"{_provider(self._factories[kind])} and {_provider(factory)}"
                )
            self._factories[kind] = factory
            return factory

        return decorator

    def kinds(self) -> tuple[str, ...]:
        """The kinds that have a transform, in the order they were registered."""
        return tuple(self._factories)

    def build(self, context: FaultContext) -> FaultTransform:
        """A new transform for one instance, holding no state from any other."""
        factory = self._factories.get(context.mode.kind)
        if factory is None:
            raise FaultTransformError(
                f"{context.owner} is of kind {context.mode.kind!r}, which has no transform; "
                f"the kinds with one are {', '.join(self.kinds()) or 'none'}"
            )
        return factory(context)


def _provider(factory: TransformFactory) -> str:
    return f"{factory.__module__}.{getattr(factory, '__qualname__', repr(factory))}"


#: The registry a `FaultInjector` reads unless it is handed another.
FAULT_TRANSFORMS = FaultTransformRegistry()
register_fault_mode = FAULT_TRANSFORMS.register


def fault_stream(catalog_id: str, instance_id: str, quantity: str = "progression") -> str:
    """The name of the RNG stream one fault instance draws from.

    It is `fault.<fault_id>.<instance_id>.<quantity>` of
    variability-and-faults.md A.2, whose example is
    `fault.F-MECH-BEARING.0003.progression`. An instance id that starts with
    its class id and a dot gives the stream what follows the dot.
    """
    prefix = f"{catalog_id}."
    serial = instance_id[len(prefix) :] if instance_id.startswith(prefix) else instance_id
    return f"fault.{catalog_id}.{serial}.{quantity}"


class FaultInjector:
    """The faults of one channel of one device, applied to its samples in time order.

    `instances` is the schedule of the device. The injector takes the
    instances whose mode targets this channel and leaves the rest to the
    injectors of the other channels. `instances` reports the ones it took.
    An instance whose mode the entry does not declare is refused.

    `rngs` maps an instance id to the generator of `fault_stream` for that
    instance. An instance whose transform draws needs one.
    """

    def __init__(
        self,
        entry: CatalogEntry,
        channel_id: str,
        instances: Sequence[FaultInstance],
        *,
        rngs: Mapping[str, Any] | None = None,
        registry: FaultTransformRegistry = FAULT_TRANSFORMS,
    ) -> None:
        channel = entry.channel(channel_id)
        modes = {mode.mode_id: (order, mode) for order, mode in enumerate(entry.failure_modes)}
        rngs = rngs or {}
        seen: set[str] = set()
        chain: list[tuple[tuple[int, float, str], _Link]] = []
        for instance in instances:
            if instance.instance_id in seen:
                raise FaultTransformError(
                    f"{entry.type_id} was given two fault instances named {instance.instance_id}"
                )
            seen.add(instance.instance_id)
            if instance.mode_id not in modes:
                hint = nearest(instance.mode_id, list(modes))
                raise FaultTransformError(
                    f"{instance.instance_id} is of mode {instance.mode_id!r}, which "
                    f"{entry.type_id} does not declare; "
                    + (
                        f"did you mean {hint!r}?"
                        if hint
                        else f"its modes are {', '.join(modes) or 'none'}"
                    )
                )
            order, mode = modes[instance.mode_id]
            if mode.target_channel != channel_id:
                continue
            owner = f"{entry.type_id}.{channel_id} {mode.mode_id} ({instance.instance_id})"
            params = {**dict(mode.params), **dict(instance.params)}
            context = FaultContext(mode, instance, channel, owner, params)
            transform = registry.build(context)
            rng = rngs.get(instance.instance_id)
            if transform.draws and rng is None:
                raise FaultTransformError(
                    f"{owner} draws, and no generator was given for its stream "
                    f"{fault_stream(mode.catalog_id, instance.instance_id)}"
                )
            link = _Link(instance, f"{mode.kind}:{mode.mode_id}", transform, rng)
            chain.append(((order, instance.onset_s, instance.instance_id), link))
        self._owner = f"{entry.type_id}.{channel_id}"
        self._entry = entry
        self._registry = registry
        self._chain = tuple(link for _, link in sorted(chain, key=lambda item: item[0]))
        self._last_s: float | None = None

    @property
    def instances(self) -> tuple[FaultInstance, ...]:
        """The instances this injector applies, in chain order."""
        return tuple(link.instance for link in self._chain)

    def apply(self, sample: ChannelSample) -> ObservedSample:
        """The sample as the device reports it."""
        if self._last_s is not None and sample.at_s < self._last_s:
            raise FaultTransformError(
                f"{self._owner} was handed a sample at {sample.at_s:g} s after one at "
                f"{self._last_s:g} s; samples go in time order"
            )
        self._last_s = sample.at_s
        value: float | None = sample.clean_value
        tags: list[str] = []
        ids: list[str] = []
        for link in self._chain:
            if link.instance.active(sample.at_s):
                value = link.transform.apply(value, sample, link.rng)
                tags.append(link.tag)
                ids.append(link.instance.instance_id)
            else:
                link.transform.idle(value, sample)
        return ObservedSample(
            at_s=sample.at_s,
            observed_value=value,
            unit=sample.unit,
            clean_value=sample.clean_value,
            fault_tags=tuple(tags),
            fault_instance_ids=tuple(ids),
        )

    def series(self, samples: Sequence[ChannelSample]) -> tuple[ObservedSample, ...]:
        """One observed sample per sample, in the order given."""
        return tuple(self.apply(sample) for sample in samples)

    def detectable_from(
        self,
        instance_id: str,
        *,
        level: float | None = None,
        k: float = 3.0,
        contexts: Sequence[SampleContext] | None = None,
    ) -> float | None:
        """The earliest instant the effect of one instance is beyond `k` noise deviations.

        The `detectable_from` of variability-and-faults.md C.3, with `k` its
        `scoring.detectability_k`. The noise is the channel's declared noise,
        and the instance is taken alone, as if no other fault were active.
        `level` is the fault-free level of the channel, which a stuck value
        and a calibration loss are measured against. `contexts` are those of
        the samples of the channel, which a register that holds its last
        count is measured over. None when the effect never gets that far, or
        not before the instance clears.
        """
        for link in self._chain:
            if link.instance.instance_id == instance_id:
                return detectable_instant(
                    self._entry,
                    link.instance,
                    level=level,
                    k=k,
                    registry=self._registry,
                    contexts=contexts,
                )
        raise FaultTransformError(
            f"{self._owner} applies no instance named {instance_id}; it applies "
            + (", ".join(link.instance.instance_id for link in self._chain) or "none")
        )


def detectable_instant(
    entry: CatalogEntry,
    instance: FaultInstance,
    *,
    level: float | None = None,
    k: float = 3.0,
    registry: FaultTransformRegistry = FAULT_TRANSFORMS,
    contexts: Sequence[SampleContext] | None = None,
) -> float | None:
    """The earliest instant the effect of one fault instance is beyond `k` noise deviations.

    What `FaultInjector.detectable_from` returns, for an instance that is in
    no injector. It reads the parameters and the declared noise and draws
    nothing, so an instance whose transform draws needs no generator here. A
    schedule calls it to write the answer key of each fault.

    A register that holds its last count needs `contexts`, the context of
    each sample of its channel in time order from before the onset.
    """
    mode = next((mode for mode in entry.failure_modes if mode.mode_id == instance.mode_id), None)
    if mode is None:
        raise FaultTransformError(
            f"{instance.instance_id} is of mode {instance.mode_id!r}, which "
            f"{entry.type_id} does not declare"
        )
    owner = f"{entry.type_id}.{mode.target_channel} {mode.mode_id} ({instance.instance_id})"
    params = {**dict(mode.params), **dict(instance.params)}
    context = FaultContext(mode, instance, entry.channel(mode.target_channel), owner, params)
    deviation = noise_sd(entry, mode.target_channel)
    transform = registry.build(context)
    if not k > 0:
        raise FaultTransformError(f"k is {k:g}, which is not above 0")
    if isinstance(transform, _StuckAt) and transform.holds_a_count:
        return _count_falls_behind(entry, context, transform, contexts)
    at_s = transform.detectable_from(k * deviation, level)
    if at_s is None or (instance.clear_s is not None and at_s >= instance.clear_s):
        return None
    return at_s


def _count_falls_behind(
    entry: CatalogEntry,
    context: FaultContext,
    transform: _StuckAt,
    contexts: Sequence[SampleContext] | None,
) -> float | None:
    """The first sample at which a held register reports a count that is not the true one."""
    if contexts is None:
        raise FaultTransformError(
            f"{context.owner} holds a count, which shows once the register would have moved, "
            "and no contexts of the samples were given"
        )
    channel = bind_channel(entry, context.mode.target_channel)
    for ctx in contexts:
        # A counter declares no noise and no drift, so the model takes no draw.
        sample = channel.sample(ctx, None)
        if not context.instance.active(ctx.at_s):
            transform.idle(sample.clean_value, sample)
        elif transform.apply(sample.clean_value, sample, None) != sample.clean_value:
            return ctx.at_s
    return None


@dataclass(frozen=True, slots=True)
class _Link:
    """One instance in the chain of an injector."""

    instance: FaultInstance
    tag: str
    transform: FaultTransform
    rng: Any


# Reading the parameters of an instance.


def _only(context: FaultContext, allowed: Sequence[str]) -> None:
    for name in context.params:
        if name not in allowed:
            hint = nearest(name, list(allowed))
            reads = ", ".join(sorted(allowed)) or "no parameter"
            raise FaultTransformError(
                f"{context.owner} has a parameter {name!r} its kind does not read; "
                + (f"did you mean {hint!r}?" if hint else f"it reads: {reads}")
            )


def _number(context: FaultContext, name: str, default: float | None = None) -> float:
    value = context.params.get(name, default)
    if value is None:
        raise FaultTransformError(f"{context.owner} needs the parameter {name}")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise FaultTransformError(f"{context.owner} has {name} {value!r}, which is not a number")
    return float(value)


class _Stateless:
    """A transform that learns nothing from a sample it is not active on."""

    draws = False

    def idle(self, value: float | None, sample: ChannelSample) -> None:
        return None


def _level(context_owner: str, level: float | None) -> float:
    if level is None:
        raise FaultTransformError(
            f"{context_owner} is measured against the level of the channel, and none was given"
        )
    return level


class _Intermittent:
    """Which active samples a fault acts on: all of them, some by chance, or runs.

    `share` is the long-run share of active samples acted on. With no
    `burst_len_mean` each sample is decided alone, by one draw against the
    share. With one, a two-state chain decides: off to on with the start
    probability, on to on with the stay probability, so the runs of on are
    geometric with the mean given and the share over a long run is `share`.
    """

    def __init__(self, context: FaultContext, share_name: str) -> None:
        self._share = _number(context, share_name, 1.0)
        if not 0 < self._share <= 1:
            raise FaultTransformError(
                f"{context.owner} has a {share_name} of {self._share:g}, "
                "which is not above 0 and at most 1"
            )
        self.draws = self._share < 1
        self._start = self._share
        self._stay = self._share
        if "burst_len_mean" in context.params:
            mean = _number(context, "burst_len_mean")
            if not mean >= 1:
                raise FaultTransformError(
                    f"{context.owner} has a burst_len_mean of {mean:g}, which is below 1 sample"
                )
            if not self.draws:
                raise FaultTransformError(
                    f"{context.owner} has a burst_len_mean and a {share_name} of 1, "
                    "which acts on every sample and leaves no run to give a length"
                )
            start = self._share / (mean * (1.0 - self._share))
            # The largest share a mean reaches puts the start probability at 1,
            # and the division lands a rounding error above it.
            self._start = min(start, 1.0)
            self._stay = 1.0 - 1.0 / mean
            if not math.isclose(start, self._start, rel_tol=1e-9):
                raise FaultTransformError(
                    f"{context.owner} has a {share_name} of {self._share:g} in runs of mean "
                    f"{mean:g}, and runs that long reach a share of {mean / (mean + 1):g} at most"
                )
        self._on = False

    def acts(self, rng: Any) -> bool:
        """Whether the fault acts on this active sample. One draw when it draws."""
        if not self.draws:
            return True
        self._on = float(rng.random()) < (self._stay if self._on else self._start)
        return self._on


# The five kinds.


@register_fault_mode("drift")
class _Drift(_Stateless):
    """A slope from the onset, a random walk from the onset, or both."""

    def __init__(self, context: FaultContext) -> None:
        _only(context, ("drift_rate_per_day", "sigma_per_sqrt_day", "sign"))
        self._rate = _number(context, "drift_rate_per_day", 0.0)
        self._sigma = _number(context, "sigma_per_sqrt_day", 0.0)
        self._sign = _number(context, "sign", 1.0)
        if self._rate < 0 or self._sigma < 0:
            raise FaultTransformError(
                f"{context.owner} has a negative drift_rate_per_day or sigma_per_sqrt_day; "
                "the direction of a drift is its sign"
            )
        if self._rate == 0 and self._sigma == 0:
            raise FaultTransformError(
                f"{context.owner} has neither a drift_rate_per_day nor a sigma_per_sqrt_day "
                "above 0, so it changes nothing"
            )
        if self._sign not in (1.0, -1.0):
            raise FaultTransformError(
                f"{context.owner} has a sign of {self._sign:g}; a sign is 1 or -1"
            )
        self.draws = self._sigma > 0
        self._onset_s = context.instance.onset_s
        self._last_s = self._onset_s
        self._walk = 0.0

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        if self._rate > 0:
            return self._onset_s + threshold / self._rate * _DAY_S
        return self._onset_s + (threshold / self._sigma) ** 2 * _DAY_S

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        if self.draws:
            gap_days = (sample.at_s - self._last_s) / _DAY_S
            self._walk += self._sigma * math.sqrt(gap_days) * float(rng.normal(0.0, 1.0))
            self._last_s = sample.at_s
        if value is None:
            return None
        slope = self._sign * self._rate * (sample.at_s - self._onset_s) / _DAY_S
        return value + slope + self._walk


_STUCK_MODES = ("last", "fixed", "rail_high", "rail_low", "nan")


class _StuckAt:
    """The channel reports one value whatever it measures."""

    draws = False

    def __init__(self, context: FaultContext) -> None:
        _only(context, ("mode", "stuck_value"))
        mode = context.params.get("mode")
        if mode not in _STUCK_MODES:
            raise FaultTransformError(
                f"{context.owner} has a mode of {mode!r}; the modes of a stuck-at fault "
                f"are {', '.join(_STUCK_MODES)}"
            )
        if (mode == "fixed") != ("stuck_value" in context.params):
            raise FaultTransformError(
                f"{context.owner} has a mode of {mode!r}; stuck_value goes with the mode "
                "fixed and with no other"
            )
        self._follow = mode == "last"
        #: Whether what is held is the last count of a register.
        self.holds_a_count = self._follow and context.channel.signal_kind == "counter"
        self._owner = context.owner
        self._onset_s = context.instance.onset_s
        self._held: float | None = None
        if mode == "fixed":
            self._held = _number(context, "stuck_value")
        elif mode == "nan":
            self._held = math.nan
        elif mode in ("rail_high", "rail_low"):
            if context.channel.range is None:
                raise FaultTransformError(
                    f"{context.owner} holds a rail, and the channel declares no range; "
                    "declare the range, or use the mode fixed with a stuck_value"
                )
            low, high = context.channel.range
            self._held = high if mode == "rail_high" else low

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        if self._follow:
            return None
        held = self._held
        if held is None or math.isnan(held):
            return self._onset_s
        return self._onset_s if abs(held - _level(self._owner, level)) > threshold else None

    def idle(self, value: float | None, sample: ChannelSample) -> None:
        if self._follow and value is not None:
            self._held = value

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        if self._held is None:
            # No sample came before the onset, so the first value is the one held.
            self._held = value
        return self._held if value is not None else None


#: Registered by a call and not as a decorator, which would leave the name a
#: factory: `detectable_instant` asks whether a transform is this class.
register_fault_mode("stuck_at")(_StuckAt)


@register_fault_mode("calibration")
class _Calibration(_Stateless):
    """A gain error, an offset error, or both."""

    def __init__(self, context: FaultContext) -> None:
        _only(context, ("gain_error", "offset_error"))
        self._gain = _number(context, "gain_error", 0.0)
        self._offset = _number(context, "offset_error", 0.0)
        if self._gain == 0 and self._offset == 0:
            raise FaultTransformError(
                f"{context.owner} has neither a gain_error nor an offset_error other than 0, "
                "so it changes nothing"
            )
        self._owner = context.owner
        self._onset_s = context.instance.onset_s

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        effect = self._gain * _level(self._owner, level) + self._offset
        return self._onset_s if abs(effect) > threshold else None

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        if value is None:
            return None
        return value * (1.0 + self._gain) + self._offset


@register_fault_mode("noise_up")
class _NoiseUp(_Stateless):
    """The noise of the channel, scaled."""

    def __init__(self, context: FaultContext) -> None:
        _only(context, ("sigma_multiplier", "duty_cycle", "burst_len_mean"))
        self._multiplier = _number(context, "sigma_multiplier")
        if not self._multiplier > 1:
            raise FaultTransformError(
                f"{context.owner} has a sigma_multiplier of {self._multiplier:g}, "
                "which is not above 1"
            )
        self._raised = _Intermittent(context, "duty_cycle")
        self.draws = self._raised.draws

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        return None

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        # The draw comes first, so a sample another fault dropped still takes it.
        raised = self._raised.acts(rng)
        if value is None or not raised:
            return value
        return value + (self._multiplier - 1.0) * sample.noise


@register_fault_mode("dropout")
class _Dropout(_Stateless):
    """The sample is not reported, always or with a probability."""

    def __init__(self, context: FaultContext) -> None:
        _only(context, ("probability", "burst_len_mean"))
        self._dropped = _Intermittent(context, "probability")
        self.draws = self._dropped.draws
        self._onset_s = context.instance.onset_s

    def detectable_from(self, threshold: float, level: float | None) -> float | None:
        return self._onset_s

    def apply(self, value: float | None, sample: ChannelSample, rng: Any) -> float | None:
        return None if self._dropped.acts(rng) else value


def _class_compatibility(
    modes: Mapping[str, str], guess_classes: Mapping[str, str] | None, noun: str
) -> dict[str, tuple[str, ...]]:
    """Each guess, and the modes of its fault class it stands for beyond itself.

    `modes` maps a mode to its fault class, and `guess_classes` a guess that
    is no mode to the class it names. `noun` is what a refusal calls a mode.
    """
    classes: dict[str, list[str]] = {}
    for mode_id, fault_id in modes.items():
        classes.setdefault(fault_id, []).append(mode_id)
    guesses = dict(modes)
    for guess, fault_id in (guess_classes or {}).items():
        if guess in modes:
            raise ValueError(f"{guess!r} is a {noun}, of the class {modes[guess]}")
        if fault_id not in classes:
            raise ValueError(f"no {noun} of the class {fault_id!r} is built")
        guesses[guess] = fault_id
    stands_for = {
        guess: tuple(sorted(mode for mode in classes[fault_id] if mode != guess))
        for guess, fault_id in guesses.items()
    }
    return {guess: modes_ for guess, modes_ in sorted(stands_for.items()) if modes_}


def sensor_mode_compatibility(
    catalog: SensorCatalog, guess_classes: Mapping[str, str] | None = None
) -> dict[str, tuple[str, ...]]:
    """Each mode a detector may guess, and the modes it stands for beyond itself.

    A guess stands for every failure mode of `catalog` that is of its fault
    class, on any sensor type. The result is what the `MttdAccountant` of
    `twinflow.fleet` takes as `compatible_modes`, and the accountant holds a
    detection to its device and its channel. A mode that is the one mode of
    its class has no entry, since a guess stands for itself with no rule.

    `guess_classes` gives the fault class of a guess that is no mode of the
    catalog, such as a check that sees a held value and not which mode holds
    it. A class with no mode in the catalog, a guess that is a mode already,
    and a mode id the catalog gives two classes raise a `ValueError`.
    """
    modes: dict[str, str] = {}
    for entry in catalog.entries:
        for mode in entry.failure_modes:
            known = modes.setdefault(mode.mode_id, mode.catalog_id)
            if known != mode.catalog_id:
                raise ValueError(
                    f"{mode.mode_id!r} is of two fault classes, {known} and {mode.catalog_id}"
                )
    return _class_compatibility(modes, guess_classes, "sensor fault mode")
