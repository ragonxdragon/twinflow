"""Cross-reads: a tag at one portal that a neighboring portal reads.

Requirement E46, section 5.23 of docs/design/iot-fleet.md. A cross-read is a
genuine read attributed to the wrong place. The tag answered, the reader heard
it, and the pallet it sits on is at the next dock door. Deduplication cannot
remove it, because nothing about the read is a duplicate.

It comes from the geometry and from nothing else. Every antenna of every
portal of a `DockScene` shares one frame of coordinates, so the link from a
neighbor's antenna to the tag is the same budget `read_zone` computes for the
tag's own portal, over a longer path and further off boresight. The neighbor
has the tag in the air for as long as the tag dwells in its own zone, and
spends its own rounds on it.

Four mitigations are modeled, and each is a change to the scene that leaves
the tag where it is:

    lower the transmit power      `DockScene.with_antenna(..., tx_power_dbm=...)`
    re-aim the antenna            `DockScene.with_antenna(..., boresight=...)`
    shield between two doors      `DockScene.with_shield(...)`
    gate on a presence signal     `DockScene.with_presence_gate(...)`

A shield sits on the path between a portal's antennas and a tag at the other
portal. It attenuates both links by its loss, once on the way out and once on
the way back, and that is the place in the budget that cable loss holds. So a
shielded path is computed as the same antenna with the shield's loss added to
its cable loss. A miss on a shielded path is therefore charged to range, not
to occlusion: `MissCause.OCCLUSION` is about the material the tag sits behind.

A presence gate accepts a portal's reads only while that portal's own presence
signal is on, a photo-eye or a trailer loop. A pallet at its own portal holds
that signal on for its whole dwell, so the gate costs it nothing. A neighbor's
signal is on only for the share of time a pallet of its own is in its zone. A
pass is short beside that, so the gate is taken to be open or shut for the
whole of it: the neighbor's reader hears the tag as often as before, and the
read is accepted with the chance the gate is open.

Not here: the reads as events on the wire with their ground truth. The rule
that tells a physics problem from a device problem is in `diagnose`.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from twinflow.sensors.read_zone import (
    PassRead,
    ReadZone,
    TagModel,
    TagPose,
    draw_reads,
    read_probability,
)
from twinflow.sensors.rf import Material, RfError, occlusion_loss_db


@dataclass(frozen=True, slots=True)
class Shield:
    """Material between two portals, on the path from each one's antennas to the other's tags."""

    between: frozenset[str]
    material: Material = Material.METAL
    layers: int = 1

    def __post_init__(self) -> None:
        if len(self.between) != 2:
            raise RfError(
                f"a shield stands between two portals and {sorted(self.between)} is not two"
            )
        if self.layers < 1:
            raise RfError(f"a shield has at least one layer and {self.layers} is not")

    @property
    def loss_db(self) -> float:
        """What the shield takes from each link."""
        return occlusion_loss_db(self.material, self.layers)


@dataclass(frozen=True, slots=True)
class DockScene:
    """Neighboring portals in one frame of coordinates, and what stands between them."""

    zones: tuple[ReadZone, ...]
    shields: tuple[Shield, ...] = ()
    #: Portals that accept a read only while their own presence signal is on,
    #: each with the share of time that signal is on for a pallet of its own.
    presence_gates: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        ids = [zone.portal_id for zone in self.zones]
        if not ids:
            raise RfError("a scene with no portal has nothing to read a tag")
        if len(set(ids)) != len(ids):
            raise RfError(f"a scene lists a portal id twice: {sorted(ids)}")
        known = set(ids)
        for shield in self.shields:
            if not shield.between <= known:
                raise RfError(
                    f"a shield stands between {sorted(shield.between)}, and the scene holds "
                    f"{sorted(known)}"
                )
        for portal_id, share in sorted(self.presence_gates.items()):
            if portal_id not in known:
                raise RfError(f"a presence gate names {portal_id!r}, which is not in the scene")
            if not 0.0 <= share <= 1.0:
                raise RfError(
                    f"a presence signal is on for a share of time from 0 to 1 and {share} is not"
                )

    def zone(self, portal_id: str) -> ReadZone:
        for zone in self.zones:
            if zone.portal_id == portal_id:
                return zone
        raise RfError(f"the scene has no portal {portal_id!r}")

    def with_zone(self, zone: ReadZone) -> DockScene:
        """This scene with one portal replaced by another of the same id."""
        self.zone(zone.portal_id)
        zones = tuple(zone if held.portal_id == zone.portal_id else held for held in self.zones)
        return dataclasses.replace(self, zones=zones)

    def with_antenna(self, portal_id: str, antenna_id: str, **changes: Any) -> DockScene:
        """This scene with fields of one antenna changed: its power, its aim, its place."""
        zone = self.zone(portal_id)
        if antenna_id not in {antenna.antenna_id for antenna in zone.antennas}:
            raise RfError(f"portal {portal_id!r} has no antenna {antenna_id!r}")
        antennas = tuple(
            dataclasses.replace(antenna, **changes) if antenna.antenna_id == antenna_id else antenna
            for antenna in zone.antennas
        )
        return self.with_zone(dataclasses.replace(zone, antennas=antennas))

    def with_shield(self, shield: Shield) -> DockScene:
        return dataclasses.replace(self, shields=(*self.shields, shield))

    def with_presence_gate(self, portal_id: str, share_on: float) -> DockScene:
        """This scene with one portal accepting reads only while its presence signal is on."""
        gates = {**self.presence_gates, portal_id: share_on}
        return dataclasses.replace(self, presence_gates=gates)

    def shield_loss_db(self, portal_a: str, portal_b: str) -> float:
        """The loss every shield between two portals adds to a link between them."""
        pair = frozenset((portal_a, portal_b))
        return sum(shield.loss_db for shield in self.shields if shield.between == pair)


@dataclass(frozen=True, slots=True)
class PortalHearing:
    """What one portal makes of one tag: the ground truth beside the chance of a read."""

    #: The portal whose reader this is.
    portal_id: str
    #: The portal the tag is physically at.
    true_portal_id: str
    #: The pass as the reader's radio has it, before any gate.
    model: PassRead
    #: The chance the portal's presence gate is open during the pass. One where
    #: the portal has no gate, and one at the tag's own portal.
    acceptance: float = 1.0

    @property
    def is_cross_read(self) -> bool:
        """True when a read by this portal would put the tag at the wrong place."""
        return self.portal_id != self.true_portal_id

    @property
    def p_heard(self) -> float:
        """The chance the reader reads the tag, whether or not the read is accepted."""
        return self.model.p_read

    @property
    def p_read(self) -> float:
        """The chance the pass leaves an accepted read at this portal."""
        return self.acceptance * self.model.p_read


def _hearing(
    scene: DockScene,
    zone: ReadZone,
    tag: TagModel,
    pose: TagPose,
    *,
    at_portal: str,
    dwell_s: float,
    pallet_speed_mps: float,
    tags_in_zone: int,
    q: int | None,
) -> PortalHearing:
    own = zone.portal_id == at_portal
    heard = zone
    acceptance = 1.0
    if not own:
        loss = scene.shield_loss_db(zone.portal_id, at_portal)
        if loss:
            antennas = tuple(
                dataclasses.replace(antenna, cable_loss_db=antenna.cable_loss_db + loss)
                for antenna in zone.antennas
            )
            heard = dataclasses.replace(zone, antennas=antennas)
        acceptance = scene.presence_gates.get(zone.portal_id, 1.0)
    model = read_probability(
        heard,
        tag,
        pose,
        pallet_speed_mps=pallet_speed_mps,
        tags_in_zone=tags_in_zone,
        q=q,
        dwell_s=dwell_s,
    )
    return PortalHearing(
        portal_id=zone.portal_id, true_portal_id=at_portal, model=model, acceptance=acceptance
    )


def portal_hearings(
    scene: DockScene,
    tag: TagModel,
    pose: TagPose,
    *,
    at_portal: str,
    pallet_speed_mps: float,
    tags_in_zone: Mapping[str, int] | None = None,
    q: int | None = None,
) -> tuple[PortalHearing, ...]:
    """Every portal of a scene against one tag at one of them, in the scene's order.

    The tag dwells for its own zone's depth over the pallet's speed, and every
    reader has that long to hear it. `tags_in_zone` is the population each
    reader is singulating, the tag included, and a portal it does not name is
    singulating this tag alone.
    """
    own = scene.zone(at_portal)
    if pallet_speed_mps <= 0:
        raise RfError(f"a pallet passes at a positive speed and {pallet_speed_mps} m/s is not one")
    populations = dict(tags_in_zone or {})
    for portal_id in sorted(populations):
        scene.zone(portal_id)
    dwell_s = own.zone_length_m / pallet_speed_mps
    return tuple(
        _hearing(
            scene,
            zone,
            tag,
            pose,
            at_portal=at_portal,
            dwell_s=dwell_s,
            pallet_speed_mps=pallet_speed_mps,
            tags_in_zone=populations.get(zone.portal_id, 1),
            q=q,
        )
        for zone in scene.zones
    )


def cross_read_candidates(
    scene: DockScene,
    tag: TagModel,
    pose: TagPose,
    *,
    at_portal: str,
    pallet_speed_mps: float,
    tags_in_zone: Mapping[str, int] | None = None,
    q: int | None = None,
) -> tuple[PortalHearing, ...]:
    """The neighbors that can read a tag that is not theirs, most likely first."""
    hearings = portal_hearings(
        scene,
        tag,
        pose,
        at_portal=at_portal,
        pallet_speed_mps=pallet_speed_mps,
        tags_in_zone=tags_in_zone,
        q=q,
    )
    crossed = [hearing for hearing in hearings if hearing.is_cross_read and hearing.p_read > 0.0]
    return tuple(sorted(crossed, key=lambda hearing: (-hearing.p_read, hearing.portal_id)))


def draw_hearings(rngs: Mapping[str, Any], hearings: tuple[PortalHearing, ...]) -> dict[str, int]:
    """The accepted rounds in which each portal read the tag on one sampled pass.

    One generator a portal, each built by `twinflow.rng.generator_for` for that
    portal's stream, so a neighbor's draw never moves the tag's own portal's.
    A count above zero at a portal where `is_cross_read` holds is a cross-read.

    The rounds are drawn first and the gate after them, through the generator's
    `random` method. A neighbor draws its gate on every pass, whether or not it
    has one, so a gate takes reads away from a pass and moves nothing else on
    the stream. A scene with a gate and the scene without it can then be
    compared pass for pass. The tag's own portal draws no gate.
    """
    missing = sorted({hearing.portal_id for hearing in hearings} - set(rngs))
    if missing:
        raise RfError(f"no generator was given for {missing}")
    accepted: dict[str, int] = {}
    for hearing in hearings:
        rng = rngs[hearing.portal_id]
        rounds = draw_reads(rng, hearing.model)
        if hearing.is_cross_read and not float(rng.random()) < hearing.acceptance:
            rounds = 0
        accepted[hearing.portal_id] = rounds
    return accepted
