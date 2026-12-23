"""The regulatory ceilings on what a reader antenna may radiate.

Requirement E46, section 3.7 of docs/design/iot-fleet.md, and VG-IOT-04. The
link budget will compute a read for an antenna at any power. This module says
whether that antenna is one a site may switch on.

Each regulation states its ceiling in its own quantity, and a `RegulatoryLimit`
carries the quantity beside the number. Comparing a conducted limit with an
effective radiated power is the mistake that makes a compliance check useless.

In the United States band the quantity is the reader's peak conducted output
power. 47 CFR 15.247(b)(2) allows a frequency hopping system in 902 to 928 MHz
1 watt when it employs at least 50 hopping channels. Paragraph (b)(4) bases
that limit on antennas whose directional gain does not exceed 6 dBi, and takes
the conducted power down by the amount in dB that the gain exceeds 6 dBi. Both
paragraphs were read in the eCFR on 2026-12-23. A reader here is taken to hop
over at least 50 channels. Cable loss earns nothing back: the paragraphs speak
of the conducted output power and the antenna's gain, and of nothing between.

In the two European bands the quantity is effective radiated power. ETSI EN 302
208 V3.3.1 gives 33 dBm in 865 to 868 MHz and 36 dBm in 915 to 921 MHz, and
couples the antenna's beam-width to the power radiated, so an antenna can meet
the ceiling and still be refused. Those clauses are carried as section 3.7 of
the design document records them. The standard was not read again for this
module.

Effective radiated power is the power supplied to the antenna times its gain
relative to a half-wave dipole, which is the definition 47 CFR 2.1 carries from
the Radio Regulations. The power supplied to the antenna is the reader's
output less the cable's loss.

The beam-width is the pattern's widest half-power cut. A dipole therefore
counts as 360 degrees however it is mounted, and a horizontally mounted dipole
at high power can be refused here where the clause would allow it.

Nothing in `read_zone` calls this module. An `Antenna` can still be built at a
power no regulation allows, and `check_antenna` is how a caller finds out.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from twinflow.sensors.read_zone import Antenna, ReadZone
from twinflow.sensors.rf import HALF_WAVE_DIPOLE_GAIN_DBI, Band, RfError

_ETSI = "ETSI EN 302 208 V3.3.1 (2020-08), "
_AS_RECORDED = ", as docs/design/iot-fleet.md 3.7 records it"

#: Float noise allowed where a power sits on a limit on paper.
_EPSILON_DB = 1e-9


class RegulatoryError(RfError):
    """An antenna configured beyond what its band's regulation allows."""


class Region(StrEnum):
    """The regulation a band falls under."""

    FCC = "fcc"
    ETSI = "etsi"


class PowerQuantity(StrEnum):
    """What a ceiling is a ceiling on."""

    PEAK_CONDUCTED = "peak_conducted_output_power"
    EFFECTIVE_RADIATED = "effective_radiated_power"


@dataclass(frozen=True, slots=True)
class BeamwidthRule:
    """Above a radiated power, the widest beam the regulation allows."""

    above_mw: float
    max_beamwidth_deg: float


@dataclass(frozen=True, slots=True)
class RegulatoryLimit:
    """One band's ceiling: the quantity, the number, and the clause it is read from."""

    region: Region
    band: Band
    quantity: PowerQuantity
    ceiling_dbm: float
    source: str
    #: The antenna gain the ceiling assumes. Conducted power comes down by
    #: every decibel of gain above it. Absent where the ceiling is radiated.
    gain_allowance_dbi: float | None = None
    #: In rising order of power. Empty where beam-width is not regulated.
    beamwidth_rules: tuple[BeamwidthRule, ...] = ()

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise RfError(f"the limit for {self.band.value} names no source")
        powers = [rule.above_mw for rule in self.beamwidth_rules]
        if powers != sorted(powers):
            raise RfError(f"the beam-width rules for {self.band.value} are not in rising order")


REGULATORY_LIMITS: dict[Band, RegulatoryLimit] = {
    Band.US_902_928: RegulatoryLimit(
        region=Region.FCC,
        band=Band.US_902_928,
        quantity=PowerQuantity.PEAK_CONDUCTED,
        ceiling_dbm=30.0,
        gain_allowance_dbi=6.0,
        source=(
            "47 CFR 15.247(b)(2) and (b)(4), eCFR, read 2026-12-23: 1 watt for a frequency "
            "hopping system of at least 50 channels, with antenna gain up to 6 dBi"
        ),
    ),
    Band.EU_865_868: RegulatoryLimit(
        region=Region.ETSI,
        band=Band.EU_865_868,
        quantity=PowerQuantity.EFFECTIVE_RADIATED,
        ceiling_dbm=33.0,
        beamwidth_rules=(BeamwidthRule(500.0, 180.0), BeamwidthRule(1000.0, 90.0)),
        source=f"{_ETSI}clauses 4.3.3.3.1 and 4.3.4.3{_AS_RECORDED}",
    ),
    Band.EU_915_921: RegulatoryLimit(
        region=Region.ETSI,
        band=Band.EU_915_921,
        quantity=PowerQuantity.EFFECTIVE_RADIATED,
        ceiling_dbm=36.0,
        beamwidth_rules=(BeamwidthRule(1000.0, 180.0), BeamwidthRule(2000.0, 90.0)),
        source=f"{_ETSI}clauses 4.3.3.3.2 and 4.3.4.3{_AS_RECORDED}",
    ),
}


