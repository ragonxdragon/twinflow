"""A portal's read zone: geometry into a budget, rounds into a chance, a miss into a cause.

One portal runs through this file: a circularly polarized patch at the side of
a dock door, 1.5 m up, looking across the lane, and an upright tag passing in
front of it. Each test moves one thing and names what must follow. The
invariants are INV-RF-1, INV-RF-2, INV-RF-4, INV-RF-5, and INV-RF-7 from
docs/design/iot-fleet.md 7.4.
"""

from __future__ import annotations

import dataclasses
import math

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    Antenna,
    Band,
    DipolePattern,
    Material,
    MissCause,
    Orientation,
    PatchPattern,
    Polarization,
    Propagation,
    ReadZone,
    RfError,
    TagModel,
    TagPose,
    Vec3,
    circular_to_linear_loss_db,
    draw_passes,
    draw_reads,
    free_space_path_loss_db,
    link_terms,
    read_probability,
    round_supply,
    singulation_probability,
)

HEIGHT_M = 1.5
TAG = TagModel(tag_type_id="inlay-a")
UPRIGHT = Orientation(azimuth_deg=0.0, elevation_deg=90.0)
END_ON = Orientation(azimuth_deg=0.0, elevation_deg=0.0)

ANTENNA = Antenna(
    antenna_id="a1",
    position_m=Vec3(0.0, 0.0, HEIGHT_M),
    boresight=Orientation(azimuth_deg=0.0),
    peak_gain_dbi=6.0,
    tx_power_dbm=30.0,
    cable_loss_db=1.0,
)
ZONE = ReadZone(
    portal_id="dock-3",
    antennas=(ANTENNA,),
    zone_length_m=1.2,
    inventory_round_rate_hz=20.0,
)


def pose(distance_m: float = 2.0, **changes: object) -> TagPose:
    base = TagPose(position_m=Vec3(distance_m, 0.0, HEIGHT_M), orientation=UPRIGHT)
    return dataclasses.replace(base, **changes)


def zone(**changes: object) -> ReadZone:
    return dataclasses.replace(ZONE, **changes)


def antenna(**changes: object) -> Antenna:
    return dataclasses.replace(ANTENNA, **changes)


# ------------------------------------------------------------------- geometry


def test_an_orientation_is_a_unit_direction():
    assert Orientation(0.0).unit() == Vec3(1.0, 0.0, 0.0)
    north = Orientation(90.0).unit()
    assert (north.x, north.y, north.z) == pytest.approx((0.0, 1.0, 0.0), abs=1e-12)
    up = Orientation(0.0, 90.0).unit()
    assert (up.x, up.y, up.z) == pytest.approx((0.0, 0.0, 1.0), abs=1e-12)
    assert Orientation(37.0, -12.0).unit().norm == pytest.approx(1.0, abs=1e-12)


def test_a_vector_of_no_length_has_no_direction():
    with pytest.raises(RfError, match="needs a length"):
        Vec3(0.0, 0.0, 0.0).unit()


def test_the_budget_of_the_plain_case_is_readable_by_hand():
    terms = link_terms(ZONE, ANTENNA, TAG, pose(2.0))
    assert terms.reader_gain_dbi == pytest.approx(6.0)
    assert terms.tag_gain_dbi == pytest.approx(2.0)
    assert terms.path_loss_db == pytest.approx(free_space_path_loss_db(2.0, 915.0e6))
    assert terms.polarization_loss_db == pytest.approx(circular_to_linear_loss_db())
    assert terms.occlusion_loss_db == 0.0
    assert terms.reader_sensitivity_dbm == pytest.approx(-80.0)
    assert terms.closes


