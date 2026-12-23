"""The rule that puts a fallen read rate down to physics or to the device.

Section 5.25 of docs/design/iot-fleet.md gives a table of seven signals and
asks for a documented decision rule over them. This file holds the rule to its
own documentation: the column each signal matches, the order the list is read
in, and the numbers `evidence` reduces two windows to.

The model-backed cases at the end build the two windows from the RF model. A
knocked antenna and a reflecting connector lose the same tags, and the rule
tells them apart by the one reading that differs. Scenario S-IOT-07 asks that
a cross-read pattern is put down to physics, and its part is here too.

How often the rule is right over many injected faults is measured by
`tools/measure_rf_diagnosis.py` and held in tests/test_rf_diagnosis.py.
"""

from __future__ import annotations

import dataclasses
import math

import pytest

from twinflow.sensors import (
    DIAGNOSIS_CONSTANTS,
    Antenna,
    BandCount,
    Cause,
    Diagnosis,
    DockScene,
    Orientation,
    PortalEvidence,
    PortalWindow,
    ReadZone,
    RfError,
    Signal,
    TagModel,
    TagPose,
    Vec3,
    Vote,
    correlation,
    diagnose,
    evidence,
    link_terms,
    majority,
    mismatch_loss_db,
    portal_hearings,
    reflection_from_vswr,
    votes,
    vswr_from_reflection,
)

#: Evidence in which every signal matches the physics column of the table.
ALL_PHYSICS = PortalEvidence(
    orientation_spread=0.4,
    rssi_shift_db=-3.0,
    port_share_shift=0.3,
    vswr_rise=0.0,
    load_correlation=0.9,
    temperature_rise_c=0.0,
    reboot_rise=0,
    neighbor_rate_rise=0.05,
)

#: Evidence in which every signal matches the device column.
ALL_DEVICE = PortalEvidence(
    orientation_spread=0.02,
    rssi_shift_db=0.1,
    port_share_shift=0.01,
    vswr_rise=0.6,
    load_correlation=0.05,
    temperature_rise_c=20.0,
    reboot_rise=4,
    neighbor_rate_rise=0.0,
)


def changed(base: PortalEvidence, **fields) -> PortalEvidence:
    return dataclasses.replace(base, **fields)


def column(observed: PortalEvidence, signal: Signal) -> Cause | None:
    return {vote.signal: vote.cause for vote in votes(observed)}[signal]


# -------------------------------------------------------------- the table's columns


def test_every_signal_of_a_physics_problem_matches_the_physics_column():
    assert [vote.signal for vote in votes(ALL_PHYSICS)] == list(Signal)
    assert {vote.cause for vote in votes(ALL_PHYSICS)} == {Cause.PHYSICS}


def test_every_signal_of_a_device_problem_matches_the_device_column_but_the_neighbors():
    cast = {vote.signal: vote.cause for vote in votes(ALL_DEVICE)}
    assert cast[Signal.NEIGHBORS] is None
    others = {cause for signal, cause in cast.items() if signal is not Signal.NEIGHBORS}
    assert others == {Cause.DEVICE}


@pytest.mark.parametrize(
    ("field", "signal", "below", "at", "met_means"),
    [
        ("orientation_spread", Signal.ORIENTATION, 0.149, 0.15, Cause.PHYSICS),
        ("rssi_shift_db", Signal.RSSI, 0.99, 1.0, Cause.PHYSICS),
        ("port_share_shift", Signal.PORT_SHARE, 0.099, 0.10, Cause.PHYSICS),
        ("vswr_rise", Signal.VSWR, 0.149, 0.15, Cause.DEVICE),
        ("load_correlation", Signal.LOAD, 0.49, 0.5, Cause.PHYSICS),
    ],
)
def test_a_signal_changes_column_at_its_threshold(field, signal, below, at, met_means):
    other = Cause.DEVICE if met_means is Cause.PHYSICS else Cause.PHYSICS
    assert column(PortalEvidence(**{field: below}), signal) is other
    assert column(PortalEvidence(**{field: at}), signal) is met_means


