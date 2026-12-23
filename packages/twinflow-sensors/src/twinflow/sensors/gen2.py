"""The Gen2 inventory round: the slot counter and the reader's Q loop.

Requirement E46, section 5.22 of docs/design/iot-fleet.md. `read_zone` thins a
reader's round rate by singulation. This module is where singulation comes
from: a tag loads a slot counter, the reader walks the slots, and a tag is read
only in a slot it has to itself.

Three facts fix the model, all from the GS1 EPC Radio-Frequency Identity
Generation-2 UHF RFID Standard, Release 3.0.1, as section 5.22 of the design
document records them. A tag carries a 15-bit slot counter. On a Query or a
QueryAdjust it loads a value from 0 to 2 ** Q - 1 drawn at random, and Q is an
integer from 0 to 15. Annex D, Figure D-1, gives the reader's adaptation loop
as informative guidance: start at Qfp = 4.0, open a round at Q = round(Qfp),
then lower Qfp by a step on a slot with no reply, leave it on a slot with one
reply, and raise it on a slot with more than one.

A frame is 2 ** Q slots and never an arbitrary count, so the reader cannot
match a population of tags exactly. With T tags and L slots the share of slots
that read a tag is expected to be

    T / L * (1 - 1 / L) ** (T - 1)

which peaks where L is near T and tends to 1 / e as both grow.
`expected_frame_throughput` is that expression, and `tools/measure_gen2_throughput.py`
measures the slot draw in this module against it.

Three rules here are this model's and not quoted from the standard. A tie in
round(Qfp) rounds up. A tag that collided sits out until the reader's next
Query or QueryAdjust. A reader whose frame has run out of slots opens the next
one with a Query at the Q it holds. Every reply the reader hears alone is a
read: a round lost to the radio link is `read_zone`'s business, not this
module's.

This package imports no array library. A generator arrives as a parameter, one
built by `twinflow.rng.generator_for` for the portal's slot stream, and is used
through its `integers` method.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.rf import PhysicalConstant, RfError

_GEN2 = "GS1 EPC Radio-Frequency Identity Generation-2 UHF RFID Standard, Release 3.0.1, "
_AS_RECORDED = ", as docs/design/iot-fleet.md 5.22 records it"

#: The width of a tag's slot counter. Normative, so nothing here can change it.
SLOT_COUNTER_BITS = 15

#: Q is an integer in this range. Normative, like the counter's width.
MIN_Q = 0
MAX_Q = 15

#: The Q a reader opens an inventory at.
DEFAULT_Q = PhysicalConstant(
    name="initial_q",
    value=4.0,
    unit="1",
    source=f"{_GEN2}Annex D, Figure D-1{_AS_RECORDED}",
)

#: How far one slot moves Qfp. The figure gives 0.1 to 0.5 as typical. The
#: value inside that range is this repository's choice.
Q_STEP = PhysicalConstant(
    name="q_adaptation_step",
    value=0.2,
    unit="1",
    source=(
        f"{_GEN2}Annex D, Figure D-1{_AS_RECORDED}: typical values lie between 0.1 and 0.5, "
        "and 0.2 is the choice made here"
    ),
)

#: The constants this module adds to the RF model's list.
GEN2_CONSTANTS: tuple[PhysicalConstant, ...] = (DEFAULT_Q, Q_STEP)


def _check_q(q: int) -> None:
    if not MIN_Q <= q <= MAX_Q:
        raise RfError(f"Q is an integer from {MIN_Q} to {MAX_Q} and {q} is outside it")


@dataclass(frozen=True, slots=True)
class QLoop:
    """The reader's adaptation loop of Annex D: a fractional Q that every slot nudges.

    The defaults are the figure's. The bounds and the step are fields so a
    reader that departs from the informative loop can be modeled, and the
    range of Q itself is not negotiable: a bound outside 0 to 15 is refused.
    """

    initial_qfp: float = DEFAULT_Q.value
    step_size: float = Q_STEP.value
    q_min: int = MIN_Q
    q_max: int = MAX_Q

    def __post_init__(self) -> None:
        if not MIN_Q <= self.q_min <= self.q_max <= MAX_Q:
            raise RfError(
                f"the bounds on Q lie in {MIN_Q} to {MAX_Q} in order, and "
                f"{self.q_min} to {self.q_max} do not"
            )
        if not self.step_size > 0:
            raise RfError(f"a step of Qfp is above zero and {self.step_size} is not")
        if not self.q_min <= self.initial_qfp <= self.q_max:
            raise RfError(
                f"the opening Qfp lies in {self.q_min} to {self.q_max} and "
                f"{self.initial_qfp} does not"
            )

    def q(self, qfp: float) -> int:
        """The Q a reader issues at a fractional Q: the nearest integer, a tie going up."""
        return min(self.q_max, max(self.q_min, math.floor(qfp + 0.5)))

    def step(self, qfp: float, replies: int) -> float:
        """The fractional Q after a slot that drew a count of replies."""
        if replies < 0:
            raise RfError(f"a slot draws no fewer than zero replies and {replies} is fewer")
        if replies == 0:
            return max(float(self.q_min), qfp - self.step_size)
        if replies == 1:
            return qfp
        return min(float(self.q_max), qfp + self.step_size)


#: The loop as Annex D draws it.
ANNEX_D_LOOP = QLoop()


def load_slots(rng: Any, q: int, count: int) -> Any:
    """The slot counters a count of tags load on a Query, as the generator's own array.

    Every value lies in 0 to 2 ** q - 1, which a 15-bit counter holds at any Q
    the air interface allows.
    """
    _check_q(q)
    if count < 1:
        raise RfError(f"a count of tags loading a slot is at least one and {count} is not")
    return rng.integers(0, 1 << q, size=count)


def load_slot(rng: Any, q: int) -> int:
    """The slot counter one tag loads on a Query."""
    return int(load_slots(rng, q, 1)[0])


def expected_frame_throughput(tags: int, q: int) -> float:
    """The expected share of a frame's slots that read a tag, for a count of tags.

    A slot reads a tag when exactly one tag picked it. Each of the tags picks
    it with chance 1 / L, so the expected count of such slots over L slots is
    T * (1 - 1 / L) ** (T - 1), and the share is that over L.
    """
    _check_q(q)
    if tags < 0:
        raise RfError(f"a population of tags is not negative and {tags} is")
    if tags == 0:
        return 0.0
    slots = 1 << q
    return tags / slots * (1.0 - 1.0 / slots) ** (tags - 1)


def best_q(tags: int, *, q_min: int = MIN_Q, q_max: int = MAX_Q) -> int:
    """The Q whose frame is expected to read the largest share of its slots.

    The lower Q wins a tie, since it is the shorter frame.
    """
    _check_q(q_min)
    _check_q(q_max)
    if q_min > q_max:
        raise RfError(f"the bounds on Q are in order and {q_min} to {q_max} are not")
    if tags < 1:
        raise RfError(f"a population to match a frame to is at least one tag and {tags} is not")
    return max(range(q_min, q_max + 1), key=lambda q: (expected_frame_throughput(tags, q), -q))


@dataclass(frozen=True, slots=True)
class FrameOutcome:
    """One frame of 2 ** Q slots, counted by how many tags answered in each."""

    q: int
    tags: int
    empty: int
    single: int
    collided: int

    @property
    def slots(self) -> int:
        return self.empty + self.single + self.collided

    @property
    def throughput(self) -> float:
        """The share of the frame's slots that read a tag."""
        return self.single / self.slots