def test_a_tag_off_boresight_gets_less_of_the_patch():
    on_axis = link_terms(ZONE, ANTENNA, TAG, pose(2.0))
    off_axis = link_terms(ZONE, ANTENNA, TAG, pose(position_m=Vec3(2.0, 2.0, HEIGHT_M)))
    # Forty-five degrees off a cosine-squared patch is half the power.
    assert off_axis.reader_gain_dbi == pytest.approx(6.0 + 10 * math.log10(0.5), abs=1e-9)
    assert off_axis.reader_gain_dbi < on_axis.reader_gain_dbi
    behind = link_terms(ZONE, ANTENNA, TAG, pose(position_m=Vec3(-2.0, 0.0, HEIGHT_M)))
    assert behind.reader_gain_dbi == pytest.approx(6.0 - 30.0)


def test_a_dipole_reader_antenna_is_dark_along_its_own_axis():
    rod = antenna(pattern=DipolePattern(), boresight=Orientation(0.0, 90.0))
    broadside = link_terms(zone(antennas=(rod,)), rod, TAG, pose(2.0))
    overhead = link_terms(
        zone(antennas=(rod,)), rod, TAG, pose(position_m=Vec3(0.0, 0.0, HEIGHT_M + 2.0))
    )
    assert broadside.reader_gain_dbi == pytest.approx(6.0)
    assert overhead.reader_gain_dbi == pytest.approx(6.0 - 30.0)


def test_a_tag_pointing_at_the_antenna_sits_in_its_own_null():
    upright = link_terms(ZONE, ANTENNA, TAG, pose(2.0))
    end_on = link_terms(ZONE, ANTENNA, TAG, pose(2.0, orientation=END_ON))
    assert end_on.tag_gain_dbi == pytest.approx(upright.tag_gain_dbi - 30.0)


def test_circular_polarization_costs_the_same_at_every_tag_rotation():
    """The reason portals use circular antennas: a tag may arrive at any roll."""
    across_lane = [Orientation(90.0, roll) for roll in range(0, 181, 15)]
    losses = {
        round(link_terms(ZONE, ANTENNA, TAG, pose(2.0, orientation=o)).polarization_loss_db, 9)
        for o in across_lane
    }
    assert losses == {round(circular_to_linear_loss_db(), 9)}


def test_linear_polarization_is_free_when_matched_and_dark_when_crossed():
    vertical = antenna(polarization=Polarization.LINEAR_V)
    horizontal = antenna(polarization=Polarization.LINEAR_H)
    lying_across = Orientation(azimuth_deg=90.0)

    def loss(reader: Antenna, orientation: Orientation) -> float:
        return link_terms(
            zone(antennas=(reader,)), reader, TAG, pose(2.0, orientation=orientation)
        ).polarization_loss_db

    assert loss(vertical, UPRIGHT) == pytest.approx(0.0, abs=1e-9)
    assert loss(horizontal, lying_across) == pytest.approx(0.0, abs=1e-9)
    assert loss(vertical, lying_across) == 30.0
    assert loss(horizontal, UPRIGHT) == 30.0
    assert loss(vertical, Orientation(90.0, 45.0)) == pytest.approx(3.0103, abs=1e-4)


def test_a_linear_antenna_looking_straight_down_still_has_a_field_direction():
    overhead = antenna(
        position_m=Vec3(2.0, 0.0, 4.0),
        boresight=Orientation(0.0, -90.0),
        polarization=Polarization.LINEAR_H,
    )
    lying_along_x = Orientation(azimuth_deg=0.0)
    terms = link_terms(
        zone(antennas=(overhead,)), overhead, TAG, pose(2.0, orientation=lying_along_x)
    )
    assert terms.polarization_loss_db == pytest.approx(0.0, abs=1e-9)


def test_inv_rf_7_every_layer_of_product_in_the_way_costs_reads():
    far = 9.0
    for material in (Material.CARDBOARD, Material.LIQUID, Material.METAL):
        chances = [
            read_probability(
                ZONE,
                TAG,
                pose(far, occluding_material=material, depth_in_pallet=depth),
                pallet_speed_mps=2.0,
            ).p_read
            for depth in range(6)
        ]
        assert all(
            deeper <= shallower for shallower, deeper in zip(chances, chances[1:], strict=False)
        )
        assert chances[-1] < chances[0]

    by_material = [
        read_probability(
            ZONE,
            TAG,
            pose(far, occluding_material=material, depth_in_pallet=1),
            pallet_speed_mps=2.0,
        ).p_read
        for material in Material
    ]
    assert by_material == sorted(by_material, reverse=True)