def test_an_rssi_shift_counts_either_way_and_so_does_a_correlation():
    assert column(PortalEvidence(rssi_shift_db=2.0), Signal.RSSI) is Cause.PHYSICS
    assert column(PortalEvidence(rssi_shift_db=-2.0), Signal.RSSI) is Cause.PHYSICS
    assert column(PortalEvidence(load_correlation=-0.8), Signal.LOAD) is Cause.PHYSICS


def test_a_hot_reader_or_a_rebooting_one_is_elevated_and_either_reading_is_enough():
    assert column(PortalEvidence(temperature_rise_c=10.0), Signal.READER_HEALTH) is Cause.DEVICE
    assert column(PortalEvidence(reboot_rise=1), Signal.READER_HEALTH) is Cause.DEVICE
    assert column(PortalEvidence(temperature_rise_c=9.9), Signal.READER_HEALTH) is Cause.PHYSICS
    assert (
        column(PortalEvidence(temperature_rise_c=2.0, reboot_rise=0), Signal.READER_HEALTH)
        is Cause.PHYSICS
    )
    assert (
        column(PortalEvidence(temperature_rise_c=2.0, reboot_rise=2), Signal.READER_HEALTH)
        is Cause.DEVICE
    )


def test_a_neighbor_that_rose_is_physics_and_one_that_did_not_matches_both_columns():
    assert column(PortalEvidence(neighbor_rate_rise=0.02), Signal.NEIGHBORS) is Cause.PHYSICS
    assert column(PortalEvidence(neighbor_rate_rise=0.019), Signal.NEIGHBORS) is None
    assert column(PortalEvidence(neighbor_rate_rise=-0.2), Signal.NEIGHBORS) is None


def test_a_signal_nobody_observed_has_no_column():
    assert {vote.cause for vote in votes(PortalEvidence())} == {None}


# --------------------------------------------------------------------- the list


def test_physics_versus_device():
    """The two clean cases of the table, each put down to its own cause."""
    assert diagnose(ALL_PHYSICS).cause is Cause.PHYSICS
    assert diagnose(ALL_DEVICE).cause is Cause.DEVICE


def test_a_rising_vswr_is_a_device_problem_whatever_the_link_says():
    verdict = diagnose(changed(ALL_PHYSICS, vswr_rise=0.4))
    assert verdict.cause is Cause.DEVICE
    assert verdict.decided_by == (Signal.VSWR,)
    assert verdict.majority is Cause.PHYSICS


def test_an_unhealthy_reader_is_a_device_problem_whatever_the_link_says():
    for health in ({"temperature_rise_c": 25.0}, {"reboot_rise": 3}):
        verdict = diagnose(changed(ALL_PHYSICS, **health))
        assert verdict.cause is Cause.DEVICE
        assert verdict.decided_by == (Signal.READER_HEALTH,)


def test_the_vswr_is_read_before_the_reader_health():
    assert diagnose(ALL_DEVICE).decided_by == (Signal.VSWR,)


def test_a_drop_that_moves_with_load_is_physics_though_the_link_looks_uniform():
    uniform = PortalEvidence(
        orientation_spread=0.01,
        rssi_shift_db=0.0,
        port_share_shift=0.0,
        vswr_rise=0.0,
        load_correlation=0.8,
        temperature_rise_c=0.0,
        reboot_rise=0,
    )
    verdict = diagnose(uniform)
    assert verdict.cause is Cause.PHYSICS
    assert verdict.decided_by == (Signal.LOAD,)
    assert diagnose(changed(uniform, load_correlation=0.1)).cause is Cause.DEVICE


def test_a_failing_part_on_the_day_the_load_changes_is_still_a_device_problem():
    verdict = diagnose(changed(ALL_PHYSICS, reboot_rise=5))
    assert verdict.cause is Cause.DEVICE


