"""A portal's read zone: where its antennas are, and the chance a passing tag is read.

Requirement E46, sections 3.7 and 5.22 of docs/design/iot-fleet.md. `rf` owns
the budget. This module owns the geometry that fills it in, the supply of
inventory rounds a pass gets, and the reason a pass that was missed was missed.

For one tag passing one portal:

    dwell_s = zone_length_m / pallet_speed_mps
    rounds  = floor(dwell_s * effective_round_rate_hz)
    p_round = P(both links close under the fading draw)
    p_read  = 1 - (1 - p_round) ** rounds

Fading is redrawn every round, which is why more rounds help and why slowing
the conveyor raises the read rate. The effective round rate is the reader's
rate thinned by singulation: a round is one frame of 2 ** Q slots, every tag in
the zone picks a slot, and a tag is heard only in a slot no other tag picked.
That thinning is why a forty-case pallet reads worse than a five-case pallet at
the same speed.

A portal with several antennas switches between them, one antenna a round, in
the order they are listed. The pass is read unless every round on every antenna
fails.

`MissCause` names what a missed pass ran out of. Four percent missed is a
number. Four percent missed for orientation is a fix.

An `Antenna` in this module can be configured to a power no regulation allows,
and nothing here refuses it: the ceilings are in `regulatory`, which a caller
runs. Cross-reads between neighboring portals are in `cross_read`, and antenna
placement as a search is in `placement`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from twinflow.sensors.gen2 import DEFAULT_Q, GEN2_CONSTANTS, MAX_Q
from twinflow.sensors.rf import (
    LINK_CONSTANTS,
    MODELING_ASSUMPTION,
    Band,
    LinkTerms,
    Material,
    PhysicalConstant,
    RfError,
    center_frequency_hz,
    circular_to_linear_loss_db,
    dipole_pattern_db,
    linear_polarization_loss_db,
    occlusion_loss_db,
    patch_pattern_db,
    path_loss_db,
)

#: A reader in dense-reader mode shares time and spectrum with its neighbors,
#: and that costs it rounds, not read probability.
DENSE_READER_ROUND_FACTOR = PhysicalConstant(
    name="dense_reader_round_factor", value=0.5, unit="1", source=MODELING_ASSUMPTION
)

#: How far above its noise floor the reader needs the backscatter to decode it.
REQUIRED_SNR_DB = PhysicalConstant(
    name="reader_required_snr", value=10.0, unit="dB", source=MODELING_ASSUMPTION
)

#: The noise floor of a reader with no drive or motor near it. A zone whose
#: floor is above this has interference, and a miss can be charged to it.
QUIET_NOISE_FLOOR_DBM = PhysicalConstant(
    name="quiet_noise_floor", value=-90.0, unit="dBm", source=MODELING_ASSUMPTION
)

TAG_SENSITIVITY_DBM = PhysicalConstant(
    name="tag_sensitivity", value=-20.0, unit="dBm", source=MODELING_ASSUMPTION
)
TAG_BACKSCATTER_LOSS_DB = PhysicalConstant(
    name="tag_backscatter_loss", value=8.0, unit="dB", source=MODELING_ASSUMPTION
)
TAG_PEAK_GAIN_DBI = PhysicalConstant(
    name="tag_peak_gain", value=2.0, unit="dBi", source=MODELING_ASSUMPTION
)

#: The Rician K factor of a portal with a clear line of sight to the tag.
DEFAULT_K_FACTOR_DB = PhysicalConstant(
    name="rician_k_factor", value=6.0, unit="dB", source=MODELING_ASSUMPTION
)

#: Every constant the RF model ships, for INV-RF-6 to read.
RF_CONSTANTS: tuple[PhysicalConstant, ...] = (
    *LINK_CONSTANTS,
    DENSE_READER_ROUND_FACTOR,
    REQUIRED_SNR_DB,
    QUIET_NOISE_FLOOR_DBM,
    TAG_SENSITIVITY_DBM,
    TAG_BACKSCATTER_LOSS_DB,
    TAG_PEAK_GAIN_DBI,
    DEFAULT_K_FACTOR_DB,
    *GEN2_CONSTANTS,
)

#: Guards a count of rounds against a product that lands a rounding error
#: below a whole number, so three seconds at ten rounds a second is thirty.
_ROUND_EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class Vec3:
    """A point or a direction in the facility frame, in meters. z is up."""

    x: float
    y: float
    z: float

    def __sub__(self, other: Vec3) -> Vec3:
        return Vec3(self.x - other.x, self.y - other.y, self.z - other.z)

    def dot(self, other: Vec3) -> float:
        return self.x * other.x + self.y * other.y + self.z * other.z

    def cross(self, other: Vec3) -> Vec3:
        return Vec3(
            self.y * other.z - self.z * other.y,
            self.z * other.x - self.x * other.z,
            self.x * other.y - self.y * other.x,
        )

    def scaled(self, factor: float) -> Vec3:
        return Vec3(self.x * factor, self.y * factor, self.z * factor)

    @property
    def norm(self) -> float:
        return math.sqrt(self.dot(self))

    def unit(self) -> Vec3:
        norm = self.norm
        if norm == 0:
            raise RfError("a direction needs a length and this vector has none")
        return self.scaled(1 / norm)


def _angle(a: Vec3, b: Vec3) -> float:
    """The angle between two directions, in radians, 0 to pi."""
    cosine = a.dot(b) / (a.norm * b.norm)
    return math.acos(max(-1.0, min(1.0, cosine)))


@dataclass(frozen=True, slots=True)
class Orientation:
    """A direction as azimuth from +x toward +y and elevation above the floor, in degrees."""

    azimuth_deg: float
    elevation_deg: float = 0.0

    def unit(self) -> Vec3:
        azimuth = math.radians(self.azimuth_deg)
        elevation = math.radians(self.elevation_deg)
        return Vec3(
            math.cos(elevation) * math.cos(azimuth),
            math.cos(elevation) * math.sin(azimuth),
            math.sin(elevation),
        )


class Polarization(StrEnum):
    RHCP = "rhcp"
    LHCP = "lhcp"
    LINEAR_H = "linear_h"
    LINEAR_V = "linear_v"

    @property
    def circular(self) -> bool:
        return self in (Polarization.RHCP, Polarization.LHCP)


@dataclass(frozen=True, slots=True)
class PatchPattern:
    """A patch antenna: cosine to the `exponent` of the angle off boresight."""

    exponent: float = 2.0

    def gain_db(self, boresight: Vec3, toward: Vec3) -> float:
        return patch_pattern_db(_angle(boresight, toward), exponent=self.exponent)

    @property
    def half_power_beamwidth_deg(self) -> float:
        """The full angle between the two directions at half the peak power."""
        if self.exponent <= 0:
            raise RfError(f"a patch pattern exponent is positive and {self.exponent} is not")
        return 2.0 * math.degrees(math.acos(0.5 ** (1.0 / self.exponent)))


@dataclass(frozen=True, slots=True)
class DipolePattern:
    """A dipole whose axis is the boresight direction: a null along it, the peak broadside."""

    def gain_db(self, boresight: Vec3, toward: Vec3) -> float:
        return dipole_pattern_db(_angle(boresight, toward))

    @property
    def half_power_beamwidth_deg(self) -> float:
        """A dipole radiates equally all the way around its axis, so its widest cut is a circle."""
        return 360.0


AntennaPattern = PatchPattern | DipolePattern


@dataclass(frozen=True, slots=True)
class Antenna:
    """One reader antenna of a portal."""

    antenna_id: str
    position_m: Vec3
    boresight: Orientation
    peak_gain_dbi: float
    tx_power_dbm: float
    cable_loss_db: float = 0.0
    pattern: AntennaPattern = field(default_factory=PatchPattern)
    polarization: Polarization = Polarization.RHCP
    band: Band = Band.US_902_928

    def __post_init__(self) -> None:
        if not self.antenna_id:
            raise RfError("an antenna needs an id")
        if self.cable_loss_db < 0:
            raise RfError(f"a cable loses power and {self.cable_loss_db} dB of loss is a gain")


@dataclass(frozen=True, slots=True)
class TagModel:
    """One type of passive tag."""

    tag_type_id: str
    sensitivity_dbm: float = TAG_SENSITIVITY_DBM.value
    backscatter_loss_db: float = TAG_BACKSCATTER_LOSS_DB.value
    peak_gain_dbi: float = TAG_PEAK_GAIN_DBI.value

    def __post_init__(self) -> None:
        if self.sensitivity_dbm >= 0:
            raise RfError(
                f"a passive tag wakes below 0 dBm and {self.sensitivity_dbm} dBm is not below it"
            )
        if self.backscatter_loss_db < 0:
            raise RfError(
                f"backscatter returns less than it receives and {self.backscatter_loss_db} dB "
                "of loss is a gain"
            )


@dataclass(frozen=True, slots=True)
class TagPose:
    """Where one tag is, which way its dipole points, and what it sits behind."""

    position_m: Vec3
    orientation: Orientation
    occluding_material: Material = Material.NONE
    depth_in_pallet: int = 0

    def __post_init__(self) -> None:
        if self.depth_in_pallet < 0:
            raise RfError(f"a depth in the pallet is not negative and {self.depth_in_pallet} is")


@dataclass(frozen=True, slots=True)
class Propagation:
    """What the space between the antenna and the tag does to the signal."""

    path_loss_exponent: float = 2.0
    k_factor_db: float = DEFAULT_K_FACTOR_DB.value


@dataclass(frozen=True, slots=True)
class ReadZone:
    """One portal: its antennas, its depth along travel, and how fast its reader inventories."""

    portal_id: str
    antennas: tuple[Antenna, ...]
    zone_length_m: float
    inventory_round_rate_hz: float
    noise_floor_dbm: float = QUIET_NOISE_FLOOR_DBM.value
    dense_reader_mode: bool = False
    propagation: Propagation = field(default_factory=Propagation)

    def __post_init__(self) -> None:
        if not self.antennas:
            raise RfError(f"portal {self.portal_id!r} has no antenna, so it has no read zone")
        ids = [antenna.antenna_id for antenna in self.antennas]
        if len(set(ids)) != len(ids):
            raise RfError(f"portal {self.portal_id!r} lists an antenna id twice: {sorted(ids)}")
        if self.zone_length_m <= 0:
            raise RfError(f"a read zone has a positive length and {self.zone_length_m} m is not")
        if self.inventory_round_rate_hz <= 0:
            raise RfError(
                f"a reader inventories at a positive rate and {self.inventory_round_rate_hz} Hz "
                "is not one"
            )

    @property
    def round_rate_hz(self) -> float:
        """Rounds a second, after what dense-reader mode costs."""
        if self.dense_reader_mode:
            return self.inventory_round_rate_hz * DENSE_READER_ROUND_FACTOR.value
        return self.inventory_round_rate_hz


class MissCause(StrEnum):
    """What a missed pass ran out of. Exactly one names each miss (INV-RF-5)."""

    OUT_OF_RANGE = "out_of_range"
    ORIENTATION_NULL = "orientation_null"
    OCCLUSION = "occlusion"
    COLLISION = "collision"
    SPEED = "speed"
    INTERFERENCE = "interference"


def _field_direction(antenna: Antenna) -> Vec3:
    """The electric field direction of a linearly polarized antenna."""
    boresight = antenna.boresight.unit()
    horizontal = Vec3(0.0, 0.0, 1.0).cross(boresight)
    if horizontal.norm < 1e-12:
        # Boresight straight up or down: every direction across it is horizontal.
        horizontal = Vec3(1.0, 0.0, 0.0)
    horizontal = horizontal.unit()
    if antenna.polarization is Polarization.LINEAR_H:
        return horizontal
    return boresight.cross(horizontal).unit()


def _polarization_loss_db(antenna: Antenna, tag_axis: Vec3, line_of_sight: Vec3) -> float:
    if antenna.polarization.circular:
        return circular_to_linear_loss_db()
    # Only the parts of the two directions that lie across the path matter.
    across = [
        direction - line_of_sight.scaled(direction.dot(line_of_sight))
        for direction in (_field_direction(antenna), tag_axis)
    ]
    if min(part.norm for part in across) < 1e-12:
        return linear_polarization_loss_db(math.pi / 2)
    return linear_polarization_loss_db(_angle(across[0], across[1]))


def link_terms(
    zone: ReadZone,
    antenna: Antenna,
    tag: TagModel,
    pose: TagPose,
    *,
    aligned: bool = False,
    unoccluded: bool = False,
    quiet: bool = False,
) -> LinkTerms:
    """The budget of one tag against one antenna of a zone.

    The three flags each remove one family of loss, which is how a miss is
    charged to a cause. `aligned` turns the tag broadside to the antenna with
    its polarization matched. `unoccluded` takes the material away. `quiet`
    lowers the reader's noise floor to that of a reader with nothing near it.
    """
    span = pose.position_m - antenna.position_m
    if span.norm == 0:
        raise RfError(
            f"the tag sits on antenna {antenna.antenna_id!r}, and a path of no length has no loss"
        )
    line_of_sight = span.unit()
    tag_axis = pose.orientation.unit()

    if aligned:
        tag_pattern_db = 0.0
        polarization_db = 0.0 if not antenna.polarization.circular else circular_to_linear_loss_db()
    else:
        tag_pattern_db = dipole_pattern_db(_angle(tag_axis, line_of_sight))
        polarization_db = _polarization_loss_db(antenna, tag_axis, line_of_sight)

    noise_floor = zone.noise_floor_dbm
    if quiet:
        noise_floor = min(noise_floor, QUIET_NOISE_FLOOR_DBM.value)

    return LinkTerms(
        tx_power_dbm=antenna.tx_power_dbm,
        cable_loss_db=antenna.cable_loss_db,
        reader_gain_dbi=antenna.peak_gain_dbi
        + antenna.pattern.gain_db(antenna.boresight.unit(), line_of_sight),
        tag_gain_dbi=tag.peak_gain_dbi + tag_pattern_db,
        path_loss_db=path_loss_db(
            span.norm,
            center_frequency_hz(antenna.band),
            exponent=zone.propagation.path_loss_exponent,
        ),
        polarization_loss_db=polarization_db,
        occlusion_loss_db=(
            0.0 if unoccluded else occlusion_loss_db(pose.occluding_material, pose.depth_in_pallet)
        ),
        backscatter_loss_db=tag.backscatter_loss_db,
        tag_sensitivity_dbm=tag.sensitivity_dbm,
        reader_sensitivity_dbm=noise_floor + REQUIRED_SNR_DB.value,
    )


def singulation_probability(tags_in_zone: int, q: int) -> float:
    """The chance a tag answers alone in a frame of 2 ** q slots shared with the others.

    Each of the other tags picks one of the slots at random, and the tag is
    heard when none of them picks its own.
    """
    if tags_in_zone < 1:
        raise RfError(f"a zone being read holds at least one tag and {tags_in_zone} is not that")
    if not 0 <= q <= MAX_Q:
        raise RfError(f"Q is an integer from 0 to {MAX_Q} and {q} is outside it")
    return (1.0 - 1.0 / (1 << q)) ** (tags_in_zone - 1)


@dataclass(frozen=True, slots=True)
class RoundSupply:
    """How many inventory rounds one tag gets during one pass."""

    dwell_s: float
    #: Rounds the dwell holds, before any is lost to another tag.
    available: int
    #: Rounds this tag is heard alone in.
    singulated: int


def round_supply(
    zone: ReadZone,
    *,
    pallet_speed_mps: float,
    tags_in_zone: int = 1,
    q: int | None = None,
    dwell_s: float | None = None,
) -> RoundSupply:
    """The rounds a reader has for one tag on one pass.

    The dwell is the zone's depth over the pallet's speed. `dwell_s` names it
    outright where it is something else: a neighboring reader has a tag in the
    air for as long as the tag stays in its own portal's zone.
    """
    if pallet_speed_mps <= 0:
        raise RfError(f"a pallet passing a portal moves and {pallet_speed_mps} m/s does not")
    if dwell_s is not None and dwell_s < 0:
        raise RfError(f"a dwell is not negative and {dwell_s} s is")
    q = int(DEFAULT_Q.value) if q is None else q
    dwell = zone.zone_length_m / pallet_speed_mps if dwell_s is None else dwell_s
    rounds = dwell * zone.round_rate_hz
    return RoundSupply(
        dwell_s=dwell,
        available=math.floor(rounds + _ROUND_EPSILON),
        singulated=math.floor(rounds * singulation_probability(tags_in_zone, q) + _ROUND_EPSILON),
    )


def _miss_cause(
    zone: ReadZone, antenna: Antenna, tag: TagModel, pose: TagPose, supply: RoundSupply
) -> MissCause:
    """What a miss on this pass is charged to: the first thing the pass ran out of.

    The order is the order the terms enter. Rounds come first, because a pass
    with no round reads nothing whatever the link is. Then the link, built up
    one family of loss at a time against the antenna that hears the tag best:
    path and antenna pattern alone, then the tag's orientation, then the
    material in the way, and last the reader's raised noise floor.
    """
    if supply.available == 0:
        return MissCause.SPEED
    if supply.singulated == 0:
        return MissCause.COLLISION
    if link_terms(zone, antenna, tag, pose).closes:
        # The link closes on the average channel, so the miss was a run of
        # faded rounds, and what would have cured it is more rounds.
        return MissCause.COLLISION if supply.singulated < supply.available else MissCause.SPEED
    if not link_terms(zone, antenna, tag, pose, aligned=True, unoccluded=True, quiet=True).closes:
        return MissCause.OUT_OF_RANGE
    if not link_terms(zone, antenna, tag, pose, unoccluded=True, quiet=True).closes:
        return MissCause.ORIENTATION_NULL
    if not link_terms(zone, antenna, tag, pose, quiet=True).closes:
        return MissCause.OCCLUSION
    return MissCause.INTERFERENCE


@dataclass(frozen=True, slots=True)
class PassRead:
    """One tag's pass through one portal, as probabilities."""

    supply: RoundSupply
    #: Rounds each antenna gets, in the order the zone lists its antennas.
    antenna_rounds: tuple[int, ...]
    #: The chance both links close on one round, for each antenna.
    p_round: tuple[float, ...]
    #: The chance the pass yields at least one read.
    p_read: float
    #: What a miss on this pass is charged to.
    miss_cause: MissCause


