"""One device of a catalog type, sampled in the order the design gives the chain.

WP-P3-03 and WP-P3-04, docs/design/iot-fleet.md 5.2 and 5.3. The parts of
the chain each have a module: `signal_models` samples a channel, `faults`
changes what it reports, `deadband` decides what is published, `records`
splits a sample into its reading and its answer key, and `sparkplug` carries
a metric. A `CatalogDevice` is the one place they are put in order, so no
caller rounds before a fault or offers a dropped sample to a deadband.

For each channel of its entry, one sample goes through steps 2 to 5 of 5.2:

2. The model of the channel's kind gives the level, and the unit offset, the
   drift, and the noise are added to it. That sum is the clean value.
3. The faults active on the channel change it, in the order the entry
   declares their modes.
4. What is left is rounded to the channel's resolution. The clean value is
   not rounded, since it is the answer key and not a reading.
5. The deadband publishes the sample or holds it back. A sample a dropout
   removed is never offered to it.

A channel is published as `Float`, as `Double`, or as one of the eight
whole-number datatypes from `Int8` to `UInt64`. A whole-number channel
declares a resolution that is a whole number, so step 4 leaves a whole
number, and its reading and its metric carry an `int`. A value the datatype
cannot carry, a negative one on an unsigned channel or one past the width,
is refused when it is sampled: nothing here wraps it or holds it at a limit.

A published sample becomes a reading, numbered from zero on its channel. A
sample of any of the three ends, published, held back, or dropped, becomes
an answer-key record.

The device is bound to its address. `SparkplugIds` names it, the UNS path of
a channel is that address with the channel's `uns_parameter`, and
`metric_specs` declares one Sparkplug metric per channel under the same
parameter name. `ddata` hands the published values of one instant to an
`EdgeNodeSession`.

Every generator is injected. The device asks `streams` for the generator of
each stream it draws from, by name, and asks once for each name: the unit
offsets of the device, the noise of each channel, the drift of a channel
that drifts, and one stream for each fault instance. A fault never draws
from a channel's stream (rule R6 of docs/design/variability-and-faults.md),
so a device with a fault and one without report the same clean values.

`due` names the channels whose cadence has come round, so a caller that
steps the clock samples each channel at the interval its `publish_policy`
declares.

Not here: step 1 of 5.2, which reads the state of the twin through
`attaches_to`, so the caller gives the `SampleContext`. A coroutine on the
sim clock, so the caller steps it. A channel whose datatype is not a number,
such as `Boolean`, `String`, or an array. Clipping to `range`, on which 5.2 step 4
and variability-and-faults.md B.10 disagree. Store and forward, so
`BufferCounters.dropped` and `buffered` stay at zero.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.config import UnsPath
from twinflow.sensors.catalog import CatalogEntry
from twinflow.sensors.deadband import (
    BufferCounters,
    DeadbandDecision,
    DeadbandFilter,
    DeadbandPolicy,
    deadband_for,
)
from twinflow.sensors.device_clock import ClockStamp
from twinflow.sensors.faults import (
    FAULT_TRANSFORMS,
    FaultInjector,
    FaultInstance,
    FaultTransformRegistry,
    ObservedSample,
    fault_stream,
)
from twinflow.sensors.records import Disposition, ground_truth_record, reading_record
from twinflow.sensors.signal_models import (
    SIGNAL_MODELS,
    BoundChannel,
    SampleContext,
    SignalModelRegistry,
    bind_channel,
    drift_stream,
    noise_stream,
    provision_unit_offsets,
    unit_offset_stream,
)
from twinflow.sensors.sparkplug import DataType, EdgeNodeSession, Message, MetricSpec, SparkplugIds

__all__ = [
    "CatalogDevice",
    "CatalogDeviceError",
    "ChannelOutcome",
    "changed_metrics",
]

#: The whole-number datatypes, each with the least and the greatest value it
#: carries.
_WHOLE: dict[DataType, tuple[int, int]] = {
    DataType.Int8: (-(2**7), 2**7 - 1),
    DataType.Int16: (-(2**15), 2**15 - 1),
    DataType.Int32: (-(2**31), 2**31 - 1),
    DataType.Int64: (-(2**63), 2**63 - 1),
    DataType.UInt8: (0, 2**8 - 1),
    DataType.UInt16: (0, 2**16 - 1),
    DataType.UInt32: (0, 2**32 - 1),
    DataType.UInt64: (0, 2**64 - 1),
}

#: The datatypes a sampled channel is published as.
_SAMPLED = (DataType.Float, DataType.Double, *_WHOLE)


class CatalogDeviceError(ValueError):
    """A device that cannot be built from its entry, or a sample it cannot take."""


@dataclass(frozen=True, slots=True)
class ChannelOutcome:
    """What became of one sample of one channel."""

    channel_id: str
    #: The Sparkplug metric name of the channel, which is its `uns_parameter`.
    metric: str
    #: The sample after the faults and the rounding. It holds the answer key,
    #: so it goes no further than the caller that scores a detector.
    observed: ObservedSample
    disposition: Disposition
    #: What the deadband decided. None for a sample a dropout removed.
    decision: DeadbandDecision | None
    #: The reading the device publishes. None unless the sample is published.
    reading: Mapping[str, Any] | None
    #: The answer-key record of the sample. Every sample has one.
    ground_truth: Mapping[str, Any]


@dataclass(slots=True)
class _Channel:
    bound: BoundChannel
    metric: str
    path: UnsPath
    noise_rng: Any
    drift_rng: Any
    injector: FaultInjector
    deadband: DeadbandFilter
    #: The least and the greatest value of a whole-number datatype. None for
    #: a channel published as Float or Double.
    whole: tuple[int, int] | None = None
    seq: int = 0
    last_s: float | None = None


class CatalogDevice:
    """One device of one catalog entry, at one address.

    `streams` returns the generator of a named stream, and
    `twinflow.rng.generator_for` with the seed of the run is what a caller
    passes. `faults` are the instances of this device, as
    `SensorFaultSchedule.for_device` returns them. `deadband` is one policy
    for every channel, or a policy for each channel id it names. A channel
    with no policy publishes every sample.
    """

    def __init__(
        self,
        entry: CatalogEntry,
        ids: SparkplugIds,
        streams: Callable[[str], Any],
        *,
        faults: Sequence[FaultInstance] = (),
        deadband: DeadbandPolicy | Mapping[str, DeadbandPolicy] | None = None,
        signal_models: SignalModelRegistry = SIGNAL_MODELS,
        fault_transforms: FaultTransformRegistry = FAULT_TRANSFORMS,
    ) -> None:
        if not ids.device_id:
            raise CatalogDeviceError(
                f"{entry.type_id} was given the address of edge node {ids.edge_node_id!r} with "
                "no device id; a device is a level below its edge node"
            )
        self._entry = entry
        self._ids = ids
        self._streams = streams
        self._generators: dict[str, Any] = {}
        #: The five counts of INV-SF-1 for this device. Every channel moves them.
        self.counters = BufferCounters()
        #: How many samples a dropout removed. They are in no count of `counters`.
        self.dropouts = 0
        #: How many samples the device numbered while its edge node had no
        #: connection. They are in the `dropped` of `counters`.
        self.unsent = 0
        policies = self._policies(deadband)
        faults = tuple(faults)
        catalog_ids = {mode.mode_id: mode.catalog_id for mode in entry.failure_modes}
        targets = {mode.mode_id: mode.target_channel for mode in entry.failure_modes}
        offsets = provision_unit_offsets(entry, self._generator(unit_offset_stream(ids.device_id)))
        self._channels: dict[str, _Channel] = {}
        for channel in entry.channels:
            owner = f"{entry.type_id}.{channel.channel_id}"
            datatype = DataType[channel.datatype]
            if datatype not in _SAMPLED:
                raise CatalogDeviceError(
                    f"{owner} is of datatype {channel.datatype}, and a sampled channel is "
                    "published as Float, as Double, or as a whole number from Int8 to UInt64"
                )
            whole = _WHOLE.get(datatype)
            if whole is not None and not _whole_steps(channel.resolution):
                raise CatalogDeviceError(
                    f"{owner} is of datatype {channel.datatype} with a resolution of "
                    f"{channel.resolution}; a whole-number channel is rounded to a whole "
                    "number, so its resolution is a whole number of 1 or more"
                )
            offset = offsets[channel.channel_id] if channel.unit_offset_sigma is not None else None
            bound = bind_channel(
                entry, channel.channel_id, unit_offset=offset, registry=signal_models
            )
            rngs = {
                fault.instance_id: self._generator(
                    fault_stream(catalog_ids[fault.mode_id], fault.instance_id)
                )
                for fault in faults
                if targets.get(fault.mode_id) == channel.channel_id
            }
            self._channels[channel.channel_id] = _Channel(
                bound=bound,
                metric=channel.uns_parameter,
                path=ids.to_uns_path(channel.uns_parameter),
                noise_rng=self._generator(noise_stream(channel, ids.device_id)),
                drift_rng=(
                    self._generator(drift_stream(channel, ids.device_id)) if bound.drifts else None
                ),
                injector=FaultInjector(
                    entry, channel.channel_id, faults, rngs=rngs, registry=fault_transforms
                ),
                deadband=deadband_for(
                    entry,
                    channel.channel_id,
                    policies.get(channel.channel_id, DeadbandPolicy()),
                    counters=self.counters,
                ),
                whole=whole,
            )

    # ------------------------------------------------------------- what it is

    @property
    def entry(self) -> CatalogEntry:
        return self._entry

    @property
    def ids(self) -> SparkplugIds:
        return self._ids

    @property
    def device_id(self) -> str:
        return self._ids.device_id

    @property
    def channels(self) -> tuple[str, ...]:
        """The channel ids, in the order the entry declares them."""
        return tuple(self._channels)

    @property
    def metric_specs(self) -> tuple[MetricSpec, ...]:
        """One Sparkplug metric per channel, as the device declares them at birth.

        The name is the channel's `uns_parameter`, so the metric and the last
        level of the UNS path are one word. The engineering range is the
        channel's `range`, and is absent when the channel declares none.
        """
        specs = []
        for channel in self._entry.channels:
            low, high = channel.range if channel.range is not None else (None, None)
            specs.append(
                MetricSpec(
                    name=channel.uns_parameter,
                    datatype=DataType[channel.datatype],
                    unit=channel.unit,
                    eng_low=low,
                    eng_high=high,
                )
            )
        return tuple(specs)

    def uns_path(self, channel_id: str) -> UnsPath:
        """The UNS address of one channel of this device."""
        return self._channel(channel_id).path

    def published(self, channel_id: str) -> int:
        """How many readings the channel has numbered. It is the `seq` of the next one.

        A reading the node could not send has its number too, so a listener
        sees the loss as a gap.
        """
        return self._channel(channel_id).seq

    def due(self, at_s: float) -> tuple[str, ...]:
        """The channels whose cadence has come round at `at_s`, in declared order.

        A channel with a periodic `publish_policy` is due at the first
        instant it is asked about, and after that once its `interval_s` has
        passed since its last sample. An instant before that, or before the
        last sample, finds it not due. A channel whose policy is `event` has
        no cadence and is never due: the caller names it when its event
        happens.
        """
        return tuple(
            channel_id for channel_id, channel in self._channels.items() if _is_due(channel, at_s)
        )

    # ---------------------------------------------------------------- sampling

    def sample(
        self,
        ctx: SampleContext,
        channels: Sequence[str] | None = None,
        *,
        stamp: ClockStamp | None = None,
        connected: bool = True,
    ) -> tuple[ChannelOutcome, ...]:
        """One sample of each channel at `ctx`, in the order the entry declares them.

        `channels` names the channels that are due at this instant, for an
        entry whose channels differ in cadence. A channel not named takes no
        sample and no draw. Samples of one channel go in time order.

        `stamp` is what the clock of the device reads at this instant. With
        one, the reading and the answer-key record of each sample carry its
        time and its clock epoch. The model is still sampled at `ctx.at_s`:
        a clock that is off moves what a record says, not what was measured.

        `connected` is whether the edge node of the device has a connection.
        Without one the sample is taken as on any other instant: the model,
        the faults, and the deadband each take the draws and keep the state
        they would. A sample the deadband passes takes its `seq`, makes no
        reading, and is `unsent`.
        """
        if channels is None:
            due = list(self._channels)
        else:
            wanted = {self._known(channel_id) for channel_id in channels}
            due = [channel_id for channel_id in self._channels if channel_id in wanted]
        # Every due channel is checked before one is sampled, so a refused
        # instant takes no draw from any stream.
        for channel_id in due:
            last_s = self._channels[channel_id].last_s
            if last_s is not None and ctx.at_s < last_s:
                raise CatalogDeviceError(
                    f"{self._entry.type_id}.{channel_id} of {self.device_id} is sampled at "
                    f"{ctx.at_s:g} s after {last_s:g} s; samples go in time order"
                )
        return tuple(self._sample(channel_id, ctx, stamp, connected) for channel_id in due)

    def ddata(self, session: EdgeNodeSession, outcomes: Sequence[ChannelOutcome]) -> Message | None:
        """The DDATA of the readings among `outcomes`, or None when there is none.

        A sample that was held back or dropped is absent from the message,
        which is what report by exception means.
        """
        changed = changed_metrics(outcomes)
        return session.device_data(self.device_id, changed) if changed else None

    # --------------------------------------------------------------- internals

    def _sample(
        self, channel_id: str, ctx: SampleContext, stamp: ClockStamp | None, connected: bool
    ) -> ChannelOutcome:
        channel = self._channels[channel_id]
        channel.last_s = ctx.at_s
        observed = channel.injector.apply(
            channel.bound.sample(ctx, channel.noise_rng, channel.drift_rng)
        )
        device_id = self.device_id

        def truth(sample: ObservedSample, disposition: Disposition, seq: int | None = None):
            return ground_truth_record(
                sample,
                device_id=device_id,
                channel_id=channel_id,
                disposition=disposition,
                seq=seq,
                stamp=stamp,
            )

        if observed.observed_value is None:
            self.dropouts += 1
            dropped = Disposition.DROPPED
            return ChannelOutcome(
                channel_id, channel.metric, observed, dropped, None, None, truth(observed, dropped)
            )
        value = channel.bound.quantize(observed.observed_value)
        if channel.whole is not None and math.isfinite(value):
            least, greatest = channel.whole
            if not least <= value <= greatest:
                raise CatalogDeviceError(
                    f"{self._entry.type_id}.{channel_id} of {device_id} reports {value:g} at "
                    f"{ctx.at_s:g} s, and its datatype "
                    f"{channel.bound.channel.datatype} carries {least} to {greatest}; a "
                    "value it cannot carry is refused and not wrapped"
                )
        observed = dataclasses.replace(observed, observed_value=value)
        decision = channel.deadband.offer(observed.at_s, value)
        if not decision.published:
            held = Disposition.DEADBANDED
            return ChannelOutcome(
                channel_id, channel.metric, observed, held, decision, None, truth(observed, held)
            )
        seq = channel.seq
        channel.seq += 1
        if not connected:
            # The deadband counted the sample as published. No reading of it
            # leaves the node, so it is a dropped record of INV-SF-1.
            self.counters.published -= 1
            self.counters.dropped += 1
            self.unsent += 1
            unsent = Disposition.UNSENT
            return ChannelOutcome(
                channel_id,
                channel.metric,
                observed,
                unsent,
                decision,
                None,
                truth(observed, unsent, seq),
            )
        reading = reading_record(
            observed,
            device_id=device_id,
            channel_id=channel_id,
            uns_path=channel.path.topic,
            seq=seq,
            edge_node_id=self._ids.edge_node_id,
            stamp=stamp,
        )
        if channel.whole is not None and reading["observed_value"] is not None:
            # The reading is the metric value of the DDATA, and a whole-number
            # datatype is carried in an integer field.
            reading = {**reading, "observed_value": int(reading["observed_value"])}
        return ChannelOutcome(
            channel_id,
            channel.metric,
            observed,
            Disposition.PUBLISHED,
            decision,
            reading,
            truth(observed, Disposition.PUBLISHED, seq),
        )

    def _generator(self, stream: str) -> Any:
        # One generator a stream name, however many parts of the device draw
        # from it, so two draws of one stream are never the same draw.
        if stream not in self._generators:
            self._generators[stream] = self._streams(stream)
        return self._generators[stream]

    def _known(self, channel_id: str) -> str:
        if channel_id not in self._channels:
            raise CatalogDeviceError(
                f"{self._entry.type_id} has no channel {channel_id!r}; "
                f"its channels are {', '.join(self._channels) or 'none'}"
            )
        return channel_id

    def _channel(self, channel_id: str) -> _Channel:
        return self._channels[self._known(channel_id)]

    def _policies(
        self, deadband: DeadbandPolicy | Mapping[str, DeadbandPolicy] | None
    ) -> dict[str, DeadbandPolicy]:
        declared = [channel.channel_id for channel in self._entry.channels]
        if deadband is None:
            return {}
        if isinstance(deadband, DeadbandPolicy):
            return dict.fromkeys(declared, deadband)
        for channel_id in deadband:
            if channel_id not in declared:
                raise CatalogDeviceError(
                    f"a deadband was given for channel {channel_id!r}, which "
                    f"{self._entry.type_id} does not declare; "
                    f"its channels are {', '.join(declared) or 'none'}"
                )
        return dict(deadband)


def _is_due(channel: _Channel, at_s: float) -> bool:
    policy = channel.bound.channel.publish_policy
    if policy.kind != "periodic":
        return False
    if channel.last_s is None:
        return True
    interval = float(policy.get("interval_s"))
    waited = at_s - channel.last_s
    return waited > interval or math.isclose(waited, interval, rel_tol=1e-9)


def _whole_steps(resolution: float | None) -> bool:
    """Whether a resolution is a whole number of 1 or more."""
    return resolution is not None and resolution >= 1 and resolution == int(resolution)


def changed_metrics(outcomes: Sequence[ChannelOutcome]) -> dict[str, Any]:
    """The metric values `EdgeNodeSession.device_data` takes, from the readings among `outcomes`.

    A reading whose value is null gives a null metric. An outcome with no
    reading gives nothing.
    """
    return {
        outcome.metric: outcome.reading["observed_value"]
        for outcome in outcomes
        if outcome.reading is not None
    }