def test_the_link_votes_when_no_signal_decides_alone():
    quiet = PortalEvidence(vswr_rise=0.0, temperature_rise_c=0.0, reboot_rise=0)
    physics = diagnose(
        changed(quiet, orientation_spread=0.4, rssi_shift_db=-3.0, port_share_shift=0.0)
    )
    assert physics.cause is Cause.PHYSICS
    assert physics.decided_by == (Signal.ORIENTATION, Signal.RSSI)

    device = diagnose(
        changed(quiet, orientation_spread=0.4, rssi_shift_db=0.0, port_share_shift=0.0)
    )
    assert device.cause is Cause.DEVICE
    assert device.decided_by == (Signal.RSSI, Signal.PORT_SHARE)


def test_a_weak_correlation_with_load_does_not_vote_in_the_last_step():
    """Fails when two link signals for physics lose to one for device and a weak correlation."""
    verdict = diagnose(
        PortalEvidence(
            orientation_spread=0.4,
            rssi_shift_db=-3.0,
            port_share_shift=0.0,
            load_correlation=0.0,
        )
    )
    assert verdict.cause is Cause.PHYSICS


def test_a_neighbor_that_rose_breaks_a_tie_toward_physics():
    tied = PortalEvidence(orientation_spread=0.4, rssi_shift_db=0.0)
    assert diagnose(tied).cause is Cause.UNDETERMINED
    assert diagnose(changed(tied, neighbor_rate_rise=0.05)).cause is Cause.PHYSICS


def test_a_tie_and_an_empty_vote_are_undetermined_and_rest_on_nothing():
    for observed in (PortalEvidence(), PortalEvidence(orientation_spread=0.4, rssi_shift_db=0.0)):
        verdict = diagnose(observed)
        assert verdict.cause is Cause.UNDETERMINED
        assert verdict.decided_by == ()


def test_healthy_hardware_alone_decides_nothing():
    """Fails when an unchanged VSWR and a cool reader are taken as proof of physics."""
    verdict = diagnose(PortalEvidence(vswr_rise=0.0, temperature_rise_c=0.0, reboot_rise=0))
    assert verdict.cause is Cause.UNDETERMINED
    assert verdict.majority is Cause.PHYSICS


def test_the_plain_count_is_the_larger_column_and_a_tie_is_undetermined():
    cast = (
        Vote(Signal.ORIENTATION, Cause.PHYSICS),
        Vote(Signal.RSSI, Cause.DEVICE),
        Vote(Signal.PORT_SHARE, Cause.DEVICE),
        Vote(Signal.VSWR, None),
    )
    assert majority(cast) is Cause.DEVICE
    assert majority(cast, (Signal.ORIENTATION, Signal.RSSI)) is Cause.UNDETERMINED
    assert majority(cast, (Signal.ORIENTATION,)) is Cause.PHYSICS
    assert majority(()) is Cause.UNDETERMINED
    assert Diagnosis(cause=Cause.DEVICE, decided_by=(), votes=cast).majority is Cause.DEVICE


def test_every_threshold_is_a_named_assumption():
    assert len({constant.name for constant in DIAGNOSIS_CONSTANTS}) == len(DIAGNOSIS_CONSTANTS)
    assert all(constant.assumed for constant in DIAGNOSIS_CONSTANTS)
    assert all(constant.name.startswith("diagnosis_") for constant in DIAGNOSIS_CONSTANTS)


# ------------------------------------------------------------ two windows to evidence


BASE_WINDOW = PortalWindow(
    bands=(BandCount(200, 180), BandCount(200, 160), BandCount(200, 100)),
    port_reads=(600, 400),
)


def window(**fields) -> PortalWindow:
    return dataclasses.replace(BASE_WINDOW, **fields)


def test_the_orientation_spread_is_the_gap_between_the_largest_and_smallest_relative_drop():
    after = window(bands=(BandCount(200, 171), BandCount(200, 120), BandCount(200, 40)))
    observed = evidence(window(), after)
    # Relative drops of 0.05, 0.25, and 0.60.
    assert observed.orientation_spread == pytest.approx(0.55)


