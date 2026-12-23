"""VG-IOT-04 of docs/design/iot-fleet.md: the regulatory ceilings and the beam-width coupling.

The gate compares the ceilings at the printed precision of each clause: 1 W and
6 dBi for 47 CFR 15.247, 33 dBm and 36 dBm for ETSI EN 302 208. It is failed by
an accepted antenna that exceeds a clause value, or by a refused antenna that
is inside every clause value.

The table below is transcribed for this file and shares nothing with the
module. The United States row is from 47 CFR 15.247(b)(2) and (b)(4) as the
eCFR printed them on 2026-12-23. The two European rows are from section 3.7 of
the design document, which records clauses 4.3.3.3.1, 4.3.3.3.2, and 4.3.4.3.
Legality is then worked out here in watts and milliwatts, not in the decibels
the module computes in, so the module is not checked against its own
arithmetic.

One refusal is outside the gate's second clause and is stated in the module: a
dipole counts as a beam of 360 degrees however it is mounted.
"""

from __future__ import annotations

import dataclasses
import functools
import itertools
import math

import pytest

from twinflow.sensors import (
    HALF_WAVE_DIPOLE_GAIN_DBI,
    REGULATORY_LIMITS,
    RF_CONSTANTS,
    Antenna,
    Band,
    DipolePattern,
    Orientation,
    PatchPattern,
    PowerQuantity,
    ReadZone,
    Region,
    RegulatoryError,
    RegulatoryLimit,
    RfError,
    TagModel,
    TagPose,
    Vec3,
    check_antenna,
    check_zone,
    effective_radiated_power_dbm,
    eirp_dbm,
    max_tx_power_dbm,
    read_probability,
    region_of,
    require_compliant,
)
from twinflow.sensors.regulatory import BeamwidthRule

# ------------------------------------------------- the clauses, transcribed

FCC_CEILING_W = 1.0
FCC_GAIN_DBI = 6.0

#: Band: (ceiling in dBm e.r.p., then (above this many mW, beam at most this wide)).
ETSI_CLAUSES = {
    Band.EU_865_868: (33.0, ((500.0, 180.0), (1000.0, 90.0))),
    Band.EU_915_921: (36.0, ((1000.0, 180.0), (2000.0, 90.0))),
}

#: The gain of a half-wave dipole over isotropic, as a power ratio.
DIPOLE_RATIO = 10 ** (2.15 / 10)

#: Float noise allowed where a power sits on a limit on paper.
EDGE = 1e-9

PATTERNS = {
    "patch_54": PatchPattern(exponent=6.0),
    "patch_90": PatchPattern(exponent=2.0),
    "patch_120": PatchPattern(exponent=1.0),
    "dipole": DipolePattern(),
}


def antenna(
    band: Band,
    *,
    tx_power_dbm: float,
    peak_gain_dbi: float = 6.0,
    cable_loss_db: float = 0.0,
    pattern: PatchPattern | DipolePattern | None = None,
    antenna_id: str = "a1",
) -> Antenna:
    return Antenna(
        antenna_id=antenna_id,
        position_m=Vec3(0.0, 0.0, 1.5),
        boresight=Orientation(azimuth_deg=0.0),
        peak_gain_dbi=peak_gain_dbi,
        tx_power_dbm=tx_power_dbm,
        cable_loss_db=cable_loss_db,
        pattern=pattern or PatchPattern(),
        band=band,
    )


@functools.cache
def beamwidth_deg(pattern: PatchPattern | DipolePattern) -> float:
    """The half-power beam-width, found by walking the pattern and not by formula."""
    if isinstance(pattern, DipolePattern):
        return 360.0
    steps = 200_000
    for index in range(steps):
        angle = math.pi / 2 * index / steps
        if math.cos(angle) ** pattern.exponent < 0.5:
            return 2 * math.degrees(angle)
    raise AssertionError("the pattern never falls to half power")


def within_the_clauses(candidate: Antenna) -> bool:
    """Legality from the transcribed clauses, in watts and milliwatts."""
    if candidate.band is Band.US_902_928:
        conducted_w = 10 ** ((candidate.tx_power_dbm - 30.0) / 10)
        over_db = max(0.0, candidate.peak_gain_dbi - FCC_GAIN_DBI)
        return conducted_w <= FCC_CEILING_W / 10 ** (over_db / 10) * (1 + EDGE)
    ceiling_dbm, steps = ETSI_CLAUSES[candidate.band]
    supplied_mw = 10 ** ((candidate.tx_power_dbm - candidate.cable_loss_db) / 10)
    erp_mw = supplied_mw * 10 ** (candidate.peak_gain_dbi / 10) / DIPOLE_RATIO
    if erp_mw > 10 ** (ceiling_dbm / 10) * (1 + EDGE):
        return False
    beam = beamwidth_deg(candidate.pattern)
    return all(
        beam <= widest + 0.01 for above_mw, widest in steps if erp_mw > above_mw * (1 + EDGE)
    )


