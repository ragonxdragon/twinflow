"""Gate VAL-GATE-RF-001: the RF model against the Friis closed form.

The gate has three clauses. Received power matches the closed-form Friis
result to relative error 1e-9 at 20 sample geometries. Read probability is
monotone non-increasing in distance. Read probability is monotone in tag
orientation angle.

No public certified UHF RFID read-rate dataset exists, so the reference is the
formula and not a measurement. The first clause is only worth something if the
formula is computed a second way, so the reference below is written in watts
from Friis's transmission formula, P_r = P_t G_t G_r (lambda / (4 pi d)) ** 2,
with the antenna pattern applied as a plain power ratio. It shares no line with
the decibel arithmetic in `twinflow.sensors.rf`.
"""

from __future__ import annotations

import math

import pytest

from twinflow.sensors import (
    Antenna,
    Band,
    Orientation,
    PatchPattern,
    Polarization,
    ReadZone,
    TagModel,
    TagPose,
    Vec3,
    link_terms,
    read_probability,
)

RELATIVE_ERROR = 1e-9

#: Float noise allowed on a comparison that is an equality on paper.
SLACK = 1e-12

SPEED_OF_LIGHT_M_PER_S = 299_792_458.0
BAND_CENTER_HZ = {
    Band.US_902_928: 915.0e6,
    Band.EU_865_868: 866.5e6,
    Band.EU_915_921: 918.0e6,
}

HEIGHT_M = 1.5
PATCH_EXPONENT = 2.0
TAG = TagModel(tag_type_id="inlay-a")
UPRIGHT = Orientation(azimuth_deg=0.0, elevation_deg=90.0)

#: (band, conducted power in dBm, cable loss in dB, peak gain in dBi)
RADIOS = [
    (Band.US_902_928, 30.0, 1.0, 6.0),
    (Band.EU_865_868, 27.0, 0.5, 8.0),
    (Band.EU_915_921, 33.0, 2.0, 5.5),
    (Band.US_902_928, 24.0, 0.0, 9.0),
]

#: (distance along boresight in meters, offset across it in meters)
POSITIONS = [(0.5, 0.0), (1.0, 0.4), (2.0, 0.0), (3.5, 1.5), (6.0, 2.0)]

GEOMETRIES = [(radio, position) for radio in RADIOS for position in POSITIONS]


def _antenna(band: Band, power_dbm: float, cable_db: float, gain_dbi: float) -> Antenna:
    """A vertically polarized patch at the origin of the floor plan, looking along +x."""
    return Antenna(
        antenna_id="a1",
        position_m=Vec3(0.0, 0.0, HEIGHT_M),
        boresight=Orientation(azimuth_deg=0.0),
        peak_gain_dbi=gain_dbi,
        tx_power_dbm=power_dbm,
        cable_loss_db=cable_db,
        pattern=PatchPattern(exponent=PATCH_EXPONENT),
        polarization=Polarization.LINEAR_V,
        band=band,
    )


def _zone(antenna: Antenna) -> ReadZone:
    return ReadZone(
        portal_id="dock-3",
        antennas=(antenna,),
        zone_length_m=1.2,
        inventory_round_rate_hz=20.0,
    )


def _friis_watts(radio: tuple[Band, float, float, float], along_m: float, across_m: float) -> float:
    """Power at an upright tag, by Friis's formula in watts."""
    band, power_dbm, cable_db, gain_dbi = radio
    distance = math.hypot(along_m, across_m)
    transmitted = 10 ** ((power_dbm - cable_db - 30.0) / 10)
    off_boresight = math.atan2(across_m, along_m)
    reader_gain = 10 ** (gain_dbi / 10) * math.cos(off_boresight) ** PATCH_EXPONENT
    tag_gain = 10 ** (TAG.peak_gain_dbi / 10)
    wavelength = SPEED_OF_LIGHT_M_PER_S / BAND_CENTER_HZ[band]
    return transmitted * reader_gain * tag_gain * (wavelength / (4 * math.pi * distance)) ** 2


def test_the_gate_samples_twenty_geometries():
    assert len(GEOMETRIES) == 20
    assert len(set(GEOMETRIES)) == 20


@pytest.mark.parametrize(("radio", "position"), GEOMETRIES)
def test_received_power_is_the_friis_closed_form(radio, position):
    along, across = position
    antenna = _antenna(*radio)
    pose = TagPose(position_m=Vec3(along, across, HEIGHT_M), orientation=UPRIGHT)

    terms = link_terms(_zone(antenna), antenna, TAG, pose)
    modeled = 10 ** ((terms.tag_power_dbm - 30.0) / 10)

    expected = _friis_watts(radio, along, across)
    assert abs(modeled - expected) / expected <= RELATIVE_ERROR


@pytest.mark.parametrize("polarization", [Polarization.RHCP, Polarization.LINEAR_V])
def test_read_probability_never_rises_with_distance(polarization):
    antenna = _antenna(Band.US_902_928, 30.0, 1.0, 6.0)
    antenna = Antenna(
        antenna_id=antenna.antenna_id,
        position_m=antenna.position_m,
        boresight=antenna.boresight,
        peak_gain_dbi=antenna.peak_gain_dbi,
        tx_power_dbm=antenna.tx_power_dbm,
        cable_loss_db=antenna.cable_loss_db,
        polarization=polarization,
    )
    zone = _zone(antenna)
    distances = [0.25 * step for step in range(1, 161)]

    passes = [
        read_probability(
            zone,
            TAG,
            TagPose(position_m=Vec3(distance, 0.0, HEIGHT_M), orientation=UPRIGHT),
            pallet_speed_mps=1.5,
        )
        for distance in distances
    ]

    for nearer, farther in zip(passes, passes[1:], strict=False):
        assert farther.p_read <= nearer.p_read + SLACK
        assert farther.p_round[0] <= nearer.p_round[0] + SLACK
    # The sweep crosses the whole range, so the property is not vacuous.
    assert passes[0].p_read > 0.999
    assert passes[-1].p_read < 0.001


@pytest.mark.parametrize("polarization", [Polarization.RHCP, Polarization.LINEAR_V])
def test_read_probability_never_rises_as_the_tag_turns_end_on(polarization):
    """Upright is broadside to the antenna. Tilting the tag toward it is the null."""
    antenna = Antenna(
        antenna_id="a1",
        position_m=Vec3(0.0, 0.0, HEIGHT_M),
        boresight=Orientation(azimuth_deg=0.0),
        peak_gain_dbi=6.0,
        tx_power_dbm=30.0,
        cable_loss_db=1.0,
        polarization=polarization,
    )
    zone = _zone(antenna)
    position = Vec3(6.0, 0.0, HEIGHT_M)

    passes = [
        read_probability(
            zone,
            TAG,
            TagPose(position_m=position, orientation=Orientation(0.0, 90.0 - tilt)),
            pallet_speed_mps=1.5,
        )
        for tilt in range(91)
    ]

    for upright, tilted in zip(passes, passes[1:], strict=False):
        assert tilted.p_read <= upright.p_read + SLACK
        assert tilted.p_round[0] <= upright.p_round[0] + SLACK
    assert passes[0].p_read > passes[-1].p_read