def test_a_noisier_reader_needs_more_signal_back():
    quiet = link_terms(ZONE, ANTENNA, TAG, pose(2.0))
    noisy = link_terms(zone(noise_floor_dbm=-60.0), ANTENNA, TAG, pose(2.0))
    assert noisy.reader_sensitivity_dbm == pytest.approx(quiet.reader_sensitivity_dbm + 30.0)
    assert noisy.reverse_margin_db == pytest.approx(quiet.reverse_margin_db - 30.0)
    assert noisy.forward_margin_db == quiet.forward_margin_db


def test_a_rack_aisle_loses_more_than_free_space_at_the_same_distance():
    aisle = zone(propagation=Propagation(path_loss_exponent=3.0))
    assert (
        link_terms(aisle, ANTENNA, TAG, pose(5.0)).path_loss_db
        > link_terms(ZONE, ANTENNA, TAG, pose(5.0)).path_loss_db
    )


def test_each_band_is_computed_at_its_own_carrier():
    european = antenna(band=Band.EU_865_868)
    terms = link_terms(zone(antennas=(european,)), european, TAG, pose(2.0))
    assert terms.path_loss_db == pytest.approx(free_space_path_loss_db(2.0, 866.5e6))


# ---------------------------------------------------------------------- rounds


def test_dwell_is_the_zone_length_over_the_speed():
    supply = round_supply(ZONE, pallet_speed_mps=0.4)
    assert supply.dwell_s == pytest.approx(3.0)
    assert supply.available == 60
    assert supply.singulated == 60


def test_a_whole_number_of_rounds_is_not_lost_to_rounding():
    """1.2 m at 0.4 m/s and 10 rounds a second is thirty rounds, not twenty-nine."""
    for speed, rate, expected in [(0.4, 10.0, 30), (0.3, 10.0, 40), (0.1, 7.0, 84)]:
        supply = round_supply(zone(inventory_round_rate_hz=rate), pallet_speed_mps=speed)
        assert supply.available == expected


def test_dense_reader_mode_costs_rounds():
    plain = round_supply(ZONE, pallet_speed_mps=0.4)
    dense = round_supply(zone(dense_reader_mode=True), pallet_speed_mps=0.4)
    assert dense.available == plain.available // 2


def test_a_lone_tag_is_always_heard_and_a_crowd_in_one_slot_never_is():
    assert singulation_probability(1, 0) == 1.0
    assert singulation_probability(1, 4) == 1.0
    assert singulation_probability(2, 0) == 0.0
    assert singulation_probability(2, 4) == pytest.approx(15 / 16)
    assert singulation_probability(40, 4) == pytest.approx((15 / 16) ** 39)


def test_a_frame_the_size_of_the_crowd_hears_about_one_tag_in_e():
    """Slotted ALOHA at its best: the frame matches the tag count."""
    for q in (6, 8, 10):
        assert singulation_probability(1 << q, q) == pytest.approx(1 / math.e, abs=0.005)


def test_inv_rf_4_more_tags_in_the_zone_never_read_better_at_fixed_q():
    crowds = [1, 2, 5, 10, 20, 40, 80, 160]
    passes = [
        read_probability(ZONE, TAG, pose(8.0), pallet_speed_mps=1.0, tags_in_zone=tags)
        for tags in crowds
    ]
    singulated = [each.supply.singulated for each in passes]
    assert singulated == sorted(singulated, reverse=True)
    assert all(each.supply.available == passes[0].supply.available for each in passes)
    chances = [each.p_read for each in passes]
    assert all(more <= fewer for fewer, more in zip(chances, chances[1:], strict=False))
    assert chances[-1] < chances[0]