GRID = [
    antenna(
        band,
        tx_power_dbm=20.0 + 0.5 * step,
        peak_gain_dbi=gain,
        cable_loss_db=cable,
        pattern=pattern,
    )
    for band, step, gain, cable, pattern in itertools.product(
        sorted(Band, key=lambda member: member.value),
        range(33),
        (2.0, 4.0, 6.0, 6.5, 8.0, 9.0, 12.0),
        (0.0, 1.2, 2.5),
        PATTERNS.values(),
    )
]


# ------------------------------------------------- the gate


def test_every_antenna_of_the_grid_is_judged_as_the_clauses_judge_it():
    """No accepted antenna exceeds a clause value, and no refused one is inside them all."""
    accepted = refused = 0
    for candidate in GRID:
        compliance = check_antenna(candidate)
        assert compliance.compliant == within_the_clauses(candidate), candidate
        accepted += compliance.compliant
        refused += not compliance.compliant
    assert accepted > 1000
    assert refused > 1000


def test_the_grid_reaches_every_band_on_both_sides_of_its_limit():
    for band in Band:
        verdicts = {
            check_antenna(candidate).compliant for candidate in GRID if candidate.band is band
        }
        assert verdicts == {True, False}, band


@pytest.mark.parametrize(
    ("tx_power_dbm", "gain_dbi", "cable_loss_db", "legal"),
    [
        (30.0, 6.0, 0.0, True),  # 1 W into 6 dBi, the clause's own case
        (30.01, 6.0, 0.0, False),
        (30.0, 6.01, 0.0, False),  # gain over 6 dBi takes power down dB for dB
        (27.0, 9.0, 0.0, True),
        (27.01, 9.0, 0.0, False),
        (30.0, 2.0, 0.0, True),
        (30.01, 2.0, 0.0, False),  # gain under 6 dBi earns nothing back
        (30.5, 6.0, 2.0, False),  # nor does a lossy cable
    ],
)
def test_the_fcc_ceiling_at_its_printed_precision(tx_power_dbm, gain_dbi, cable_loss_db, legal):
    candidate = antenna(
        Band.US_902_928,
        tx_power_dbm=tx_power_dbm,
        peak_gain_dbi=gain_dbi,
        cable_loss_db=cable_loss_db,
    )
    assert check_antenna(candidate).compliant is legal
    assert within_the_clauses(candidate) is legal


def at_erp(band: Band, erp_dbm: float, pattern_name: str) -> Antenna:
    """An antenna set to radiate a given e.r.p. through 8 dBi and 1.2 dB of cable."""
    return antenna(
        band,
        tx_power_dbm=erp_dbm - 8.0 + 2.15 + 1.2,
        peak_gain_dbi=8.0,
        cable_loss_db=1.2,
        pattern=PATTERNS[pattern_name],
    )


@pytest.mark.parametrize(
    ("band", "pattern_name", "erp_dbm", "legal"),
    [
        (Band.EU_865_868, "patch_90", 33.0, True),  # 33 dBm, the ceiling
        (Band.EU_865_868, "patch_90", 33.01, False),
        (Band.EU_865_868, "patch_120", 30.0, True),  # 1000 mW through at most 180 degrees
        (Band.EU_865_868, "patch_120", 30.01, False),
        (Band.EU_865_868, "dipole", 26.98, True),  # 500 mW through any beam
        (Band.EU_865_868, "dipole", 27.0, False),
        (Band.EU_915_921, "patch_90", 36.0, True),  # 36 dBm, the ceiling
        (Band.EU_915_921, "patch_90", 36.01, False),
        (Band.EU_915_921, "patch_120", 33.0, True),  # 2000 mW through at most 180 degrees
        (Band.EU_915_921, "patch_120", 33.02, False),
        (Band.EU_915_921, "dipole", 30.0, True),  # 1000 mW through any beam
        (Band.EU_915_921, "dipole", 30.01, False),
    ],
)
def test_the_etsi_ceilings_and_the_beam_width_coupling_at_their_printed_precision(
    band, pattern_name, erp_dbm, legal
):
    candidate = at_erp(band, erp_dbm, pattern_name)
    assert effective_radiated_power_dbm(candidate) == pytest.approx(erp_dbm, abs=1e-9)
    assert check_antenna(candidate).compliant is legal
    assert within_the_clauses(candidate) is legal


