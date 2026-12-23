"""INV-RF-1 to INV-RF-5 over portals and poses Hypothesis picks.

test_read_zone.py holds each invariant on one portal chosen by hand. These hold
them wherever the antenna, the tag, the zone, and the pass happen to be. Each
property names the observation that fails it, per doctrine D-12.
"""

from __future__ import annotations

import dataclasses

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.sensors import (
    Antenna,
    Material,
    MissCause,
    Orientation,
    PatchPattern,
    Polarization,
    Propagation,
    ReadZone,
    TagModel,
    TagPose,
    Vec3,
    link_terms,
    read_probability,
)

pytestmark = pytest.mark.property

#: Float noise allowed where two numbers are equal on paper.
SLACK = 1e-12

TAG = TagModel(tag_type_id="inlay-a")

coordinates = st.floats(min_value=-6.0, max_value=6.0, allow_nan=False)
heights = st.floats(min_value=0.2, max_value=4.0, allow_nan=False)
orientations = st.builds(
    Orientation,
    azimuth_deg=st.floats(min_value=-180.0, max_value=180.0, allow_nan=False),
    elevation_deg=st.floats(min_value=-90.0, max_value=90.0, allow_nan=False),
)
antennas = st.builds(
    Antenna,
    antenna_id=st.just("a1"),
    position_m=st.builds(Vec3, x=st.just(0.0), y=st.just(0.0), z=heights),
    boresight=orientations,
    peak_gain_dbi=st.floats(min_value=0.0, max_value=9.0, allow_nan=False),
    tx_power_dbm=st.floats(min_value=10.0, max_value=33.0, allow_nan=False),
    cable_loss_db=st.floats(min_value=0.0, max_value=3.0, allow_nan=False),
    pattern=st.builds(PatchPattern, exponent=st.floats(min_value=1.0, max_value=8.0)),
    polarization=st.sampled_from(list(Polarization)),
)
zones = st.builds(
    ReadZone,
    portal_id=st.just("dock-3"),
    antennas=antennas.map(lambda antenna: (antenna,)),
    zone_length_m=st.floats(min_value=0.2, max_value=4.0, allow_nan=False),
    inventory_round_rate_hz=st.floats(min_value=1.0, max_value=80.0, allow_nan=False),
    noise_floor_dbm=st.floats(min_value=-95.0, max_value=-40.0, allow_nan=False),
    dense_reader_mode=st.booleans(),
    propagation=st.builds(
        Propagation,
        path_loss_exponent=st.floats(min_value=1.6, max_value=3.5, allow_nan=False),
        k_factor_db=st.floats(min_value=-10.0, max_value=15.0, allow_nan=False),
    ),
)
poses = st.builds(
    TagPose,
    # Off the antenna's mast, so the path always has a length.
    position_m=st.builds(
        Vec3, x=st.floats(min_value=0.3, max_value=12.0, allow_nan=False), y=coordinates, z=heights
    ),
    orientation=orientations,
    occluding_material=st.sampled_from(list(Material)),
    depth_in_pallet=st.integers(min_value=0, max_value=4),
)
speeds = st.floats(min_value=0.05, max_value=8.0, allow_nan=False)
crowds = st.integers(min_value=1, max_value=120)
qs = st.integers(min_value=0, max_value=15)


@settings(max_examples=150, deadline=None)
@given(zone=zones, pose=poses, speed=speeds, tags=crowds, q=qs, stretch=st.floats(1.0, 4.0))
def test_prop_inv_rf_1_a_longer_dwell_never_lowers_a_probability(
    zone, pose, speed, tags, q, stretch
):
    """Fails on a p_read outside [0, 1], or on one that falls when the zone is lengthened."""
    short = read_probability(zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags, q=q)
    longer_zone = dataclasses.replace(zone, zone_length_m=zone.zone_length_m * stretch)
    long = read_probability(longer_zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags, q=q)

    assert 0.0 <= short.p_read <= 1.0
    assert 0.0 <= long.p_read <= 1.0
    assert all(0.0 <= chance <= 1.0 for chance in short.p_round)
    assert long.supply.dwell_s >= short.supply.dwell_s
    assert long.p_read >= short.p_read - SLACK


