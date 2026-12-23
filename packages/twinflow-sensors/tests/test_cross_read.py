"""Cross-reads between neighboring portals, and the part of S-IOT-07 this package holds.

S-IOT-07 of docs/design/iot-fleet.md places two portals with overlapping read
volumes. It asks that the geometry produce reads at the wrong portal, that
ground truth mark them, and that gating acceptance on a presence signal lower
the cross-read rate while the true read rate stays where it was. Those three
are held here. Of the scenario's other two clauses, deduplication on the wire
is not in this package yet, and test_diagnose.py holds the
physics-versus-device rule.

Every mitigation is checked the same way: the neighbor's chance of an accepted
read falls, and the tag's own portal reads it exactly as often as before.
"""

from __future__ import annotations

import dataclasses
import math

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    DockScene,
    Material,
    MissCause,
    Orientation,
    PortalHearing,
    ReadZone,
    RfError,
    Shield,
    TagModel,
    TagPose,
    Vec3,
    cross_read_candidates,
    draw_hearings,
    occlusion_loss_db,
    portal_hearings,
    read_probability,
)

TAG = TagModel(tag_type_id="inlay-a")
SPEED_MPS = 1.5

#: Two dock doors this far apart read each other's tags some of the time and
#: not all of it, so a mitigation has room to show in either direction.
GAP_M = 6.0