def test_an_antenna_can_meet_the_ceiling_and_be_refused_for_its_beam():
    """The reason the model carries the coupling at all."""
    wide = at_erp(Band.EU_865_868, 32.0, "patch_120")
    compliance = check_antenna(wide)
    assert compliance.value_dbm < compliance.limit.ceiling_dbm
    assert not compliance.compliant
    assert compliance.max_beamwidth_deg == 90.0
    assert compliance.beamwidth_deg == pytest.approx(120.0)
    assert len(compliance.violations) == 1
    assert "beam" in compliance.violations[0]
    narrow = at_erp(Band.EU_865_868, 32.0, "patch_90")
    assert check_antenna(narrow).compliant


def test_an_antenna_over_the_ceiling_with_a_wide_beam_is_charged_with_both():
    compliance = check_antenna(at_erp(Band.EU_865_868, 34.0, "dipole"))
    assert len(compliance.violations) == 2
    assert "ceiling" in compliance.violations[0]
    assert "beam" in compliance.violations[1]


# ------------------------------------------------- the table the module ships


def test_the_shipped_limits_are_the_transcribed_ones():
    assert set(REGULATORY_LIMITS) == set(Band)
    fcc = REGULATORY_LIMITS[Band.US_902_928]
    assert (fcc.region, fcc.quantity) == (Region.FCC, PowerQuantity.PEAK_CONDUCTED)
    assert 10 ** ((fcc.ceiling_dbm - 30.0) / 10) == FCC_CEILING_W
    assert fcc.gain_allowance_dbi == FCC_GAIN_DBI
    assert fcc.beamwidth_rules == ()
    assert "15.247(b)(2)" in fcc.source
    for band, (ceiling_dbm, steps) in ETSI_CLAUSES.items():
        limit = REGULATORY_LIMITS[band]
        assert (limit.region, limit.quantity) == (Region.ETSI, PowerQuantity.EFFECTIVE_RADIATED)
        assert limit.ceiling_dbm == ceiling_dbm
        assert limit.gain_allowance_dbi is None
        assert (
            tuple((rule.above_mw, rule.max_beamwidth_deg) for rule in limit.beamwidth_rules)
            == steps
        )
        assert "EN 302 208" in limit.source
        assert "4.3.4.3" in limit.source


def test_a_band_names_its_regulation():
    assert region_of(Band.US_902_928) is Region.FCC
    assert region_of(Band.EU_865_868) is Region.ETSI
    assert region_of(Band.EU_915_921) is Region.ETSI


def test_a_limit_names_its_source_and_lists_its_rules_in_rising_order():
    limit = REGULATORY_LIMITS[Band.EU_865_868]
    with pytest.raises(RfError, match="source"):
        dataclasses.replace(limit, source="  ")
    with pytest.raises(RfError, match="rising"):
        RegulatoryLimit(
            region=Region.ETSI,
            band=Band.EU_865_868,
            quantity=PowerQuantity.EFFECTIVE_RADIATED,
            ceiling_dbm=33.0,
            source="a test",
            beamwidth_rules=(BeamwidthRule(1000.0, 90.0), BeamwidthRule(500.0, 180.0)),
        )


# ------------------------------------------------- the two radiated powers


def test_the_gain_of_a_half_wave_dipole_is_what_the_integral_gives():
    """Directivity is 2 over the integral of cos(pi/2 cos t) ** 2 / sin t from 0 to pi."""
    steps = 200_000
    width = math.pi / steps
    integral = width * sum(
        math.cos(math.pi / 2 * math.cos((index + 0.5) * width)) ** 2
        / math.sin((index + 0.5) * width)
        for index in range(steps)
    )
    directivity = 2 / integral
    assert directivity == pytest.approx(1.64, abs=0.005)
    assert round(10 * math.log10(directivity), 2) == HALF_WAVE_DIPOLE_GAIN_DBI.value == 2.15
    assert HALF_WAVE_DIPOLE_GAIN_DBI in RF_CONSTANTS
    assert not HALF_WAVE_DIPOLE_GAIN_DBI.assumed


def test_radiated_power_is_the_power_supplied_to_the_antenna_times_its_gain():
    candidate = antenna(Band.EU_865_868, tx_power_dbm=30.0, peak_gain_dbi=8.0, cable_loss_db=1.2)
    assert eirp_dbm(candidate) == pytest.approx(36.8)
    assert effective_radiated_power_dbm(candidate) == pytest.approx(36.8 - 2.15)


