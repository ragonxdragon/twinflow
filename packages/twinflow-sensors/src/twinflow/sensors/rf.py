"""The RF link budget of a UHF RFID read: what the tag receives, what the reader hears back.

Requirement E46, and section 5.21 of docs/design/iot-fleet.md. A passive tag is
powered by the reader's own carrier, so a read needs two links to close. The
forward link has to deliver enough power to wake the tag's chip. The reverse
link has to return enough of the backscattered signal for the reader to decode
it over its noise floor. The budget below is that section's, term for term:

    P_tag = P_tx - L_cable + G_ant + G_tag - PL(d) - L_pol - L_occlusion + fading
    P_rx  = P_tag - L_backscatter + G_tag + G_ant - L_cable - PL(d) + fading

This module is the arithmetic and nothing else: no geometry, no reader, no
random draw. `read_zone` turns a portal and a tag pose into the terms, and the
fading here is a probability in closed form, so the same inputs give the same
number on every machine without a seed.

Two rules hold the numbers to account.

Every physical number is a `PhysicalConstant` with a source, and the source is
a named published reference, a named regulation, or the sentence that says the
number is this repository's assumption (INV-RF-6). The occlusion losses are the
plain case: no measurement series for these materials at 900 MHz stands behind
them, so they claim an ordering and not a magnitude (INV-RF-7).

The free-space case is the closed form. `path_loss_db` at exponent 2 is the
Friis path loss, and gate VAL-GATE-RF-001 compares the received power with the
Friis formula computed in watts by a second route.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

#: The one source string a number may carry when nothing published stands
#: behind it. INV-RF-6 accepts this sentence and no paraphrase of it.
MODELING_ASSUMPTION = "repo-defined modeling assumption, not a measurement"


class RfError(ValueError):
    """An RF quantity outside what the model can compute or what physics allows."""


@dataclass(frozen=True, slots=True)
class PhysicalConstant:
    """One number, its unit, and where it comes from."""

    name: str
    value: float
    unit: str
    source: str

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise RfError(f"the constant {self.name!r} names no source")

    @property
    def assumed(self) -> bool:
        """True when the number is this repository's assumption and not a published one."""
        return self.source == MODELING_ASSUMPTION


SPEED_OF_LIGHT = PhysicalConstant(
    name="speed_of_light",
    value=299_792_458.0,
    unit="m/s",
    source=(
        "BIPM, The International System of Units (SI), 9th edition, 2019: "
        "the defining constant c, exact by definition"
    ),
)

#: The fraction of a circularly polarized wave's power a linearly polarized
#: antenna accepts. Carried at single-source confidence: the book is paid and
#: was not retrieved, which docs/design/iot-fleet.md 5.21 states in text.
CIRCULAR_TO_LINEAR_FACTOR = PhysicalConstant(
    name="circular_to_linear_polarization_factor",
    value=0.5,
    unit="1",
    source=(
        "Balanis, Antenna Theory: Analysis and Design, 4th edition, 2016, section 2.12 "
        "(single source, not retrieved)"
    ),
)

#: A perfect polarization null is an infinite loss on paper and never in a
#: building, where some reflected path always arrives rotated.
POLARIZATION_NULL_FLOOR_DB = PhysicalConstant(
    name="polarization_null_floor", value=30.0, unit="dB", source=MODELING_ASSUMPTION
)

#: The same floor for the null of an antenna pattern, for the same reason.
PATTERN_NULL_FLOOR_DB = PhysicalConstant(
    name="pattern_null_floor", value=30.0, unit="dB", source=MODELING_ASSUMPTION
)

#: Where the exponent model is pinned to free space. One meter is a convention.
REFERENCE_DISTANCE_M = PhysicalConstant(
    name="path_loss_reference_distance", value=1.0, unit="m", source=MODELING_ASSUMPTION
)

#: The gain of a half-wave dipole over an isotropic antenna, which is what
#: turns a gain in dBi into the gain effective radiated power is stated in.
#: Not quoted from a book: the directivity of a thin half-wave dipole with a
#: sinusoidal current is 2 over the integral of cos(pi/2 cos t) ** 2 / sin t
#: from 0 to pi, which is 1.64, and the test suite integrates it.
HALF_WAVE_DIPOLE_GAIN_DBI = PhysicalConstant(
    name="half_wave_dipole_gain",
    value=2.15,
    unit="dBi",
    source=(
        "derived: 10 log10 of the directivity 1.64 of a thin half-wave dipole with a "
        "sinusoidal current, integrated in the test suite"
    ),
)


class Material(StrEnum):
    """What sits between a tag and the antenna, in the order it attenuates."""

    NONE = "none"
    CARDBOARD = "cardboard"
    LIQUID = "liquid"
    METAL = "metal"


