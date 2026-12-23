"""Cross-reads over door spacings, aims, and poses Hypothesis picks.

test_cross_read.py holds each mitigation on one pair of doors chosen by hand.
These hold the same two results wherever the doors and the tag happen to be.
Each property names the observation that fails it, per doctrine D-12.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.sensors import (
    Antenna,
    DockScene,
    Material,
    Orientation,
    ReadZone,
    Shield,
    TagModel,
    TagPose,
    Vec3,
    portal_hearings,
    read_probability,
)

pytestmark = pytest.mark.property

#: Float noise allowed where two numbers are equal on paper.
SLACK = 1e-12

TAG = TagModel(tag_type_id="inlay-a")
PAIR = frozenset({"door-a", "door-b"})


def portal(portal_id: str, y_m: float, azimuth_deg: float, power_dbm: float) -> ReadZone:
    return ReadZone(
        portal_id=portal_id,
        antennas=(
            Antenna(
                antenna_id=f"{portal_id}-a1",
                position_m=Vec3(0.0, y_m, 1.5),
                boresight=Orientation(azimuth_deg=azimuth_deg),
                peak_gain_dbi=6.0,
                tx_power_dbm=power_dbm,
                cable_loss_db=1.0,
            ),
        ),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


@st.composite
def scenes(draw) -> DockScene:
    gap = draw(st.floats(min_value=2.0, max_value=12.0, allow_nan=False))
    aim = draw(st.floats(min_value=-80.0, max_value=80.0, allow_nan=False))
    power = draw(st.floats(min_value=15.0, max_value=30.0, allow_nan=False))
    return DockScene(zones=(portal("door-a", 0.0, 0.0, 30.0), portal("door-b", gap, aim, power)))


poses = st.builds(
    TagPose,
    position_m=st.builds(
        Vec3,
        x=st.floats(min_value=0.5, max_value=4.0, allow_nan=False),
        y=st.floats(min_value=-1.0, max_value=1.0, allow_nan=False),
        z=st.floats(min_value=0.3, max_value=2.5, allow_nan=False),
    ),
    orientation=st.builds(
        Orientation,
        azimuth_deg=st.floats(min_value=-180.0, max_value=180.0, allow_nan=False),
        elevation_deg=st.floats(min_value=-90.0, max_value=90.0, allow_nan=False),
    ),
)
speeds = st.floats(min_value=0.3, max_value=5.0, allow_nan=False)


def hear(scene: DockScene, pose: TagPose, speed: float) -> dict:
    hearings = portal_hearings(scene, TAG, pose, at_portal="door-a", pallet_speed_mps=speed)
    return {hearing.portal_id: hearing for hearing in hearings}


@given(scene=scenes(), pose=poses, speed=speeds)
def test_a_neighbor_never_changes_the_tags_own_portal(scene, pose, speed):
    """Failed by an own-portal pass that differs from the portal computed alone."""
    alone = read_probability(scene.zone("door-a"), TAG, pose, pallet_speed_mps=speed)
    assert hear(scene, pose, speed)["door-a"].model == alone


@given(
    scene=scenes(),
    pose=poses,
    speed=speeds,
    material=st.sampled_from(sorted(Material, key=lambda member: member.value)),
    layers=st.integers(min_value=1, max_value=4),
)
def test_a_shield_never_raises_the_cross_read(scene, pose, speed, material, layers):
    """Failed by a shielded neighbor that reads the tag more often than the bare one."""
    shielded = scene.with_shield(Shield(between=PAIR, material=material, layers=layers))
    before, after = hear(scene, pose, speed), hear(shielded, pose, speed)
    assert after["door-b"].p_read <= before["door-b"].p_read + SLACK
    assert after["door-a"].model == before["door-a"].model


@given(
    scene=scenes(),
    pose=poses,
    speed=speeds,
    share=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
)
def test_a_presence_gate_scales_the_cross_read_and_nothing_else(scene, pose, speed, share):
    """Failed by a gated cross-read that is not the share of the ungated one."""
    gated = scene.with_presence_gate("door-b", share)
    before, after = hear(scene, pose, speed), hear(gated, pose, speed)
    assert after["door-b"].p_read == pytest.approx(share * before["door-b"].p_read, abs=SLACK)
    assert after["door-b"].p_heard == before["door-b"].p_heard
    assert after["door-a"].p_read == before["door-a"].p_read


@given(
    scene=scenes(),
    pose=poses,
    speed=speeds,
    cut_db=st.floats(min_value=0.0, max_value=20.0, allow_nan=False),
)
def test_lower_power_never_raises_the_cross_read(scene, pose, speed, cut_db):
    """Failed by a neighbor that reads a foreign tag more often at less power."""
    power = scene.zone("door-b").antennas[0].tx_power_dbm
    quieter = scene.with_antenna("door-b", "door-b-a1", tx_power_dbm=power - cut_db)
    before, after = hear(scene, pose, speed), hear(quieter, pose, speed)
    assert after["door-b"].p_read <= before["door-b"].p_read + SLACK
    assert after["door-a"].model == before["door-a"].model