@pytest.mark.parametrize("name", sorted(PATTERNS))
def test_a_patterns_beam_width_is_where_it_falls_to_half_power(name):
    pattern = PATTERNS[name]
    assert pattern.half_power_beamwidth_deg == pytest.approx(beamwidth_deg(pattern), abs=0.01)


def test_a_sharper_patch_has_a_narrower_beam():
    widths = [PatchPattern(exponent=n).half_power_beamwidth_deg for n in (0.5, 1.0, 2.0, 6.0)]
    assert widths == sorted(widths, reverse=True)
    assert PatchPattern(exponent=2.0).half_power_beamwidth_deg == pytest.approx(90.0)
    with pytest.raises(RfError, match="exponent"):
        _ = PatchPattern(exponent=0.0).half_power_beamwidth_deg


# ------------------------------------------------- headroom and the reader's setting


@pytest.mark.parametrize("band", sorted(Band, key=lambda member: member.value))
@pytest.mark.parametrize("name", sorted(PATTERNS))
@pytest.mark.parametrize("gain_dbi", [4.0, 8.0])
def test_the_most_power_a_reader_may_feed_an_antenna_is_exactly_the_limit(band, name, gain_dbi):
    base = antenna(
        band, tx_power_dbm=10.0, peak_gain_dbi=gain_dbi, cable_loss_db=1.2, pattern=PATTERNS[name]
    )
    most = max_tx_power_dbm(base)
    at_limit = check_antenna(dataclasses.replace(base, tx_power_dbm=most))
    assert at_limit.compliant
    assert at_limit.headroom_db == pytest.approx(0.0, abs=1e-9)
    over = check_antenna(dataclasses.replace(base, tx_power_dbm=most + 0.01))
    assert not over.compliant
    assert over.headroom_db == pytest.approx(-0.01, abs=1e-9)
    assert within_the_clauses(dataclasses.replace(base, tx_power_dbm=most - 0.01))
    assert not within_the_clauses(dataclasses.replace(base, tx_power_dbm=most + 0.01))


def test_headroom_is_how_far_under_its_limit_an_antenna_sits():
    compliance = check_antenna(antenna(Band.US_902_928, tx_power_dbm=27.0, peak_gain_dbi=8.0))
    assert compliance.allowed_dbm == 28.0
    assert compliance.value_dbm == 27.0
    assert compliance.headroom_db == 1.0
    assert compliance.max_beamwidth_deg is None


# ------------------------------------------------- a portal


def zone_of(*antennas: Antenna) -> ReadZone:
    return ReadZone(
        portal_id="dock3-portal-a",
        antennas=antennas,
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def test_a_portal_is_checked_antenna_by_antenna_in_its_own_order():
    legal = antenna(Band.US_902_928, tx_power_dbm=30.0, antenna_id="a1")
    hot = antenna(Band.US_902_928, tx_power_dbm=33.0, antenna_id="a2")
    verdicts = check_zone(zone_of(legal, hot))
    assert [verdict.antenna_id for verdict in verdicts] == ["a1", "a2"]
    assert [verdict.compliant for verdict in verdicts] == [True, False]


def test_a_portal_over_its_limit_is_refused_by_name_with_every_breach():
    hot = antenna(Band.US_902_928, tx_power_dbm=33.0, antenna_id="a1")
    wide = dataclasses.replace(at_erp(Band.EU_865_868, 34.0, "dipole"), antenna_id="a2")
    with pytest.raises(RegulatoryError) as raised:
        require_compliant(zone_of(hot, wide))
    message = str(raised.value)
    assert "dock3-portal-a" in message
    assert "'a1'" in message
    assert message.count("'a2'") == 2
    assert isinstance(raised.value, RfError)


def test_a_portal_inside_its_limits_is_not_refused():
    require_compliant(zone_of(antenna(Band.US_902_928, tx_power_dbm=30.0)))


def test_the_link_budget_still_computes_an_antenna_no_regulation_allows():
    """Compliance is a separate question from physics, and the module says so."""
    hot = zone_of(antenna(Band.US_902_928, tx_power_dbm=36.0, peak_gain_dbi=9.0))
    assert not check_zone(hot)[0].compliant
    pose = TagPose(
        position_m=Vec3(3.0, 0.0, 1.0), orientation=Orientation(azimuth_deg=0.0, elevation_deg=90.0)
    )
    model = read_probability(hot, TagModel(tag_type_id="inlay-a"), pose, pallet_speed_mps=1.5)
    assert model.p_read > 0.99