@settings(max_examples=150, deadline=None)
@given(zone=zones, pose=poses, speed=speeds, tags=crowds, q=qs, faster=st.floats(1.0, 6.0))
def test_prop_inv_rf_2_a_faster_pallet_never_reads_better(zone, pose, speed, tags, q, faster):
    """Fails on a p_read that rises when the same pallet passes the same zone faster."""
    slow = read_probability(zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags, q=q)
    fast = read_probability(
        zone, TAG, pose, pallet_speed_mps=speed * faster, tags_in_zone=tags, q=q
    )
    assert fast.supply.singulated <= slow.supply.singulated
    assert fast.p_read <= slow.p_read + SLACK


@settings(max_examples=150, deadline=None)
@given(zone=zones, pose=poses, farther=st.floats(min_value=1.01, max_value=5.0))
def test_prop_inv_rf_3_power_falls_along_any_ray_from_the_antenna(zone, pose, farther):
    """Fails on a tag that receives no less power after moving straight away from the antenna."""
    antenna = zone.antennas[0]
    span = pose.position_m - antenna.position_m
    moved = dataclasses.replace(
        pose,
        position_m=Vec3(
            antenna.position_m.x + span.x * farther,
            antenna.position_m.y + span.y * farther,
            antenna.position_m.z + span.z * farther,
        ),
    )
    near = link_terms(zone, antenna, TAG, pose)
    far = link_terms(zone, antenna, TAG, moved)

    # Along one ray the angles hold, so only the path term moves.
    assert far.reader_gain_dbi == pytest.approx(near.reader_gain_dbi, abs=1e-6)
    assert far.tag_gain_dbi == pytest.approx(near.tag_gain_dbi, abs=1e-6)
    assert far.tag_power_dbm < near.tag_power_dbm
    assert far.reader_power_dbm < near.reader_power_dbm


@settings(max_examples=150, deadline=None)
@given(zone=zones, pose=poses, speed=speeds, tags=crowds, q=qs, more=st.integers(1, 200))
def test_prop_inv_rf_4_more_tags_never_read_better_at_fixed_q(zone, pose, speed, tags, q, more):
    """Fails on a p_read that rises when tags are added to the zone and Q is held."""
    few = read_probability(zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags, q=q)
    many = read_probability(zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags + more, q=q)
    assert many.supply.available == few.supply.available
    assert many.supply.singulated <= few.supply.singulated
    assert many.p_read <= few.p_read + SLACK


@settings(max_examples=250, deadline=None)
@given(zone=zones, pose=poses, speed=speeds, tags=crowds, q=qs)
def test_prop_inv_rf_5_every_pass_carries_one_cause_and_it_is_the_first_failure(
    zone, pose, speed, tags, q
):
    """Fails on a cause that skips an earlier term that had already failed."""
    model = read_probability(zone, TAG, pose, pallet_speed_mps=speed, tags_in_zone=tags, q=q)
    antenna = zone.antennas[0]
    cause = model.miss_cause
    assert isinstance(cause, MissCause)

    def closes(**without: bool) -> bool:
        return link_terms(zone, antenna, TAG, pose, **without).closes

    if model.supply.available == 0:
        assert cause is MissCause.SPEED
        return
    if model.supply.singulated == 0:
        assert cause is MissCause.COLLISION
        return
    if closes():
        thinned = model.supply.singulated < model.supply.available
        assert cause is (MissCause.COLLISION if thinned else MissCause.SPEED)
        return

    # The link is open. Each cause means every earlier family of loss was survivable.
    in_range = closes(aligned=True, unoccluded=True, quiet=True)
    oriented = closes(unoccluded=True, quiet=True)
    clear = closes(quiet=True)
    expected = (
        MissCause.OUT_OF_RANGE
        if not in_range
        else MissCause.ORIENTATION_NULL
        if not oriented
        else MissCause.OCCLUSION
        if not clear
        else MissCause.INTERFERENCE
    )
    assert cause is expected
    if cause is MissCause.INTERFERENCE:
        assert zone.noise_floor_dbm > -90.0
    if cause is MissCause.OCCLUSION:
        assert pose.occluding_material is not Material.NONE
        assert pose.depth_in_pallet > 0