def test_a_wider_frame_gives_a_crowd_more_of_its_rounds_back():
    crowded_narrow = round_supply(ZONE, pallet_speed_mps=0.4, tags_in_zone=40, q=4)
    crowded_wide = round_supply(ZONE, pallet_speed_mps=0.4, tags_in_zone=40, q=8)
    assert crowded_wide.singulated > crowded_narrow.singulated


@pytest.mark.parametrize(
    "call",
    [
        lambda: round_supply(ZONE, pallet_speed_mps=0.0),
        lambda: round_supply(ZONE, pallet_speed_mps=1.0, tags_in_zone=0),
        lambda: round_supply(ZONE, pallet_speed_mps=1.0, q=16),
        lambda: round_supply(ZONE, pallet_speed_mps=1.0, q=-1),
    ],
)
def test_a_pass_that_cannot_happen_is_refused(call):
    with pytest.raises(RfError):
        call()


# ------------------------------------------------------------ read probability


def test_inv_rf_1_read_probability_is_a_probability_and_grows_with_dwell():
    lengths = [0.1 * step for step in range(1, 40)]
    chances = [
        read_probability(zone(zone_length_m=length), TAG, pose(8.0), pallet_speed_mps=2.0).p_read
        for length in lengths
    ]
    assert all(0.0 <= chance <= 1.0 for chance in chances)
    assert all(longer >= shorter for shorter, longer in zip(chances, chances[1:], strict=False))
    assert chances[-1] > chances[0]


def test_inv_rf_2_a_faster_pallet_never_reads_better():
    speeds = [0.2 * step for step in range(1, 60)]
    chances = [
        read_probability(ZONE, TAG, pose(8.0), pallet_speed_mps=speed).p_read for speed in speeds
    ]
    assert all(faster <= slower for slower, faster in zip(chances, chances[1:], strict=False))
    assert chances[-1] < chances[0]


def test_the_pass_probability_is_the_design_formula():
    model = read_probability(ZONE, TAG, pose(8.0), pallet_speed_mps=2.0)
    assert model.supply.singulated == 12
    assert model.antenna_rounds == (12,)
    assert 0.0 < model.p_round[0] < 1.0
    assert model.p_read == pytest.approx(1 - (1 - model.p_round[0]) ** 12)


def test_a_second_antenna_shares_the_rounds_and_covers_the_first_ones_null():
    """An end-on tag is in the side antenna's null and broadside to one overhead."""
    overhead = antenna(
        antenna_id="a2", position_m=Vec3(2.0, 0.0, 3.5), boresight=Orientation(0.0, -90.0)
    )
    tag_pose = pose(2.0, orientation=END_ON)

    one = read_probability(ZONE, TAG, tag_pose, pallet_speed_mps=4.0)
    two = read_probability(zone(antennas=(ANTENNA, overhead)), TAG, tag_pose, pallet_speed_mps=4.0)

    assert one.antenna_rounds == (6,)
    assert two.antenna_rounds == (3, 3)
    assert two.p_round[1] > two.p_round[0]
    assert two.p_read > one.p_read
    assert two.p_read == pytest.approx(1 - (1 - two.p_round[0]) ** 3 * (1 - two.p_round[1]) ** 3)


def test_an_odd_round_goes_to_the_antenna_listed_first():
    twin = antenna(antenna_id="a2")
    model = read_probability(
        zone(antennas=(ANTENNA, twin), zone_length_m=1.0, inventory_round_rate_hz=7.0),
        TAG,
        pose(2.0),
        pallet_speed_mps=1.0,
    )
    assert model.supply.singulated == 7
    assert model.antenna_rounds == (4, 3)


# ------------------------------------------------------------------ miss cause


def test_inv_rf_5_a_pass_too_fast_for_one_round_is_charged_to_speed():
    model = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=30.0)
    assert model.supply.available == 0
    assert model.p_read == 0.0
    assert model.miss_cause is MissCause.SPEED