def test_a_uniform_drop_has_no_orientation_spread():
    after = window(bands=(BandCount(200, 90), BandCount(200, 80), BandCount(200, 50)))
    assert evidence(window(), after).orientation_spread == pytest.approx(0.0)


def test_a_band_with_too_few_passes_or_no_reads_before_is_left_out():
    before = window(bands=(BandCount(200, 180), BandCount(29, 20), BandCount(200, 0)))
    after = window(bands=(BandCount(200, 90), BandCount(29, 0), BandCount(200, 0)))
    assert evidence(before, after).orientation_spread is None

    before = window(bands=(BandCount(200, 180), BandCount(30, 20), BandCount(200, 0)))
    after = window(bands=(BandCount(200, 90), BandCount(30, 0), BandCount(200, 0)))
    assert evidence(before, after).orientation_spread == pytest.approx(0.5)


def test_the_port_share_shift_is_the_share_of_reads_that_changed_port():
    assert evidence(window(), window(port_reads=(300, 200))).port_share_shift == pytest.approx(0.0)
    assert evidence(window(), window(port_reads=(100, 400))).port_share_shift == pytest.approx(0.4)


def test_one_port_or_a_window_with_no_reads_has_no_port_share():
    one = window(port_reads=(500,))
    assert evidence(one, one).port_share_shift is None
    assert evidence(window(), window(port_reads=(0, 0))).port_share_shift is None


def test_the_vswr_rise_is_the_largest_on_any_port():
    before = window(vswr=(1.25, 1.30))
    after = window(vswr=(1.20, 1.90))
    assert evidence(before, after).vswr_rise == pytest.approx(0.60)
    assert evidence(window(), window()).vswr_rise is None


def test_the_other_signals_are_the_change_from_one_window_to_the_next():
    before = window(
        rssi_mean_dbm=-58.0, reader_temperature_c=38.0, reboots=1, neighbor_read_rate=0.01
    )
    after = window(
        rssi_mean_dbm=-61.5, reader_temperature_c=52.0, reboots=4, neighbor_read_rate=0.06
    )
    observed = evidence(before, after, load_correlation=0.7)
    assert observed.rssi_shift_db == pytest.approx(-3.5)
    assert observed.temperature_rise_c == pytest.approx(14.0)
    assert observed.reboot_rise == 3
    assert observed.neighbor_rate_rise == pytest.approx(0.05)
    assert observed.load_correlation == 0.7


def test_a_reading_missing_from_either_window_leaves_its_signal_unobserved():
    observed = evidence(window(rssi_mean_dbm=-58.0, reboots=1), window(reader_temperature_c=40.0))
    assert observed.rssi_shift_db is None
    assert observed.temperature_rise_c is None
    assert observed.reboot_rise is None
    assert observed.neighbor_rate_rise is None
    assert observed.load_correlation is None


@pytest.mark.parametrize(
    "after",
    [
        {"bands": (BandCount(200, 180), BandCount(200, 160))},
        {"port_reads": (600,)},
        {"vswr": (1.25,)},
    ],
)
def test_two_windows_that_count_different_things_are_refused(after):
    with pytest.raises(RfError):
        evidence(window(), window(**after))


@pytest.mark.parametrize(
    "fields",
    [
        {"bands": ()},
        {"port_reads": (5, -1)},
        {"vswr": (0.9, 1.2)},
        {"reboots": -1},
        {"neighbor_read_rate": 1.2},
    ],
)
def test_a_window_that_could_not_have_been_observed_is_refused(fields):
    with pytest.raises(RfError):
        window(**fields)


def test_a_band_reads_no_more_than_passed_it():
    assert BandCount(0, 0).read_rate is None
    assert BandCount(40, 10).read_rate == 0.25
    for passes, reads in ((10, 11), (-1, 0), (10, -1)):
        with pytest.raises(RfError):
            BandCount(passes, reads)