#: Loss for each layer of material between the tag and the antenna. The claim
#: is the ordering. A pallet of bottled product reads worse than a pallet of
#: empty totes, and by how much is an open question in the design.
OCCLUSION_LOSS_DB: dict[Material, PhysicalConstant] = {
    Material.NONE: PhysicalConstant("occlusion_none", 0.0, "dB/layer", MODELING_ASSUMPTION),
    Material.CARDBOARD: PhysicalConstant(
        "occlusion_cardboard", 0.5, "dB/layer", MODELING_ASSUMPTION
    ),
    Material.LIQUID: PhysicalConstant("occlusion_liquid", 6.0, "dB/layer", MODELING_ASSUMPTION),
    Material.METAL: PhysicalConstant("occlusion_metal", 20.0, "dB/layer", MODELING_ASSUMPTION),
}


class Band(StrEnum):
    """The UHF RFID bands of the two regulations the design reads."""

    US_902_928 = "us_902_928"
    EU_865_868 = "eu_865_868"
    EU_915_921 = "eu_915_921"


#: Band edges in megahertz. The first is the band 47 CFR 15.247 names, the
#: other two are the bands in the title of ETSI EN 302 208 V3.3.1, both as
#: docs/design/iot-fleet.md 3.7 records them.
BAND_EDGES_MHZ: dict[Band, tuple[float, float]] = {
    Band.US_902_928: (902.0, 928.0),
    Band.EU_865_868: (865.0, 868.0),
    Band.EU_915_921: (915.0, 921.0),
}

#: Every constant of the link budget, for INV-RF-6 to read.
LINK_CONSTANTS: tuple[PhysicalConstant, ...] = (
    SPEED_OF_LIGHT,
    CIRCULAR_TO_LINEAR_FACTOR,
    POLARIZATION_NULL_FLOOR_DB,
    PATTERN_NULL_FLOOR_DB,
    REFERENCE_DISTANCE_M,
    HALF_WAVE_DIPOLE_GAIN_DBI,
    *OCCLUSION_LOSS_DB.values(),
)

#: The largest Rician K factor the fading sum is computed for. The bound keeps
#: the sum short and its first term far from underflow.
MAX_K_FACTOR_DB = 20.0


def center_frequency_hz(band: Band) -> float:
    """The middle of a band, which is the carrier the budget is computed at."""
    low, high = BAND_EDGES_MHZ[band]
    return (low + high) / 2 * 1e6


def wavelength_m(frequency_hz: float) -> float:
    if frequency_hz <= 0:
        raise RfError(f"a carrier frequency is positive and {frequency_hz} Hz is not")
    return SPEED_OF_LIGHT.value / frequency_hz


def free_space_path_loss_db(distance_m: float, frequency_hz: float) -> float:
    """The Friis path loss between isotropic antennas: 20 log10(4 pi d / lambda)."""
    if distance_m <= 0:
        raise RfError(f"a path has a positive length and {distance_m} m is not one")
    return 20 * math.log10(4 * math.pi * distance_m / wavelength_m(frequency_hz))


def path_loss_db(distance_m: float, frequency_hz: float, *, exponent: float = 2.0) -> float:
    """Path loss on the exponent model, pinned to free space at the reference distance.

    PL(d) = PL(d0) + 10 n log10(d / d0). At n = 2 this is free space at every
    distance. A rack aisle is configured above 2, and that exponent is the
    configuration's assumption to carry.
    """
    if exponent <= 0:
        raise RfError(f"a path-loss exponent is positive and {exponent} is not")
    if distance_m <= 0:
        raise RfError(f"a path has a positive length and {distance_m} m is not one")
    reference = REFERENCE_DISTANCE_M.value
    return free_space_path_loss_db(reference, frequency_hz) + 10 * exponent * math.log10(
        distance_m / reference
    )


def _floored_db(power_ratio: float, floor_db: float) -> float:
    """A power ratio at or below one, as a gain in decibels no lower than the floor."""
    if power_ratio <= 10 ** (-floor_db / 10):
        return -floor_db
    return 10 * math.log10(power_ratio)


def dipole_pattern_db(angle_from_axis_rad: float) -> float:
    """Gain of a short dipole relative to its peak: sin squared of the angle from its axis.

    Broadside is 0 dB. Along the axis is the null, held at the pattern floor.
    """
    return _floored_db(math.sin(angle_from_axis_rad) ** 2, PATTERN_NULL_FLOOR_DB.value)


def patch_pattern_db(angle_from_boresight_rad: float, *, exponent: float) -> float:
    """Gain of a patch relative to its peak: cosine to the n of the angle off boresight.

    Behind the ground plane the pattern is held at the floor.
    """
    if exponent <= 0:
        raise RfError(f"a patch pattern exponent is positive and {exponent} is not")
    cosine = math.cos(angle_from_boresight_rad)
    if cosine <= 0:
        return -PATTERN_NULL_FLOOR_DB.value
    return _floored_db(cosine**exponent, PATTERN_NULL_FLOOR_DB.value)