def test_inv_rf_5_rounds_all_lost_to_other_tags_are_charged_to_collision():
    model = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=2.0, tags_in_zone=200, q=2)
    assert model.supply.available == 12
    assert model.supply.singulated == 0
    assert model.p_read == 0.0
    assert model.miss_cause is MissCause.COLLISION


def test_inv_rf_5_a_tag_past_the_reach_of_the_antenna_is_out_of_range():
    model = read_probability(ZONE, TAG, pose(40.0), pallet_speed_mps=1.0)
    assert model.miss_cause is MissCause.OUT_OF_RANGE


def test_inv_rf_5_a_tag_in_reach_but_end_on_is_an_orientation_null():
    model = read_probability(ZONE, TAG, pose(4.0, orientation=END_ON), pallet_speed_mps=1.0)
    assert link_terms(ZONE, ANTENNA, TAG, pose(4.0)).closes
    assert model.miss_cause is MissCause.ORIENTATION_NULL


def test_inv_rf_5_a_tag_behind_metal_is_occlusion():
    behind_metal = pose(4.0, occluding_material=Material.METAL, depth_in_pallet=1)
    model = read_probability(ZONE, TAG, behind_metal, pallet_speed_mps=1.0)
    assert model.miss_cause is MissCause.OCCLUSION


def test_inv_rf_5_a_link_only_the_noise_floor_breaks_is_interference():
    beside_a_drive = zone(noise_floor_dbm=-45.0)
    model = read_probability(beside_a_drive, TAG, pose(4.0), pallet_speed_mps=1.0)
    assert link_terms(ZONE, ANTENNA, TAG, pose(4.0)).closes
    assert not link_terms(beside_a_drive, ANTENNA, TAG, pose(4.0)).closes
    assert model.miss_cause is MissCause.INTERFERENCE


def test_inv_rf_5_the_first_term_that_fails_takes_the_miss():
    """Out of range, end-on, behind metal, and beside a drive: range is what failed first."""
    everything = pose(
        40.0, orientation=END_ON, occluding_material=Material.METAL, depth_in_pallet=3
    )
    model = read_probability(zone(noise_floor_dbm=-45.0), TAG, everything, pallet_speed_mps=1.0)
    assert model.miss_cause is MissCause.OUT_OF_RANGE

    in_range = dataclasses.replace(everything, position_m=Vec3(4.0, 0.0, HEIGHT_M))
    model = read_probability(zone(noise_floor_dbm=-45.0), TAG, in_range, pallet_speed_mps=1.0)
    assert model.miss_cause is MissCause.ORIENTATION_NULL


def test_inv_rf_5_a_closed_link_that_still_misses_ran_out_of_rounds():
    alone = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=2.0)
    assert alone.miss_cause is MissCause.SPEED

    crowded = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=2.0, tags_in_zone=10)
    assert crowded.supply.singulated < crowded.supply.available
    assert crowded.miss_cause is MissCause.COLLISION


# ----------------------------------------------------------------------- draws


def test_the_same_stream_draws_the_same_reads():
    model = read_probability(ZONE, TAG, pose(8.0), pallet_speed_mps=1.0)
    first = [
        draw_reads(generator_for("sensor.rfid_read.dock-3.rounds", base_seed=7), model)
        for _ in range(3)
    ]
    assert len(set(first)) == 1
    other = draw_reads(generator_for("sensor.rfid_read.dock-4.rounds", base_seed=7), model)
    assert 0 <= other <= model.supply.singulated


def test_drawn_passes_are_read_as_often_as_the_probability_says():
    model = read_probability(ZONE, TAG, pose(14.0), pallet_speed_mps=6.0)
    assert 0.05 < model.p_read < 0.95
    rng = generator_for("sensor.rfid_read.dock-3.rounds", base_seed=20260813)
    passes = 20_000
    read = sum(draw_reads(rng, model) > 0 for _ in range(passes))
    sigma = math.sqrt(model.p_read * (1 - model.p_read) / passes)
    assert abs(read / passes - model.p_read) <= 4 * sigma


