"""Antenna placement as a what-if: where to put an antenna, how to aim it, how hard to drive it.

Requirement E46, section 5.24 of docs/design/iot-fleet.md. "Dock 3 misses four
percent of reads: add an antenna, re-aim the existing one, or slow the
conveyor" is a question with three answers, and each answer costs something
different. This module puts a number on each.

A `PlacementProblem` names one antenna of one portal in a `DockScene`, the tag
poses the portal has to read, and the space the search may move in: the
antenna's position, its aim, its transmit power, and the conveyor's speed.
Three things are measured for any setting, and none is traded for another
here:

    read rate          the mean chance a pose is read at its own portal
    cross-read rate    the mean chance a tag is read at a portal it is not at
    throughput cost    the share of the line's speed the setting gives up

A cross-read runs both ways, and the rate counts both. A neighbor can read one
of this portal's tags, which the line's speed changes and this antenna does
not. This portal can read a tag that sits at a neighbor, which is what this
antenna's aim and power decide. The tags at neighbors are the problem's
`foreign_poses`.

The regulatory ceiling is a hard constraint and not a fourth objective. A
sampled transmit power above what `regulatory` allows for the antenna is
turned down to it, so no candidate the search returns is one a site could not
switch on.

The search is seeded. It draws every candidate from one injected generator,
one built by `twinflow.rng.generator_for` for the portal's
`search.placement.<portal_id>.sampler` stream, and it stops at a count of
trials and never at a time. The same seed therefore returns the same
candidates in the same order on any machine.

The sampler is uniform over the space. The design names a tree-structured
Parzen estimator from an optional dependency, and that is not here.

`PlacementResult.front` is the candidates no other candidate beats on all
three measures. Choosing among them is a preference, and `Weights` states one
outright so the choice is not hidden in the search.

A what-if also carries the chance each pose is read before and after the
change, and `sample_read_rates` turns those into read-rate samples of both
arms on common random numbers. The samples are what a hypothesis test runs on.
This package imports no statistics engine, so the test itself is run by
whoever holds one.

Not here: that hypothesis test, the downstream throughput the twin would
compute, and a cost for added hardware.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from twinflow.sensors.cross_read import DockScene, portal_hearings
from twinflow.sensors.read_zone import Antenna, Orientation, TagModel, TagPose, Vec3
from twinflow.sensors.regulatory import check_zone, max_tx_power_dbm
from twinflow.sensors.rf import RfError


@dataclass(frozen=True, slots=True)
class Span:
    """A closed range of one quantity the search may move in."""

    low: float
    high: float

    def __post_init__(self) -> None:
        if self.low > self.high:
            raise RfError(f"a range runs from low to high and {self.low} to {self.high} does not")

    @classmethod
    def fixed(cls, value: float) -> Span:
        """A range of one value: the search leaves the quantity where it is."""
        return cls(value, value)

    def contains(self, value: float) -> bool:
        return self.low <= value <= self.high

    def sample(self, rng: Any) -> float:
        """One value from the range. A fixed range draws nothing from the generator."""
        if self.low == self.high:
            return self.low
        return float(rng.uniform(self.low, self.high))


@dataclass(frozen=True, slots=True)
class Setting:
    """One point of the search space: an antenna's place, aim, and power, and the line's speed."""

    position_m: Vec3
    boresight: Orientation
    tx_power_dbm: float
    pallet_speed_mps: float


@dataclass(frozen=True, slots=True)
class Evaluation:
    """What a setting does, on the three measures the design asks for."""

    read_rate: float
    cross_read_rate: float
    throughput_cost: float
    #: The part of the cross-read rate that is this portal reading a neighbor's
    #: tags, as a mean over the foreign poses. Zero where there are none.
    cross_reads_in: float = 0.0
    #: The part that is a neighbor reading this portal's tags, as a mean over
    #: the problem's own poses.
    cross_reads_out: float = 0.0

    def dominates(self, other: Evaluation) -> bool:
        """True when this is no worse than another on every measure and better on one."""
        no_worse = (
            self.read_rate >= other.read_rate
            and self.cross_read_rate <= other.cross_read_rate
            and self.throughput_cost <= other.throughput_cost
        )
        return no_worse and (
            self.read_rate != other.read_rate
            or self.cross_read_rate != other.cross_read_rate
            or self.throughput_cost != other.throughput_cost
        )


@dataclass(frozen=True, slots=True)
class Weights:
    """A stated preference among the three measures, for picking one candidate off the front.

    The score is the read rate, less each of the other two measures times its
    weight. The defaults count a cross-read as costly as a missed read and a
    lost share of line speed as costly as either, which is a choice and not a
    finding.
    """

    cross_read: float = 1.0
    throughput: float = 1.0

    def __post_init__(self) -> None:
        if self.cross_read < 0 or self.throughput < 0:
            raise RfError("a weight is not negative: a cross-read and a slower line are costs")

    def score(self, evaluation: Evaluation) -> float:
        return (
            evaluation.read_rate
            - self.cross_read * evaluation.cross_read_rate
            - self.throughput * evaluation.throughput_cost
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One trial of the search: where it was drawn, what it was set to, and what it did."""

    #: Zero is the scene as it stands. Trials count from one in the order drawn.
    trial: int
    setting: Setting
    evaluation: Evaluation