def test_a_windows_read_rate_is_its_reads_over_its_passes():
    assert window().read_rate == pytest.approx(440 / 600)
    assert window(bands=(BandCount(0, 0),)).read_rate is None


# ------------------------------------------------------------- the two helpers


def test_a_matched_line_has_a_vswr_of_one_and_costs_nothing():
    assert vswr_from_reflection(0.0) == 1.0
    assert mismatch_loss_db(0.0) == 0.0


def test_a_joint_that_reflects_half_the_voltage_passes_three_quarters_of_the_power():
    assert vswr_from_reflection(0.5) == pytest.approx(3.0)
    assert mismatch_loss_db(0.5) == pytest.approx(-10.0 * math.log10(0.75))


def test_the_reflection_and_the_vswr_are_each_the_other_turned_around():
    for reflection in (0.0, 0.111, 0.3, 0.8):
        assert reflection_from_vswr(vswr_from_reflection(reflection)) == pytest.approx(reflection)


@pytest.mark.parametrize("reflection", [-0.1, 1.0, 1.5])
def test_a_reflection_outside_zero_to_one_is_refused(reflection):
    with pytest.raises(RfError):
        vswr_from_reflection(reflection)
    with pytest.raises(RfError):
        mismatch_loss_db(reflection)


def test_a_vswr_under_one_is_refused():
    with pytest.raises(RfError):
        reflection_from_vswr(0.99)