def test_many_passes_drawn_at_once_read_as_often_as_the_probability_says():
    model = read_probability(ZONE, TAG, pose(14.0), pallet_speed_mps=6.0)
    rng = generator_for("sensor.rfid_read.dock-3.rounds", base_seed=20260813)
    passes = 50_000
    rounds_read = draw_passes(rng, model, passes)
    assert len(rounds_read) == passes
    assert int(rounds_read.max()) <= model.supply.singulated
    read = int((rounds_read > 0).sum())
    sigma = math.sqrt(model.p_read * (1 - model.p_read) / passes)
    assert abs(read / passes - model.p_read) <= 4 * sigma


def test_many_passes_add_up_the_rounds_of_every_antenna():
    twin = antenna(antenna_id="a2")
    model = read_probability(zone(antennas=(ANTENNA, twin)), TAG, pose(2.0), pallet_speed_mps=4.0)
    assert model.antenna_rounds == (3, 3)
    rounds_read = draw_passes(
        generator_for("sensor.rfid_read.dock-3.rounds", base_seed=3), model, 500
    )
    # At two meters nearly every round reads, whichever antenna it was given to.
    assert int(rounds_read.min()) >= 4
    assert int(rounds_read.max()) == 6


def test_a_count_of_passes_below_one_is_refused():
    model = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=1.0)
    with pytest.raises(RfError, match="at least one"):
        draw_passes(generator_for("sensor.rfid_read.dock-3.rounds", base_seed=1), model, 0)


def test_a_pass_with_no_round_draws_no_read():
    model = read_probability(ZONE, TAG, pose(2.0), pallet_speed_mps=30.0)
    assert draw_reads(generator_for("sensor.rfid_read.dock-3.rounds", base_seed=1), model) == 0


def test_the_readme_example_says_what_the_readme_says():
    """README.md shows this portal and this tag, and states both lines asserted here."""
    far_and_upright = pose(14.0)
    fast = read_probability(ZONE, TAG, far_and_upright, pallet_speed_mps=6.0)
    slow = read_probability(ZONE, TAG, far_and_upright, pallet_speed_mps=1.5)
    assert slow.p_read > fast.p_read
    assert fast.miss_cause is MissCause.OUT_OF_RANGE


# ------------------------------------------------------------------ refusals


@pytest.mark.parametrize(
    "build",
    [
        lambda: zone(antennas=()),
        lambda: zone(antennas=(ANTENNA, ANTENNA)),
        lambda: zone(zone_length_m=0.0),
        lambda: zone(inventory_round_rate_hz=0.0),
        lambda: antenna(antenna_id=""),
        lambda: antenna(cable_loss_db=-1.0),
        lambda: TagModel(tag_type_id="hot", sensitivity_dbm=0.0),
        lambda: TagModel(tag_type_id="amp", backscatter_loss_db=-1.0),
        lambda: pose(2.0, depth_in_pallet=-1),
    ],
)
def test_an_object_that_cannot_exist_is_refused(build):
    with pytest.raises(RfError):
        build()


def test_a_tag_on_the_antenna_has_no_path_to_compute():
    with pytest.raises(RfError, match="no length"):
        link_terms(ZONE, ANTENNA, TAG, pose(position_m=ANTENNA.position_m))


def test_a_patch_pattern_carries_its_exponent():
    narrow = antenna(pattern=PatchPattern(exponent=8.0))
    off_axis = pose(position_m=Vec3(2.0, 1.0, HEIGHT_M))
    assert (
        link_terms(zone(antennas=(narrow,)), narrow, TAG, off_axis).reader_gain_dbi
        < link_terms(ZONE, ANTENNA, TAG, off_axis).reader_gain_dbi
    )