def region_of(band: Band) -> Region:
    """The regulation a band is operated under."""
    return REGULATORY_LIMITS[band].region


def eirp_dbm(antenna: Antenna) -> float:
    """Power radiated on boresight, relative to an isotropic antenna."""
    return antenna.tx_power_dbm - antenna.cable_loss_db + antenna.peak_gain_dbi


def effective_radiated_power_dbm(antenna: Antenna) -> float:
    """Power radiated on boresight, relative to a half-wave dipole."""
    return eirp_dbm(antenna) - HALF_WAVE_DIPOLE_GAIN_DBI.value


def _dbm(milliwatts: float) -> float:
    return 10.0 * math.log10(milliwatts)


def _allowed_dbm(limit: RegulatoryLimit, antenna: Antenna) -> float:
    """The most of the limit's quantity this antenna may carry."""
    if limit.quantity is PowerQuantity.PEAK_CONDUCTED:
        over = 0.0
        if limit.gain_allowance_dbi is not None:
            over = max(0.0, antenna.peak_gain_dbi - limit.gain_allowance_dbi)
        return limit.ceiling_dbm - over
    allowed = limit.ceiling_dbm
    beamwidth = antenna.pattern.half_power_beamwidth_deg
    for rule in reversed(limit.beamwidth_rules):
        if beamwidth > rule.max_beamwidth_deg + _EPSILON_DB:
            allowed = min(allowed, _dbm(rule.above_mw))
    return allowed


def _max_beamwidth_deg(limit: RegulatoryLimit, radiated_dbm: float) -> float | None:
    """The widest beam allowed at a radiated power, or nothing where any beam is."""
    widest = None
    for rule in limit.beamwidth_rules:
        if radiated_dbm > _dbm(rule.above_mw) + _EPSILON_DB:
            widest = rule.max_beamwidth_deg
    return widest


@dataclass(frozen=True, slots=True)
class Compliance:
    """One antenna against the limit of its band."""

    antenna_id: str
    limit: RegulatoryLimit
    #: The antenna's value of the quantity the limit is stated in.
    value_dbm: float
    #: The most of that quantity this antenna may carry, its gain and its
    #: beam-width taken into account.
    allowed_dbm: float
    beamwidth_deg: float
    #: The widest beam allowed at the antenna's radiated power, where one is.
    max_beamwidth_deg: float | None
    violations: tuple[str, ...]

    @property
    def compliant(self) -> bool:
        return not self.violations

    @property
    def headroom_db(self) -> float:
        """How far below its limit the antenna sits. Negative when it is over."""
        return self.allowed_dbm - self.value_dbm


def check_antenna(antenna: Antenna) -> Compliance:
    """Hold one antenna to the regulation of its band, and say how it fails."""
    limit = REGULATORY_LIMITS[antenna.band]
    beamwidth = antenna.pattern.half_power_beamwidth_deg
    violations: list[str] = []

    if limit.quantity is PowerQuantity.PEAK_CONDUCTED:
        value = antenna.tx_power_dbm
        allowed = _allowed_dbm(limit, antenna)
        widest = None
        if value > allowed + _EPSILON_DB:
            violations.append(
                f"antenna {antenna.antenna_id!r} is fed {value:.2f} dBm of conducted power and "
                f"{allowed:.2f} dBm is the most its {antenna.peak_gain_dbi:.2f} dBi of gain allows"
            )
    else:
        value = effective_radiated_power_dbm(antenna)
        allowed = _allowed_dbm(limit, antenna)
        widest = _max_beamwidth_deg(limit, value)
        if value > limit.ceiling_dbm + _EPSILON_DB:
            violations.append(
                f"antenna {antenna.antenna_id!r} radiates {value:.2f} dBm e.r.p. and the band's "
                f"ceiling is {limit.ceiling_dbm:.2f} dBm"
            )
        if widest is not None and beamwidth > widest + _EPSILON_DB:
            violations.append(
                f"antenna {antenna.antenna_id!r} radiates {value:.2f} dBm e.r.p. through a beam "
                f"of {beamwidth:.1f} degrees, and {widest:.0f} degrees is the widest allowed at "
                "that power"
            )

    return Compliance(
        antenna_id=antenna.antenna_id,
        limit=limit,
        value_dbm=value,
        allowed_dbm=allowed,
        beamwidth_deg=beamwidth,
        max_beamwidth_deg=widest,
        violations=tuple(violations),
    )


def check_zone(zone: ReadZone) -> tuple[Compliance, ...]:
    """Every antenna of a portal against its band's limit, in the portal's order."""
    return tuple(check_antenna(antenna) for antenna in zone.antennas)


def require_compliant(zone: ReadZone) -> None:
    """Refuse a portal with an antenna beyond its band's limit, naming every breach."""
    violations = [
        violation for compliance in check_zone(zone) for violation in compliance.violations
    ]
    if violations:
        raise RegulatoryError(f"portal {zone.portal_id!r}: " + "; ".join(violations))


def max_tx_power_dbm(antenna: Antenna) -> float:
    """The most conducted power the reader may feed this antenna, all else as it is.

    Where the limit is on radiated power, the cable's loss and the antenna's
    gain are what turn the allowed radiated power back into a reader setting.
    """
    limit = REGULATORY_LIMITS[antenna.band]
    allowed = _allowed_dbm(limit, antenna)
    if limit.quantity is PowerQuantity.PEAK_CONDUCTED:
        return allowed
    return allowed - (effective_radiated_power_dbm(antenna) - antenna.tx_power_dbm)