def circular_to_linear_loss_db() -> float:
    """What a circularly polarized reader antenna loses into a linear tag, at any rotation."""
    return -10 * math.log10(CIRCULAR_TO_LINEAR_FACTOR.value)


def linear_polarization_loss_db(relative_angle_rad: float) -> float:
    """Loss between two linear polarizations at a relative angle, held at the null floor."""
    return -_floored_db(math.cos(relative_angle_rad) ** 2, POLARIZATION_NULL_FLOOR_DB.value)


def occlusion_loss_db(material: Material, layers: int) -> float:
    """Loss through a number of layers of one material."""
    if layers < 0:
        raise RfError(f"a count of layers is not negative and {layers} is")
    return OCCLUSION_LOSS_DB[material].value * layers


def _poisson_mixture_survival(noncentrality: float, threshold: float) -> float:
    """P(X > 2 * threshold) for a noncentral chi-square X with two degrees of freedom.

    X with noncentrality 2 * lam is a Poisson(lam) mixture of central chi-squares
    with 2 + 2k degrees of freedom, and the survival of each of those at
    2 * threshold is the Poisson(threshold) distribution function at k. Every
    term is positive, so the sum loses nothing to cancellation.
    """
    if threshold <= 0:
        return 1.0
    if threshold > 700:
        return 0.0
    weight = math.exp(-noncentrality)
    term = math.exp(-threshold)
    cumulative = term
    total = weight * cumulative
    k = 0
    while k < noncentrality or weight > 1e-18 * max(total, 1e-300):
        k += 1
        weight *= noncentrality / k
        term *= threshold / k
        cumulative += term
        total += weight * cumulative
        if weight == 0.0:
            break
    return min(1.0, max(0.0, total))


def rician_survival(k_factor_db: float, fade_db: float) -> float:
    """The probability that Rician fading gives at least `fade_db` of power gain.

    The gain is relative to the mean power, so 0 dB is the average channel. A
    K factor far below zero decibels is Rayleigh fading, where the answer is
    exp(-x) for a power ratio x.
    """
    if k_factor_db > MAX_K_FACTOR_DB:
        raise RfError(
            f"a Rician K factor above {MAX_K_FACTOR_DB} dB is outside the fading sum, "
            f"and {k_factor_db} dB was given"
        )
    k = 10 ** (k_factor_db / 10)
    if fade_db > 60:
        return 0.0
    return _poisson_mixture_survival(k, (k + 1) * 10 ** (fade_db / 10))


@dataclass(frozen=True, slots=True)
class LinkTerms:
    """Every term of one tag's budget against one antenna, in decibels.

    The two gains are the antenna gains in the direction of the other end, so
    the pattern is already applied. Nothing here is random: fading enters as
    the threshold a draw has to clear.
    """

    tx_power_dbm: float
    cable_loss_db: float
    reader_gain_dbi: float
    tag_gain_dbi: float
    path_loss_db: float
    polarization_loss_db: float
    occlusion_loss_db: float
    backscatter_loss_db: float
    tag_sensitivity_dbm: float
    reader_sensitivity_dbm: float

    @property
    def tag_power_dbm(self) -> float:
        """Power at the tag's chip on the average channel."""
        return (
            self.tx_power_dbm
            - self.cable_loss_db
            + self.reader_gain_dbi
            + self.tag_gain_dbi
            - self.path_loss_db
            - self.polarization_loss_db
            - self.occlusion_loss_db
        )

    @property
    def reader_power_dbm(self) -> float:
        """Backscattered power at the reader's port on the average channel."""
        return (
            self.tag_power_dbm
            - self.backscatter_loss_db
            + self.tag_gain_dbi
            + self.reader_gain_dbi
            - self.cable_loss_db
            - self.path_loss_db
        )

    @property
    def forward_margin_db(self) -> float:
        return self.tag_power_dbm - self.tag_sensitivity_dbm

    @property
    def reverse_margin_db(self) -> float:
        return self.reader_power_dbm - self.reader_sensitivity_dbm

    @property
    def fade_threshold_db(self) -> float:
        """The fading gain a round needs for both links to close.

        One draw of the channel serves a round, and the signal crosses that
        channel once on the way out and again on the way back. So a gain of f
        decibels adds f to the forward margin and 2f to the reverse margin, and
        both are non-negative exactly when f clears the larger of two floors.
        """
        return max(-self.forward_margin_db, -self.reverse_margin_db / 2)

    @property
    def closes(self) -> bool:
        """True when both links close on the average channel, with no help from fading."""
        return self.fade_threshold_db <= 0

    def round_probability(self, k_factor_db: float) -> float:
        """The probability that both links close on one inventory round."""
        return rician_survival(k_factor_db, self.fade_threshold_db)