@dataclass(frozen=True, slots=True)
class PlacementProblem:
    """One antenna of one portal, the poses it must read, and the space it may move in."""

    scene: DockScene
    portal_id: str
    antenna_id: str
    tag: TagModel
    poses: tuple[TagPose, ...]
    #: The speed the line runs at now, which a slower candidate is charged against.
    pallet_speed_mps: float
    x_m: Span
    y_m: Span
    z_m: Span
    azimuth_deg: Span
    elevation_deg: Span
    tx_power_dbm: Span
    #: The speeds the search may slow the line to. It never runs it faster.
    speed_mps: Span | None = None
    #: Tags that sit at neighboring portals, each with the portal it is at.
    #: A read of one by this portal is a cross-read.
    foreign_poses: tuple[tuple[str, TagPose], ...] = ()

    def __post_init__(self) -> None:
        if not self.poses:
            raise RfError("a placement with no tag pose to read has nothing to place for")
        for at_portal, _ in self.foreign_poses:
            self.scene.zone(at_portal)
            if at_portal == self.portal_id:
                raise RfError(
                    f"a foreign pose sits at another portal, and {at_portal!r} is the portal "
                    "being placed"
                )
        if self.pallet_speed_mps <= 0:
            raise RfError(
                f"a line runs at a positive speed and {self.pallet_speed_mps} m/s is not one"
            )
        self.antenna()
        speeds = self.speeds
        if speeds.low <= 0 or speeds.high > self.pallet_speed_mps:
            raise RfError(
                f"the search slows the line from {self.pallet_speed_mps} m/s and never stops or "
                f"speeds it, and {speeds.low} to {speeds.high} m/s does one of those"
            )

    @property
    def speeds(self) -> Span:
        return Span.fixed(self.pallet_speed_mps) if self.speed_mps is None else self.speed_mps

    def antenna(self) -> Antenna:
        """The antenna the problem moves, as the scene has it."""
        for antenna in self.scene.zone(self.portal_id).antennas:
            if antenna.antenna_id == self.antenna_id:
                return antenna
        raise RfError(f"portal {self.portal_id!r} has no antenna {self.antenna_id!r}")

    def baseline(self) -> Setting:
        """The setting the scene stands at before any search."""
        antenna = self.antenna()
        return Setting(
            position_m=antenna.position_m,
            boresight=antenna.boresight,
            tx_power_dbm=antenna.tx_power_dbm,
            pallet_speed_mps=self.pallet_speed_mps,
        )

    def applied(self, setting: Setting) -> DockScene:
        """The scene with the antenna at a setting."""
        return self.scene.with_antenna(
            self.portal_id,
            self.antenna_id,
            position_m=setting.position_m,
            boresight=setting.boresight,
            tx_power_dbm=setting.tx_power_dbm,
        )

    def lawful(self, setting: Setting) -> Setting:
        """A setting with its power turned down to the regulatory ceiling, where it is over."""
        antenna = dataclasses.replace(
            self.antenna(),
            position_m=setting.position_m,
            boresight=setting.boresight,
            tx_power_dbm=setting.tx_power_dbm,
        )
        allowed = max_tx_power_dbm(antenna)
        if setting.tx_power_dbm <= allowed:
            return setting
        return dataclasses.replace(setting, tx_power_dbm=allowed)

    def sample(self, rng: Any) -> Setting:
        """One setting from the space, in a fixed order of draws, inside the regulatory ceiling."""
        position = Vec3(self.x_m.sample(rng), self.y_m.sample(rng), self.z_m.sample(rng))
        boresight = Orientation(
            azimuth_deg=self.azimuth_deg.sample(rng),
            elevation_deg=self.elevation_deg.sample(rng),
        )
        power = self.tx_power_dbm.sample(rng)
        speed = self.speeds.sample(rng)
        return self.lawful(
            Setting(
                position_m=position,
                boresight=boresight,
                tx_power_dbm=power,
                pallet_speed_mps=speed,
            )
        )