def frame_outcome(rng: Any, tags: int, q: int) -> FrameOutcome:
    """Draw one frame: every tag loads a slot, and the slots are counted."""
    _check_q(q)
    if tags < 0:
        raise RfError(f"a population of tags is not negative and {tags} is")
    slots = 1 << q
    occupancy = Counter(int(slot) for slot in load_slots(rng, q, tags)) if tags else Counter()
    single = sum(1 for count in occupancy.values() if count == 1)
    collided = len(occupancy) - single
    return FrameOutcome(
        q=q, tags=tags, empty=slots - len(occupancy), single=single, collided=collided
    )


def default_slot_budget(tags: int) -> int:
    """How many slots an inventory may spend before it is reported unfinished.

    A count and never a duration, so a run ends at the same slot on any
    machine. It is generous: a population read at the best frame size costs
    about three slots a tag.
    """
    return 64 * tags + 1024


@dataclass(frozen=True, slots=True)
class InventoryRun:
    """One inventory of a population under a Q loop, slot by slot."""

    tags: int
    read: int
    empty: int
    single: int
    collided: int
    queries: int
    q_trajectory: tuple[int, ...]

    @property
    def slots(self) -> int:
        return len(self.q_trajectory)

    @property
    def complete(self) -> bool:
        """True when every tag was read inside the slot budget."""
        return self.read == self.tags

    @property
    def throughput(self) -> float:
        """The share of the slots spent that read a tag."""
        return self.single / self.slots if self.slots else 0.0

    @property
    def slots_per_tag(self) -> float:
        """The slots spent for each tag read, which is what a larger population costs."""
        return self.slots / self.read if self.read else math.inf


def run_inventory(
    rng: Any, tags: int, loop: QLoop = ANNEX_D_LOOP, *, slot_budget: int | None = None
) -> InventoryRun:
    """Inventory a population of tags, the reader adapting Q after every slot.

    The reader opens with a Query at round(Qfp). Each slot draws no reply, one
    reply, or a collision, and moves Qfp as the loop says. A tag that answers
    alone is read and leaves. When the rounded Q moves, the reader issues a
    QueryAdjust and every unread tag loads a new slot. When a frame's slots run
    out with tags unread, the reader issues a Query at the Q it holds.

    `q_trajectory` is the Q in force at each slot, and `queries` counts the
    Query and QueryAdjust commands, each of which made the unread tags draw.
    The run stops when every tag is read or the slot budget is spent.
    """
    if tags < 1:
        raise RfError(f"an inventory needs at least one tag and {tags} is not")
    budget = default_slot_budget(tags) if slot_budget is None else slot_budget
    if budget < 1:
        raise RfError(f"a slot budget is at least one slot and {budget} is not")

    qfp = loop.initial_qfp
    q = loop.q(qfp)
    unread = tags
    counts = {0: 0, 1: 0, 2: 0}
    queries = 0
    trajectory: list[int] = []

    while unread and len(trajectory) < budget:
        occupancy = Counter(int(slot) for slot in load_slots(rng, q, unread))
        queries += 1
        for slot in range(1 << q):
            replies = occupancy.get(slot, 0)
            trajectory.append(q)
            counts[min(replies, 2)] += 1
            if replies == 1:
                unread -= 1
            qfp = loop.step(qfp, replies)
            adjusted = loop.q(qfp)
            if adjusted != q or not unread or len(trajectory) >= budget:
                q = adjusted
                break

    return InventoryRun(
        tags=tags,
        read=tags - unread,
        empty=counts[0],
        single=counts[1],
        collided=counts[2],
        queries=queries,
        q_trajectory=tuple(trajectory),
    )
