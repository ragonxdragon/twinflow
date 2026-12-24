"""The path a message takes from an edge node to whoever hears it, and its reorder fault.

WP-P3-04, docs/design/iot-fleet.md 5.12 and docs/design/variability-and-faults.md
C.4. The fault mapping table of 5.12 lists `out_of_order_delivery` as the mode
of fault class F-NET-REORDER, and C.4 gives the class two parameters,
`reorder_p` and `max_displacement`, and an answer key of the instance plus
the ids of the reordered messages.

A `ReorderPath` stands between one edge node and its listeners. A message is
handed to `send` in the order the node publishes it, and `send` returns the
messages that arrive, in the order they arrive. While no fault acts, a
message arrives as it is sent. While a fault instance acts, one draw decides
whether the message is held, with probability `reorder_p`, and a second draw
gives a held message its displacement, a whole number from 1 to
`max_displacement`. A message held at position `p` with displacement `d`
arrives straight after the message at position `p + d` is sent. `flush`
delivers what is still held.

The mechanics are an ASSUMPTION of this module. C.4 names the two parameters
and fixes neither a distribution for the displacement nor its unit. Here the
displacement is uniform and counted in sends, so a message is late by at
most `max_displacement` arrivals whatever the traffic rate is.

The path changes order and nothing else. A delivery carries the very message
that was sent, so a fault label has no way onto the wire (R7). The answer key
is exact and is kept apart from the messages: `ground_truth` lists each
message that arrived after one sent later than it, with the instance that
held it.

Every draw comes from the stream `fault_stream("F-NET-REORDER", instance_id)`
names, through the injected `streams` (R6). A send outside every fault window
takes no draw, so adding an instance leaves the draws of every other stream
as they were (INV-DET-3).

Not here: F-NET-REDELIVER, which acts on QoS 1 traffic and needs a consumer
that removes duplicates. F-NET-LATENCY, F-NET-BROKER and F-NET-BUFOVERFLOW.
A transport fault in the fault schedule file, whose modes are the channel
modes of a catalog entry. A path that keeps the order of one topic while it
changes the order between topics.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.faults import FaultInstance, fault_stream
from twinflow.sensors.sparkplug import Message

__all__ = [
    "DeliveredMessage",
    "REORDER_FAULT_ID",
    "REORDER_MODE_ID",
    "ReorderPath",
    "TransportFaultError",
]

#: The fault class of variability-and-faults.md C.4.
REORDER_FAULT_ID = "F-NET-REORDER"
#: The mode the fault mapping table of iot-fleet.md 5.12 gives that class.
REORDER_MODE_ID = "out_of_order_delivery"

_PARAMS = frozenset({"reorder_p", "max_displacement"})


class TransportFaultError(ValueError):
    """A transport fault instance, or a send, that the path refuses."""


@dataclass(frozen=True, slots=True)
class DeliveredMessage:
    """One message as it arrives: where it was in the send order and where it came out."""

    #: Place in the order the edge node sent it, from zero.
    position: int
    #: Place in the order it arrived, from zero.
    arrival: int
    #: Sim time of the send, seconds.
    sent_s: float
    #: The message that was sent, unchanged.
    message: Message
    #: The fault instance that held the message. None for one that was not held.
    instance_id: str | None
    #: Whether a message sent later arrived before this one.
    late: bool


@dataclass(frozen=True, slots=True)
class _Reorder:
    instance: FaultInstance
    reorder_p: float
    max_displacement: int


@dataclass(frozen=True, slots=True)
class _Held:
    release: int
    position: int
    sent_s: float
    message: Message
    instance_id: str


class ReorderPath:
    """The delivery path of one edge node under its out-of-order delivery faults.

    `faults` are the F-NET-REORDER instances of the path. Each has the mode
    id `out_of_order_delivery` and the parameters `reorder_p`, a probability
    above 0 and at most 1, and `max_displacement`, a whole number of 1 or
    more. Two instances whose windows overlap are refused, so one instance
    at most acts on a send.

    `streams` returns the generator of a named stream. The path asks for the
    stream of an instance at the first send the instance acts on.
    """

    def __init__(
        self,
        faults: Sequence[FaultInstance] = (),
        streams: Callable[[str], Any] | None = None,
    ) -> None:
        reorders = sorted((_reorder(fault) for fault in faults), key=_window_start)
        seen: set[str] = set()
        for reorder in reorders:
            if reorder.instance.instance_id in seen:
                raise TransportFaultError(
                    f"two faults of the path have the instance id {reorder.instance.instance_id}"
                )
            seen.add(reorder.instance.instance_id)
        for earlier, later in zip(reorders, reorders[1:], strict=False):
            clear_s = earlier.instance.clear_s
            if clear_s is None or later.instance.onset_s < clear_s:
                raise TransportFaultError(
                    f"{earlier.instance.instance_id} and {later.instance.instance_id} act at "
                    "the same time; one reorder fault acts on a path at a time"
                )
        if reorders and streams is None:
            raise TransportFaultError(
                "a path with a reorder fault draws, and was given no streams to draw from"
            )
        self._reorders = tuple(reorders)
        self._streams = streams
        self._generators: dict[str, Any] = {}
        self._held: list[_Held] = []
        self._truth: list[DeliveredMessage] = []
        self._last_s: float | None = None
        self._front = -1
        #: How many messages the path was handed.
        self.sent = 0
        #: How many messages have arrived.
        self.delivered = 0
        #: How many messages arrived after one sent later than them.
        self.reordered = 0

    @property
    def faults(self) -> tuple[FaultInstance, ...]:
        """The instances of the path, in order of onset."""
        return tuple(reorder.instance for reorder in self._reorders)

    @property
    def held(self) -> int:
        """How many messages are sent and have not arrived."""
        return len(self._held)

    def send(self, at_s: float, message: Message) -> tuple[DeliveredMessage, ...]:
        """Hand the path the next message of the node, and return what arrives.

        The arrivals are in arrival order. They are this message unless it
        is held, and then every held message whose turn has come. A send at
        an instant before the last one is refused before any draw.
        """
        if not math.isfinite(at_s):
            raise TransportFaultError(f"a message is sent at a finite instant, and got {at_s}")
        if self._last_s is not None and at_s < self._last_s:
            raise TransportFaultError(
                f"a message sent at {at_s:g} s follows one sent at {self._last_s:g} s; "
                "a path takes its messages in time order"
            )
        self._last_s = at_s
        position = self.sent
        self.sent += 1

        arrivals: list[DeliveredMessage] = []
        reorder = self._acting(at_s)
        displacement = 0 if reorder is None else self._displacement(reorder)
        if reorder is None or displacement == 0:
            arrivals.append(self._arrive(position, at_s, message, None))
        else:
            self._held.append(
                _Held(
                    position + displacement, position, at_s, message, reorder.instance.instance_id
                )
            )
        due = sorted(
            (held for held in self._held if held.release <= position),
            key=lambda held: (held.release, held.position),
        )
        self._held = [held for held in self._held if held.release > position]
        arrivals.extend(self._release(held) for held in due)
        return tuple(arrivals)

    def flush(self) -> tuple[DeliveredMessage, ...]:
        """Deliver every message still held, in the order their turns would have come."""
        due = sorted(self._held, key=lambda held: (held.release, held.position))
        self._held = []
        return tuple(self._release(held) for held in due)

    def ground_truth(self) -> tuple[dict[str, Any], ...]:
        """The answer key of the path: one record a message that arrived out of order.

        A record names the fault class, the mode, and the instance that held
        the message, and identifies the message by its place in the send
        order, its topic, and its Sparkplug `seq`. A held message that no
        later message overtook arrived in order and has no record.
        """
        return tuple(
            {
                "fault_id": REORDER_FAULT_ID,
                "mode_id": REORDER_MODE_ID,
                "instance_id": delivery.instance_id,
                "position": delivery.position,
                "arrival": delivery.arrival,
                "sent_s": delivery.sent_s,
                "topic": delivery.message.topic,
                "seq": delivery.message.payload.seq,
            }
            for delivery in self._truth
        )

    def _acting(self, at_s: float) -> _Reorder | None:
        for reorder in self._reorders:
            if reorder.instance.active(at_s):
                return reorder
        return None

    def _displacement(self, reorder: _Reorder) -> int:
        """Zero for a message that is not held, or how many sends a held one waits."""
        instance_id = reorder.instance.instance_id
        rng = self._generators.get(instance_id)
        if rng is None:
            if self._streams is None:  # pragma: no cover - refused at construction
                raise TransportFaultError("the path was given no streams to draw from")
            rng = self._streams(fault_stream(REORDER_FAULT_ID, instance_id))
            self._generators[instance_id] = rng
        if not float(rng.random()) < reorder.reorder_p:
            return 0
        return int(rng.integers(1, reorder.max_displacement + 1))

    def _release(self, held: _Held) -> DeliveredMessage:
        return self._arrive(held.position, held.sent_s, held.message, held.instance_id)

    def _arrive(
        self, position: int, sent_s: float, message: Message, instance_id: str | None
    ) -> DeliveredMessage:
        late = position < self._front
        self._front = max(self._front, position)
        delivery = DeliveredMessage(position, self.delivered, sent_s, message, instance_id, late)
        self.delivered += 1
        if late:
            self.reordered += 1
            self._truth.append(delivery)
        return delivery


def _window_start(reorder: _Reorder) -> tuple[float, str]:
    return (reorder.instance.onset_s, reorder.instance.instance_id)


def _reorder(fault: FaultInstance) -> _Reorder:
    """Check one instance and read its two parameters."""
    if fault.mode_id != REORDER_MODE_ID:
        raise TransportFaultError(
            f"{fault.instance_id} has the mode {fault.mode_id!r}; a reorder path takes "
            f"{REORDER_MODE_ID!r} and no other"
        )
    params = dict(fault.params)
    unknown = sorted(set(params) - _PARAMS)
    missing = sorted(_PARAMS - set(params))
    if unknown or missing:
        raise TransportFaultError(
            f"{fault.instance_id} takes the parameters reorder_p and max_displacement; "
            f"missing {missing}, not known {unknown}"
        )
    reorder_p = params["reorder_p"]
    if (
        isinstance(reorder_p, bool)
        or not isinstance(reorder_p, int | float)
        or not 0.0 < reorder_p <= 1.0
    ):
        raise TransportFaultError(
            f"{fault.instance_id} has a reorder_p of {reorder_p!r}; it is a probability "
            "above 0 and at most 1"
        )
    max_displacement = params["max_displacement"]
    if (
        isinstance(max_displacement, bool)
        or not isinstance(max_displacement, int)
        or max_displacement < 1
    ):
        raise TransportFaultError(
            f"{fault.instance_id} has a max_displacement of {max_displacement!r}; it is a "
            "whole number of 1 or more"
        )
    return _Reorder(fault, float(reorder_p), max_displacement)