def evaluate(problem: PlacementProblem, setting: Setting) -> Evaluation:
    """What a setting does to the read rate, the cross-read rate, and the line's speed.

    One of this portal's tags is cross-read when any neighbor leaves an accepted
    read of it, the neighbors taken as independent. A foreign tag is cross-read
    when this portal leaves an accepted read of it, and it dwells at its own
    portal at the line's present speed, which a slower line here does not
    change. The cross-read rate is the mean over both kinds of tag.
    """
    scene = problem.applied(setting)
    read = crossed = 0.0
    for pose in problem.poses:
        hearings = portal_hearings(
            scene,
            problem.tag,
            pose,
            at_portal=problem.portal_id,
            pallet_speed_mps=setting.pallet_speed_mps,
        )
        none_crossed = 1.0
        for hearing in hearings:
            if hearing.is_cross_read:
                none_crossed *= 1.0 - hearing.p_read
            else:
                read += hearing.p_read
        crossed += 1.0 - none_crossed
    read_here = 0.0
    for at_portal, pose in problem.foreign_poses:
        hearings = portal_hearings(
            scene,
            problem.tag,
            pose,
            at_portal=at_portal,
            pallet_speed_mps=problem.pallet_speed_mps,
        )
        read_here += sum(
            hearing.p_read for hearing in hearings if hearing.portal_id == problem.portal_id
        )
    own, foreign = len(problem.poses), len(problem.foreign_poses)
    return Evaluation(
        read_rate=read / own,
        cross_read_rate=(crossed + read_here) / (own + foreign),
        throughput_cost=1.0 - setting.pallet_speed_mps / problem.pallet_speed_mps,
        cross_reads_in=read_here / foreign if foreign else 0.0,
        cross_reads_out=crossed / own,
    )


def pose_read_probabilities(problem: PlacementProblem, setting: Setting) -> tuple[float, ...]:
    """The chance each of the problem's poses is read at its own portal, in pose order.

    The mean of these is the read rate `evaluate` reports for the setting.
    """
    scene = problem.applied(setting)
    chances = []
    for pose in problem.poses:
        hearings = portal_hearings(
            scene,
            problem.tag,
            pose,
            at_portal=problem.portal_id,
            pallet_speed_mps=setting.pallet_speed_mps,
        )
        chances.append(sum(hearing.p_read for hearing in hearings if not hearing.is_cross_read))
    return tuple(chances)