def read_probability(
    zone: ReadZone,
    tag: TagModel,
    pose: TagPose,
    *,
    pallet_speed_mps: float,
    tags_in_zone: int = 1,
    q: int | None = None,
    dwell_s: float | None = None,
) -> PassRead:
    """The chance one tag is read on one pass, and the cause a miss would carry.

    `dwell_s` is how long the reader has the tag in the air, where that is not
    the zone's own depth over the pallet's speed.
    """
    supply = round_supply(
        zone,
        pallet_speed_mps=pallet_speed_mps,
        tags_in_zone=tags_in_zone,
        q=q,
        dwell_s=dwell_s,
    )
    terms = [link_terms(zone, antenna, tag, pose) for antenna in zone.antennas]
    p_round = tuple(term.round_probability(zone.propagation.k_factor_db) for term in terms)

    share, extra = divmod(supply.singulated, len(zone.antennas))
    antenna_rounds = tuple(share + (index < extra) for index in range(len(zone.antennas)))

    all_miss = 1.0
    for probability, rounds in zip(p_round, antenna_rounds, strict=True):
        all_miss *= (1.0 - probability) ** rounds

    best = min(range(len(terms)), key=lambda index: terms[index].fade_threshold_db)
    return PassRead(
        supply=supply,
        antenna_rounds=antenna_rounds,
        p_round=p_round,
        p_read=1.0 - all_miss,
        miss_cause=_miss_cause(zone, zone.antennas[best], tag, pose, supply),
    )


def draw_reads(rng: Any, model: PassRead) -> int:
    """How many rounds read the tag on one pass, drawn from an injected generator.

    Zero is a miss, and it carries `model.miss_cause`. The generator is one
    `twinflow.rng.generator_for` built for the portal's stream, used through
    its `binomial` method, so the draw is the caller's stream and no other.
    """
    return sum(
        int(rng.binomial(rounds, probability))
        for probability, rounds in zip(model.p_round, model.antenna_rounds, strict=True)
    )


def draw_passes(rng: Any, model: PassRead, passes: int) -> Any:
    """The rounds that read the tag on each of many passes, as the generator's own array.

    One entry a pass, drawn round by round like `draw_reads` and in one call an
    antenna, so a fleet of portals over a shift is a handful of draws. An entry
    of zero is a missed pass. This package imports no array library, so the
    return type is whatever the injected generator's `binomial` returns for a
    `size`.
    """
    if passes < 1:
        raise RfError(f"a count of passes is at least one and {passes} is not")
    total: Any = None
    for probability, rounds in zip(model.p_round, model.antenna_rounds, strict=True):
        drawn = rng.binomial(rounds, probability, size=passes)
        total = drawn if total is None else total + drawn
    return total