def test_the_correlation_is_pearsons():
    assert correlation([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0)
    assert correlation([1.0, 2.0, 3.0], [3.0, 2.0, 1.0]) == pytest.approx(-1.0)
    assert correlation([1.0, 2.0, 3.0, 4.0], [1.0, 3.0, 2.0, 4.0]) == pytest.approx(0.8)


def test_two_series_that_barely_vary_still_have_a_correlation():
    """The product of two spreads near 1e-200 underflows to zero, and neither is zero."""
    tiny = [0.0, 1e-100, 2e-100]
    assert correlation(tiny, tiny) == pytest.approx(1.0)
    assert correlation(tiny, tiny[::-1]) == pytest.approx(-1.0)


def test_a_series_that_never_varies_has_no_correlation():
    assert correlation([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
    assert correlation([1.0], [2.0]) is None
    with pytest.raises(RfError):
        correlation([1.0, 2.0], [1.0])


# ---------------------------------------------------------- windows from the RF model

TAG = TagModel(tag_type_id="inlay-a")
SPEED_MPS = 1.5
PASSES = 400

#: Four tags of a pallet, from end-on to the lane to broadside to it.
POSES = (
    TagPose(position_m=Vec3(7.0, 0.3, 1.2), orientation=Orientation(azimuth_deg=40.0)),
    TagPose(position_m=Vec3(7.5, -0.3, 1.0), orientation=Orientation(azimuth_deg=55.0)),
    TagPose(position_m=Vec3(8.0, 0.2, 1.6), orientation=Orientation(azimuth_deg=75.0)),
    TagPose(position_m=Vec3(7.2, 0.0, 1.4), orientation=Orientation(azimuth_deg=90.0)),
)


def door(*, azimuth_deg: float = 0.0, cable_loss_db: float = 1.0) -> ReadZone:
    return ReadZone(
        portal_id="door-a",
        antennas=(
            Antenna(
                antenna_id="door-a-a1",
                position_m=Vec3(0.0, 0.0, 1.5),
                boresight=Orientation(azimuth_deg=azimuth_deg),
                peak_gain_dbi=6.0,
                tx_power_dbm=27.0,
                cable_loss_db=cable_loss_db,
            ),
        ),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def next_door(*, azimuth_deg: float = 60.0) -> ReadZone:
    """The door 6 meters along the dock, aimed away from this one unless it is turned."""
    return ReadZone(
        portal_id="door-b",
        antennas=(
            Antenna(
                antenna_id="door-b-a1",
                position_m=Vec3(0.0, 6.0, 1.5),
                boresight=Orientation(azimuth_deg=azimuth_deg),
                peak_gain_dbi=6.0,
                tx_power_dbm=27.0,
                cable_loss_db=1.0,
            ),
        ),
        zone_length_m=1.2,
        inventory_round_rate_hz=40.0,
    )


def expected_window(scene: DockScene, *, vswr: float = 1.25) -> PortalWindow:
    """The window a scene shows in expectation: every count is its mean, rounded."""
    zone = scene.zone("door-a")
    bands, port_reads, rssi_weighted, neighbor = [], 0.0, 0.0, 0.0
    for pose in POSES:
        own, other = portal_hearings(
            scene, TAG, pose, at_portal="door-a", pallet_speed_mps=SPEED_MPS
        )
        bands.append(BandCount(PASSES, round(PASSES * own.p_read)))
        rounds = PASSES * own.model.antenna_rounds[0] * own.model.p_round[0]
        port_reads += rounds
        rssi_weighted += rounds * link_terms(zone, zone.antennas[0], TAG, pose).reader_power_dbm
        neighbor += other.p_read
    return PortalWindow(
        bands=tuple(bands),
        port_reads=(round(port_reads),),
        rssi_mean_dbm=rssi_weighted / port_reads,
        vswr=(vswr,),
        reader_temperature_c=38.0,
        reboots=0,
        neighbor_read_rate=neighbor / len(POSES),
    )


WORKING = expected_window(DockScene(zones=(door(), next_door())))


def rate(observed: PortalWindow) -> float:
    assert observed.read_rate is not None
    return observed.read_rate


def test_the_working_door_reads_its_pallet():
    assert rate(WORKING) > 0.8


def test_a_knocked_antenna_is_put_down_to_physics():
    knocked = expected_window(DockScene(zones=(door(azimuth_deg=55.0), next_door())))
    assert rate(knocked) < rate(WORKING) - 0.1

    verdict = diagnose(evidence(WORKING, knocked))
    assert verdict.cause is Cause.PHYSICS
    assert Signal.RSSI in verdict.decided_by


def test_a_reflecting_connector_loses_the_same_tags_and_is_put_down_to_the_device():
    """The link looks the way a physics problem makes it look, and the VSWR decides."""
    reflection = 0.8
    lost_db = mismatch_loss_db(reflection) - mismatch_loss_db(reflection_from_vswr(1.25))
    failing = expected_window(
        DockScene(zones=(door(cable_loss_db=1.0 + lost_db), next_door())),
        vswr=vswr_from_reflection(reflection),
    )
    assert rate(failing) < rate(WORKING) - 0.1

    verdict = diagnose(evidence(WORKING, failing))
    assert verdict.cause is Cause.DEVICE
    assert verdict.decided_by == (Signal.VSWR,)
    assert majority(verdict.votes, (Signal.ORIENTATION, Signal.RSSI)) is Cause.PHYSICS


def test_a_lossy_cable_with_no_reflection_is_taken_for_physics():
    """A known miss: the same decibels lost, and no hardware reading that says where."""
    lossy = expected_window(DockScene(zones=(door(cable_loss_db=7.0), next_door())))
    assert rate(lossy) < rate(WORKING) - 0.1
    assert diagnose(evidence(WORKING, lossy)).cause is Cause.PHYSICS


def test_a_cross_read_pattern_is_put_down_to_physics():
    """S-IOT-07: the next door turns toward this one's pallet and reads its tags."""
    turned = expected_window(DockScene(zones=(door(), next_door(azimuth_deg=-40.0))))
    observed = evidence(WORKING, turned)
    assert observed.neighbor_rate_rise is not None
    assert observed.neighbor_rate_rise > 0.02

    verdict = diagnose(
        PortalEvidence(
            vswr_rise=observed.vswr_rise,
            temperature_rise_c=observed.temperature_rise_c,
            reboot_rise=observed.reboot_rise,
            neighbor_rate_rise=observed.neighbor_rate_rise,
        )
    )
    assert verdict.cause is Cause.PHYSICS
    assert verdict.decided_by == (Signal.NEIGHBORS,)