def portal(portal_id: str, y_m: float) -> ReadZone:
    antenna = Antenna(
        antenna_id=f"{portal_id}-a1",
        position_m=Vec3(0.0, y_m, 1.5),
        boresight=Orientation(azimuth_deg=0.0),
        peak_gain_dbi=6.0,
        tx_power_dbm=30.0,
        cable_loss_db=1.0,
    )
    return ReadZone(
        portal_id=portal_id,
        antennas=(antenna,),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def docks(gap_m: float = GAP_M) -> DockScene:
    return DockScene(zones=(portal("door-a", 0.0), portal("door-b", gap_m)))


def tag_at_door_a(tilt_deg: float = 90.0) -> TagPose:
    """A tag two meters in front of door A's antenna, its dipole across the dock."""
    return TagPose(
        position_m=Vec3(2.0, 0.0, 1.0),
        orientation=Orientation(azimuth_deg=90.0, elevation_deg=tilt_deg),
    )


def hear(scene: DockScene, pose: TagPose | None = None, **options) -> dict[str, PortalHearing]:
    hearings = portal_hearings(
        scene,
        TAG,
        pose or tag_at_door_a(),
        at_portal="door-a",
        pallet_speed_mps=SPEED_MPS,
        **options,
    )
    return {hearing.portal_id: hearing for hearing in hearings}


def streams(seed: int = 20260813) -> dict:
    return {
        portal_id: generator_for(f"sensor.rfid_read.{portal_id}.rounds", base_seed=seed)
        for portal_id in ("door-a", "door-b")
    }


# ------------------------------------------------- the geometry produces the cross-read


def test_ground_truth_marks_the_read_at_the_wrong_portal():
    hearings = portal_hearings(
        docks(), TAG, tag_at_door_a(), at_portal="door-a", pallet_speed_mps=SPEED_MPS
    )
    assert [hearing.portal_id for hearing in hearings] == ["door-a", "door-b"]
    assert [hearing.true_portal_id for hearing in hearings] == ["door-a", "door-a"]
    assert [hearing.is_cross_read for hearing in hearings] == [False, True]


def test_neighboring_doors_read_each_others_tags_and_distant_doors_do_not():
    assert hear(docks(3.5))["door-b"].p_read > 0.99
    assert 0.0 < hear(docks(GAP_M))["door-b"].p_read < 1.0
    assert hear(docks(25.0))["door-b"].p_read == 0.0
    assert hear(docks(25.0))["door-b"].model.miss_cause is MissCause.OUT_OF_RANGE


def test_the_cross_read_falls_as_the_doors_move_apart():
    chances = [hear(docks(gap))["door-b"].p_read for gap in (3.5, 4.5, 5.5, 6.5, 8.0, 12.0)]
    assert chances == sorted(chances, reverse=True)
    assert chances[0] > chances[-1]


def test_a_neighbor_does_not_change_what_the_tags_own_portal_reads():
    alone = read_probability(
        portal("door-a", 0.0), TAG, tag_at_door_a(45.0), pallet_speed_mps=SPEED_MPS
    )
    assert hear(docks(), tag_at_door_a(45.0))["door-a"].model == alone


def test_a_neighbor_has_the_tag_for_as_long_as_the_tag_stays_at_its_own_portal():
    """Door B's zone is five times deeper, and the tag is not passing through it."""
    deep = dataclasses.replace(portal("door-b", GAP_M), zone_length_m=6.0)
    hearings = hear(DockScene(zones=(portal("door-a", 0.0), deep)))
    own_dwell = 1.2 / SPEED_MPS
    assert hearings["door-a"].model.supply.dwell_s == pytest.approx(own_dwell)
    assert hearings["door-b"].model.supply.dwell_s == pytest.approx(own_dwell)
    assert hearings["door-b"].model.supply.available == 32


def test_a_busy_neighbor_hears_a_foreign_tag_less_often():
    quiet = hear(docks())["door-b"]
    busy = hear(docks(), tags_in_zone={"door-b": 40})["door-b"]
    assert busy.model.supply.singulated < quiet.model.supply.singulated
    assert busy.p_read < quiet.p_read
    assert (
        hear(docks(), tags_in_zone={"door-b": 40})["door-a"].model == hear(docks())["door-a"].model
    )


def test_candidates_are_the_neighbors_that_can_read_the_tag_most_likely_first():
    scene = DockScene(
        zones=(
            portal("door-a", 0.0),
            portal("door-b", GAP_M),
            portal("door-c", -3.5),
            portal("door-d", 40.0),
        )
    )
    candidates = cross_read_candidates(
        scene, TAG, tag_at_door_a(), at_portal="door-a", pallet_speed_mps=SPEED_MPS
    )
    assert [candidate.portal_id for candidate in candidates] == ["door-c", "door-b"]
    assert all(candidate.is_cross_read for candidate in candidates)
    assert candidates[0].p_read > candidates[1].p_read > 0.0


# ------------------------------------------------- the four mitigations

MITIGATIONS = {
    "lower_power": lambda scene: scene.with_antenna("door-b", "door-b-a1", tx_power_dbm=24.0),
    "reaim": lambda scene: scene.with_antenna(
        "door-b", "door-b-a1", boresight=Orientation(azimuth_deg=40.0)
    ),
    "shield": lambda scene: scene.with_shield(Shield(between=frozenset({"door-a", "door-b"}))),
    "presence_gate": lambda scene: scene.with_presence_gate("door-b", 0.25),
}


@pytest.mark.parametrize("name", sorted(MITIGATIONS))
def test_each_mitigation_lowers_the_cross_read_and_leaves_the_true_read_alone(name):
    before = hear(docks())
    after = hear(MITIGATIONS[name](docks()))
    assert after["door-b"].p_read < before["door-b"].p_read
    assert after["door-a"].model == before["door-a"].model
    assert after["door-a"].p_read == before["door-a"].p_read


def test_a_shield_takes_its_material_loss_from_both_links():
    scene = docks().with_shield(Shield(between=frozenset({"door-a", "door-b"})))
    assert scene.shield_loss_db("door-a", "door-b") == occlusion_loss_db(Material.METAL, 1)
    assert scene.shield_loss_db("door-b", "door-a") == occlusion_loss_db(Material.METAL, 1)
    padded = docks().with_antenna("door-b", "door-b-a1", cable_loss_db=1.0 + 20.0)
    assert hear(scene)["door-b"].model == hear(padded)["door-b"].model


def test_shields_between_the_same_doors_add_and_a_shield_elsewhere_does_nothing():
    pair = frozenset({"door-a", "door-b"})
    scene = DockScene(
        zones=(portal("door-a", 0.0), portal("door-b", 3.5), portal("door-c", -3.5)),
        shields=(Shield(between=pair, material=Material.CARDBOARD, layers=2),),
    )
    doubled = scene.with_shield(Shield(between=pair, material=Material.CARDBOARD, layers=2))
    assert doubled.shield_loss_db("door-a", "door-b") == 2 * scene.shield_loss_db(
        "door-a", "door-b"
    )
    assert scene.shield_loss_db("door-a", "door-c") == 0.0
    bare = dataclasses.replace(scene, shields=())
    assert hear(scene)["door-c"].model == hear(bare)["door-c"].model


def test_a_shield_does_not_stand_between_a_portal_and_its_own_tags():
    shielded = docks().with_shield(Shield(between=frozenset({"door-a", "door-b"}), layers=3))
    at_b = TagPose(
        position_m=Vec3(2.0, GAP_M, 1.0),
        orientation=Orientation(azimuth_deg=90.0, elevation_deg=90.0),
    )
    for scene in (docks(), shielded):
        hearings = portal_hearings(scene, TAG, at_b, at_portal="door-b", pallet_speed_mps=SPEED_MPS)
        own = {hearing.portal_id: hearing for hearing in hearings}["door-b"]
        assert own.model == read_probability(
            portal("door-b", GAP_M), TAG, at_b, pallet_speed_mps=SPEED_MPS
        )


def test_a_presence_gate_accepts_the_cross_read_only_while_it_is_open():
    before = hear(docks())["door-b"]
    gated = hear(docks().with_presence_gate("door-b", 0.25))["door-b"]
    assert gated.acceptance == 0.25
    assert gated.model == before.model
    assert gated.p_heard == before.p_heard
    assert gated.p_read == pytest.approx(0.25 * before.p_read)


def test_a_presence_gate_that_is_never_open_ends_the_cross_read():
    scene = docks(3.5).with_presence_gate("door-b", 0.0)
    assert hear(scene)["door-b"].p_heard > 0.99
    assert hear(scene)["door-b"].p_read == 0.0
    assert (
        cross_read_candidates(
            scene, TAG, tag_at_door_a(), at_portal="door-a", pallet_speed_mps=SPEED_MPS
        )
        == ()
    )


def test_a_presence_gate_costs_a_pallet_at_its_own_portal_nothing():
    """The pallet holds its own portal's presence signal on for the whole dwell."""
    gated = hear(docks().with_presence_gate("door-a", 0.1))["door-a"]
    assert gated.acceptance == 1.0
    assert gated.p_read == hear(docks())["door-a"].p_read


# ------------------------------------------------- sampled passes


def test_sampled_cross_reads_come_as_often_as_the_geometry_says():
    hearings = tuple(hear(docks()).values())
    chance = hearings[1].p_read
    rngs = streams()
    passes = 4000
    crossed = sum(draw_hearings(rngs, hearings)["door-b"] > 0 for _ in range(passes))
    spread = math.sqrt(chance * (1.0 - chance) / passes)
    assert abs(crossed / passes - chance) < 4 * spread


def test_a_gate_takes_reads_from_a_pass_and_moves_nothing_else_on_the_stream():
    open_scene = tuple(hear(docks()).values())
    gated_scene = tuple(hear(docks().with_presence_gate("door-b", 0.25)).values())
    open_rngs, gated_rngs = streams(), streams()
    kept = lost = 0
    for _ in range(2000):
        ungated = draw_hearings(open_rngs, open_scene)
        gated = draw_hearings(gated_rngs, gated_scene)
        assert gated["door-a"] == ungated["door-a"]
        assert gated["door-b"] in (0, ungated["door-b"])
        kept += gated["door-b"] > 0
        lost += ungated["door-b"] > 0 and gated["door-b"] == 0
    assert kept > 0
    assert lost > kept


def test_a_neighbors_draws_never_move_the_tags_own_portal():
    """One stream a portal: door A reads the same passes whatever door B is doing."""
    near = tuple(hear(docks(3.5)).values())
    far = tuple(hear(docks(25.0)).values())
    near_rngs, far_rngs = streams(), streams()
    for _ in range(200):
        assert draw_hearings(near_rngs, near)["door-a"] == draw_hearings(far_rngs, far)["door-a"]


def test_a_portal_with_no_generator_is_refused():
    hearings = tuple(hear(docks()).values())
    with pytest.raises(RfError, match="door-b"):
        draw_hearings({"door-a": streams()["door-a"]}, hearings)


# ------------------------------------------------- a dwell named outright


def test_a_named_dwell_replaces_the_zones_depth_over_the_speed():
    zone = portal("door-a", 0.0)
    pose = tag_at_door_a(45.0)
    default = read_probability(zone, TAG, pose, pallet_speed_mps=SPEED_MPS)
    named = read_probability(zone, TAG, pose, pallet_speed_mps=SPEED_MPS, dwell_s=1.2 / SPEED_MPS)
    assert named == default
    longer = read_probability(zone, TAG, pose, pallet_speed_mps=SPEED_MPS, dwell_s=4.0)
    assert longer.supply.available == 160


def test_a_dwell_of_nothing_reads_nothing_and_a_negative_dwell_is_refused():
    zone = portal("door-a", 0.0)
    none = read_probability(zone, TAG, tag_at_door_a(), pallet_speed_mps=SPEED_MPS, dwell_s=0.0)
    assert none.p_read == 0.0
    assert none.miss_cause is MissCause.SPEED
    with pytest.raises(RfError, match="dwell"):
        read_probability(zone, TAG, tag_at_door_a(), pallet_speed_mps=SPEED_MPS, dwell_s=-1.0)


# ------------------------------------------------- refusals


def test_a_scene_needs_portals_with_distinct_ids():
    with pytest.raises(RfError, match="no portal"):
        DockScene(zones=())
    with pytest.raises(RfError, match="twice"):
        DockScene(zones=(portal("door-a", 0.0), portal("door-a", 3.5)))


@pytest.mark.parametrize("between", [{"door-a"}, {"door-a", "door-b", "door-c"}])
def test_a_shield_stands_between_exactly_two_portals(between):
    with pytest.raises(RfError, match="two"):
        Shield(between=frozenset(between))


def test_a_shield_has_a_layer_and_names_portals_of_the_scene():
    with pytest.raises(RfError, match="layer"):
        Shield(between=frozenset({"door-a", "door-b"}), layers=0)
    with pytest.raises(RfError, match="door-z"):
        docks().with_shield(Shield(between=frozenset({"door-a", "door-z"})))


@pytest.mark.parametrize(
    ("portal_id", "share"), [("door-z", 0.5), ("door-b", -0.1), ("door-b", 1.5)]
)
def test_a_presence_gate_names_a_portal_of_the_scene_and_a_share_of_time(portal_id, share):
    with pytest.raises(RfError):
        docks().with_presence_gate(portal_id, share)


def test_a_change_to_an_antenna_names_one_the_portal_has():
    with pytest.raises(RfError, match="door-z"):
        docks().with_antenna("door-z", "door-z-a1", tx_power_dbm=20.0)
    with pytest.raises(RfError, match="no antenna"):
        docks().with_antenna("door-b", "door-b-a9", tx_power_dbm=20.0)
    with pytest.raises(RfError, match="door-z"):
        docks().with_zone(portal("door-z", 9.0))


def test_a_tag_is_at_a_portal_of_the_scene_and_the_pallet_moves():
    with pytest.raises(RfError, match="door-z"):
        portal_hearings(docks(), TAG, tag_at_door_a(), at_portal="door-z", pallet_speed_mps=1.0)
    with pytest.raises(RfError, match="speed"):
        portal_hearings(docks(), TAG, tag_at_door_a(), at_portal="door-a", pallet_speed_mps=0.0)
    with pytest.raises(RfError, match="door-z"):
        hear(docks(), tags_in_zone={"door-z": 4})