def pareto_front(candidates: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
    """The candidates no other candidate dominates, in the order they were drawn."""
    return tuple(
        candidate
        for candidate in candidates
        if not any(other.evaluation.dominates(candidate.evaluation) for other in candidates)
    )


@dataclass(frozen=True, slots=True)
class PlacementResult:
    """Every trial of one search, the scene's own setting first."""

    candidates: tuple[Candidate, ...]

    @property
    def baseline(self) -> Candidate:
        return self.candidates[0]

    @property
    def trials(self) -> int:
        """How many settings the search drew. The baseline is not one of them."""
        return len(self.candidates) - 1

    @property
    def front(self) -> tuple[Candidate, ...]:
        return pareto_front(self.candidates)

    def ranked(self, weights: Weights | None = None) -> tuple[Candidate, ...]:
        """Every candidate, best first under a stated preference. An earlier trial wins a tie."""
        chosen = weights or Weights()
        return tuple(
            sorted(
                self.candidates,
                key=lambda candidate: (-chosen.score(candidate.evaluation), candidate.trial),
            )
        )

    def best(self, weights: Weights | None = None) -> Candidate:
        return self.ranked(weights)[0]


def search(problem: PlacementProblem, rng: Any, *, trial_budget: int) -> PlacementResult:
    """Draw a count of settings from the space and evaluate each, the scene's own first.

    The budget is a count of trials. Nothing here reads a clock, so the result
    is a function of the problem, the generator, and the budget.
    """
    if trial_budget < 1:
        raise RfError(f"a search runs at least one trial and {trial_budget} is not one")
    baseline = problem.baseline()
    candidates = [Candidate(trial=0, setting=baseline, evaluation=evaluate(problem, baseline))]
    for trial in range(1, trial_budget + 1):
        setting = problem.sample(rng)
        candidates.append(
            Candidate(trial=trial, setting=setting, evaluation=evaluate(problem, setting))
        )
    return PlacementResult(candidates=tuple(candidates))


@dataclass(frozen=True, slots=True)
class WhatIf:
    """One named change to a scene, as the difference it makes."""

    name: str
    before: Evaluation
    after: Evaluation
    #: True when every antenna of the changed portal is inside its band's limit.
    compliant: bool
    #: The chance each pose is read at its own portal before the change, in the
    #: problem's pose order, and after it.
    pose_read_before: tuple[float, ...] = ()
    pose_read_after: tuple[float, ...] = ()

    @property
    def read_rate_delta(self) -> float:
        return self.after.read_rate - self.before.read_rate

    @property
    def cross_read_delta(self) -> float:
        return self.after.cross_read_rate - self.before.cross_read_rate

    @property
    def throughput_cost_delta(self) -> float:
        return self.after.throughput_cost - self.before.throughput_cost


def _whatif(
    name: str, problem: PlacementProblem, changed: PlacementProblem, speed: float
) -> WhatIf:
    was = problem.baseline()
    now = dataclasses.replace(changed.baseline(), pallet_speed_mps=speed)
    compliant = all(
        verdict.compliant for verdict in check_zone(changed.scene.zone(changed.portal_id))
    )
    return WhatIf(
        name=name,
        before=evaluate(problem, was),
        after=evaluate(changed, now),
        compliant=compliant,
        pose_read_before=pose_read_probabilities(problem, was),
        pose_read_after=pose_read_probabilities(changed, now),
    )


def whatif_reaim_antenna(problem: PlacementProblem, boresight: Orientation) -> WhatIf:
    """Turn the problem's antenna to a new aim and leave everything else."""
    scene = problem.scene.with_antenna(problem.portal_id, problem.antenna_id, boresight=boresight)
    changed = dataclasses.replace(problem, scene=scene)
    return _whatif("reaim_antenna", problem, changed, problem.pallet_speed_mps)


def whatif_set_power(problem: PlacementProblem, tx_power_dbm: float) -> WhatIf:
    """Drive the problem's antenna at a new power. A power over the ceiling is reported, not cut."""
    scene = problem.scene.with_antenna(
        problem.portal_id, problem.antenna_id, tx_power_dbm=tx_power_dbm
    )
    changed = dataclasses.replace(problem, scene=scene)
    return _whatif("set_power", problem, changed, problem.pallet_speed_mps)


def whatif_add_antenna(problem: PlacementProblem, antenna: Antenna) -> WhatIf:
    """Give the problem's portal one more antenna, which shares the reader's rounds."""
    zone = problem.scene.zone(problem.portal_id)
    if antenna.antenna_id in {held.antenna_id for held in zone.antennas}:
        raise RfError(f"portal {problem.portal_id!r} already has an antenna {antenna.antenna_id!r}")
    grown = dataclasses.replace(zone, antennas=(*zone.antennas, antenna))
    changed = dataclasses.replace(problem, scene=problem.scene.with_zone(grown))
    return _whatif("add_antenna", problem, changed, problem.pallet_speed_mps)


def whatif_set_conveyor_speed(problem: PlacementProblem, pallet_speed_mps: float) -> WhatIf:
    """Run the line at a new speed past the same antennas."""
    if pallet_speed_mps <= 0:
        raise RfError(f"a line runs at a positive speed and {pallet_speed_mps} m/s is not one")
    return _whatif("set_conveyor_speed", problem, problem, pallet_speed_mps)


@dataclass(frozen=True, slots=True)
class ReadRateSamples:
    """Read-rate samples of both arms of one what-if, replication by replication."""

    before: tuple[float, ...]
    after: tuple[float, ...]
    #: How many uniforms the samples read from the generator. Both arms read
    #: the same ones, so this is the draw count of each.
    draws: int


def sample_read_rates(
    rng: Any, whatif: WhatIf, *, replications: int, passes: int
) -> ReadRateSamples:
    """Read-rate samples before and after a change, on common random numbers.

    Each replication sends `passes` tags past the portal, pass `i` at pose `i`
    modulo the count of poses, and draws one uniform a pass. The pass is read
    before the change when the uniform is under the pose's chance before it,
    and read after the change when the uniform is under the chance after it.
    Both arms use the same uniform. A pass the change does not move reads the
    same in both arms, so the difference between the two samples of a
    replication is the change and not the draw.

    The generator is one `twinflow.rng.generator_for` built for the caller's
    stream, used through its `random` method. A sample is the share of the
    replication's passes that were read.
    """
    if replications < 1 or passes < 1:
        raise RfError(
            f"a sample takes at least one replication of at least one pass, and "
            f"{replications} of {passes} is not that"
        )
    poses = len(whatif.pose_read_before)
    if poses == 0 or poses != len(whatif.pose_read_after):
        raise RfError(
            "a what-if is sampled from the chance each pose is read before and after, and "
            "this one carries none"
        )
    before: list[float] = []
    after: list[float] = []
    for _ in range(replications):
        read_before = read_after = 0
        for index, uniform in enumerate(rng.random(size=passes)):
            pose = index % poses
            read_before += float(uniform) < whatif.pose_read_before[pose]
            read_after += float(uniform) < whatif.pose_read_after[pose]
        before.append(read_before / passes)
        after.append(read_after / passes)
    return ReadRateSamples(before=tuple(before), after=tuple(after), draws=replications * passes)
