"""A portal whose read rate degrades, held to the design and to passes written by hand.

docs/design/variability-and-faults.md C.4 gives F-DEV-READRATE its
signature, its onset, its two parameters, and its ground truth, and
docs/design/iot-fleet.md 3.1 and 5.12 name its mode. The first tests hold
`twinflow.sensors.read_rate` to those rows. The rest hold the fall of an
instance, what a `DegradedPortal` makes of a pass on draws written by hand,
and a day of passes at seed 11.

`tests/test_read_rate_detection.py`, at the root of the repository, puts
the p-chart C.4 names on the passes of a fleet of portals.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, cast

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    DEGRADED_READ_RATE_MODE_ID,
    READRATE_FAULT_ID,
    DegradedPortal,
    FaultInstance,
    MissCause,
    ObservedPass,
    PassRead,
    ReadRateFaultError,
    RoundSupply,
    draw_reads,
    read_rate_fall,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
IOT_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
SEED = 11
HOUR = 3600.0
PORTAL = "dock-3"
FAULT = "F-DEV-READRATE.0001"
OTHER = "F-DEV-READRATE.0002"


class Streams:
    """The generator of a named stream of one seed, with the names asked for."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __call__(self, stream: str) -> Any:
        self.asked.append(stream)
        return generator_for(stream, base_seed=SEED)


class Scripted:
    """A generator for each stream that returns the draws it is given."""

    def __init__(self, **draws: list[float]) -> None:
        self._draws = {name: list(given) for name, given in draws.items()}
        self.taken: list[str] = []

    def __call__(self, stream: str) -> Any:
        serial = stream.split(".")[-2]
        owner = self

        class _One:
            def random(self) -> float:
                owner.taken.append(serial)
                return owner._draws[f"s{serial}"].pop(0)

        return _One()


def model(p_round: float = 0.5, rounds: int = 3) -> PassRead:
    """A pass of one antenna: three rounds of one half read 0.875 of the passes."""
    return PassRead(
        supply=RoundSupply(dwell_s=1.0, available=rounds, singulated=rounds),
        antenna_rounds=(rounds,),
        p_round=(p_round,),
        p_read=1.0 - (1.0 - p_round) ** rounds,
        miss_cause=MissCause.SPEED,
    )


def fault(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = FAULT,
    mode_id: str = DEGRADED_READ_RATE_MODE_ID,
    **params: Any,
) -> FaultInstance:
    given = {"delta_rate": 0.2, "ramp_h": 0.0, **params}
    return FaultInstance(instance_id, mode_id, onset_s, clear_s, tuple(sorted(given.items())))


def _row(path: Path, start: str) -> list[str]:
    (row,) = [
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


# The design rows.


def test_the_fault_table_gives_the_class_its_two_parameters_and_its_answer_key():
    row = _row(FAULT_DESIGN, f"| {READRATE_FAULT_ID} ")

    assert row[2] == "Portal read rate shifts down; p-chart on reads per expected pass"
    assert row[3] == "ramp or step"
    assert row[4] == "`delta_rate`, `ramp_h`"
    assert row[6].startswith("p-chart per portal")
    assert row[7] == "instance plus the true read rate series"


def test_the_fleet_design_names_the_mode_and_writes_it_with_a_ratio():
    mapping = _row(IOT_DESIGN, "| degraded read rates ")
    design = IOT_DESIGN.read_text(encoding="utf-8")
    declared = design[design.index(f"    - mode_id: {DEGRADED_READ_RATE_MODE_ID}\n") :]

    assert f"`{DEGRADED_READ_RATE_MODE_ID}`" in mapping[1]
    assert mapping[2] == READRATE_FAULT_ID
    # 3.1 declares the mode with a multiplier, where the fault table gives
    # the class a difference. The module takes the names of the table.
    assert declared.splitlines()[1:5] == [
        f"      catalog_id: {READRATE_FAULT_ID}",
        "      kind: read_rate_loss",
        "      target_channel: read_event",
        "      hazard: { kind: exponential, mtbf_hours: 9000 }",
    ]
    assert declared.splitlines()[5] == "      params: { p_multiplier: 0.7 }"


# The fall of one instance.


def test_a_step_takes_the_whole_fall_from_its_onset_to_its_clear():
    step = fault(100.0, 500.0)

    assert [read_rate_fall(step, at_s) for at_s in (99.9, 100.0, 300.0, 499.9, 500.0)] == [
        0.0,
        0.2,
        0.2,
        0.2,
        0.0,
    ]


def test_a_ramp_takes_a_share_of_the_fall_for_the_share_of_its_hours_gone():
    ramp = fault(HOUR, delta_rate=0.4, ramp_h=2.0)

    falls = [read_rate_fall(ramp, HOUR + share * 2 * HOUR) for share in (0.0, 0.25, 0.5, 1.0, 3.0)]

    assert falls == pytest.approx([0.0, 0.1, 0.2, 0.4, 0.4])
    assert read_rate_fall(ramp, HOUR - 1.0) == 0.0


def test_a_ramp_cleared_before_its_end_never_takes_the_whole_fall():
    ramp = fault(0.0, HOUR, delta_rate=0.4, ramp_h=2.0)

    assert read_rate_fall(ramp, HOUR - 1e-6) == pytest.approx(0.2)
    assert read_rate_fall(ramp, HOUR) == 0.0


# One pass.


def test_a_pass_with_no_fault_on_it_is_the_clean_pass_and_takes_no_draw():
    streams = Streams()
    portal = DegradedPortal(PORTAL, model(), [fault(100.0)], streams)

    seen = portal.observe(99.0, 2)

    assert seen == ObservedPass(PORTAL, 99.0, 2, 2, 0.875, ())
    assert (seen.read, seen.lost) == (True, False)
    assert streams.asked == []


def test_a_pass_that_read_is_lost_when_the_draw_is_at_or_over_the_share_kept():
    # A fall of 0.2 off 0.875 keeps 0.675 of 0.875, which is 0.7714.
    keep = 0.675 / 0.875
    draws = Scripted(s0001=[0.0, keep - 1e-9, keep, 0.99])
    portal = DegradedPortal(PORTAL, model(), [fault()], draws)

    seen = [portal.observe(float(index), 3) for index in range(4)]

    assert [one.reads for one in seen] == [3, 3, 0, 0]
    assert [one.lost for one in seen] == [False, False, True, True]
    assert {one.clean_reads for one in seen} == {3}
    assert [one.true_rate for one in seen] == [pytest.approx(0.675)] * 4
    assert {one.instance_ids for one in seen} == {(FAULT,)}


def test_a_pass_that_missed_stays_a_miss_and_the_instance_still_takes_its_draw():
    draws = Scripted(s0001=[0.0, 0.99])
    portal = DegradedPortal(PORTAL, model(), [fault()], draws)

    seen = [portal.observe(float(index), 0) for index in range(2)]

    assert [(one.reads, one.read, one.lost) for one in seen] == [(0, False, False)] * 2
    assert draws.taken == ["0001", "0001"]


def test_the_draws_of_an_instance_come_from_the_stream_of_its_instance():
    streams = Streams()
    portal = DegradedPortal(PORTAL, model(), [fault(10.0), fault(20.0, instance_id=OTHER)], streams)

    for at_s in (0.0, 10.0, 15.0, 20.0, 25.0):
        portal.observe(at_s, 1)

    # Each instance asks for its stream at the first pass it is active on.
    assert streams.asked == [
        "fault.F-DEV-READRATE.0001.progression",
        "fault.F-DEV-READRATE.0002.progression",
    ]


def test_the_falls_of_two_instances_add_and_each_thins_the_pass_with_its_own_draw():
    first, second = fault(0.0), fault(10.0, instance_id=OTHER, delta_rate=0.3)
    # The first keeps 0.675 of 0.875, and the second 0.375 of that 0.675.
    draws = Scripted(s0001=[0.5, 0.5, 0.9], s0002=[0.5, 0.6, 0.1])
    portal = DegradedPortal(PORTAL, model(), [second, first], draws)

    seen = [portal.observe(at_s, 2) for at_s in (10.0, 11.0, 12.0)]

    assert [one.true_rate for one in seen] == [pytest.approx(0.375)] * 3
    assert {one.instance_ids for one in seen} == {(FAULT, OTHER)}
    # 0.5 is under 0.7714 and under 0.5556. 0.6 is over the second share,
    # and 0.9 is over the first.
    assert [one.reads for one in seen] == [2, 0, 0]
    assert draws.taken == ["0001", "0002"] * 3
    assert portal.fall(12.0) == pytest.approx(0.5)
    assert portal.true_rate(5.0) == pytest.approx(0.675)


def test_two_falls_past_the_clean_rate_stop_the_rate_at_zero():
    faults = [fault(delta_rate=0.5), fault(instance_id=OTHER, delta_rate=0.5)]
    portal = DegradedPortal(PORTAL, model(), faults, Scripted(s0001=[0.0], s0002=[0.0]))

    seen = portal.observe(0.0, 3)

    assert (seen.true_rate, seen.reads, seen.lost) == (0.0, 0, True)
    assert (portal.fall(0.0), portal.true_rate(0.0)) == (0.875, 0.0)


# A day of passes at seed 11.


def _day(faults: list[FaultInstance]) -> tuple[DegradedPortal, list[ObservedPass], Streams]:
    """4,000 passes of one portal, one every 10 s, drawn from the stream of the portal."""
    streams = Streams()
    portal = DegradedPortal(PORTAL, model(), faults, streams)
    rng = generator_for(f"sensor.rfid_read.{PORTAL}.rounds", base_seed=SEED)
    seen = [portal.observe(index * 10.0, draw_reads(rng, portal.model)) for index in range(4_000)]
    return portal, seen, streams


def test_a_step_of_a_fifth_takes_the_share_of_passes_read_down_by_about_a_fifth():
    _, clean, _ = _day([])
    _, seen, _ = _day([fault(20_000.0)])
    before, after = seen[:2_000], seen[2_000:]

    # 3,472 of the 4,000 clean passes read, against a rate of 0.875.
    assert sum(one.read for one in clean) == 3_472
    assert sum(one.read for one in before) == 1_739
    # After the onset 1,733 clean passes read and the fault takes 367, so
    # 0.683 of the passes read against a true rate of 0.675.
    assert sum(one.clean_reads > 0 for one in after) == 1_733
    assert sum(one.lost for one in after) == 367
    assert sum(one.read for one in after) == 1_366
    assert {one.true_rate for one in before} == {0.875}
    assert {round(one.true_rate, 12) for one in after} == {0.675}


def test_the_clean_passes_of_a_portal_are_the_same_with_the_fault_and_without_it():
    _, clean, without = _day([])
    _, seen, with_fault = _day([fault(20_000.0)])

    assert [one.clean_reads for one in seen] == [one.reads for one in clean]
    assert [one.reads for one in seen[:2_000]] == [one.reads for one in clean[:2_000]]
    assert without.asked == []
    assert with_fault.asked == ["fault.F-DEV-READRATE.0001.progression"]


def test_a_ramp_of_two_hours_takes_the_true_rate_down_a_pass_at_a_time():
    _, seen, _ = _day([fault(20_000.0, delta_rate=0.4, ramp_h=2.0)])

    rates = [seen[index].true_rate for index in (1_999, 2_000, 2_180, 2_360, 2_720, 3_999)]

    assert rates == pytest.approx([0.875, 0.875, 0.775, 0.675, 0.475, 0.475])
    assert sum(one.read for one in seen[2_000:]) == 1_114
    assert sum(one.lost for one in seen[2_000:]) == 619


# The detectable instant and the answer key.


def test_a_step_larger_than_the_threshold_shows_at_its_onset():
    portal = DegradedPortal(PORTAL, model(), [fault(100.0)], Streams())

    # Three deviations of the share read in 200 passes at 0.875 are 0.0702.
    assert 3 * math.sqrt(0.875 * 0.125 / 200) == pytest.approx(0.0702, abs=1e-4)
    assert portal.detectable_from(FAULT, subgroup_passes=200) == 100.0


def test_a_ramp_shows_when_its_fall_reaches_the_threshold():
    ramp = fault(20_000.0, delta_rate=0.4, ramp_h=2.0)
    portal = DegradedPortal(PORTAL, model(), [ramp], Streams())

    shown = cast(float, portal.detectable_from(FAULT, subgroup_passes=200))

    assert shown == pytest.approx(21_262.809, abs=1e-3)
    assert read_rate_fall(ramp, shown) == pytest.approx(3 * math.sqrt(0.875 * 0.125 / 200))
    # A longer subgroup has a smaller deviation, and a larger k a larger threshold.
    assert cast(float, portal.detectable_from(FAULT, subgroup_passes=800)) < shown
    assert cast(float, portal.detectable_from(FAULT, subgroup_passes=200, k=6.0)) > shown


def test_a_fall_under_the_threshold_or_cleared_before_it_never_shows():
    small = fault(delta_rate=0.05)
    short = fault(0.0, 600.0, instance_id=OTHER, delta_rate=0.4, ramp_h=2.0)
    portal = DegradedPortal(PORTAL, model(), [small, short], Streams())

    assert portal.detectable_from(FAULT, subgroup_passes=200) is None
    assert portal.detectable_from(FAULT, subgroup_passes=2_000) == 0.0
    assert portal.detectable_from(OTHER, subgroup_passes=200) is None


def test_the_answer_key_has_one_record_an_instance_with_the_rate_it_leaves():
    ramp = fault(20_000.0, 30_000.0, delta_rate=0.4, ramp_h=2.0)
    portal = DegradedPortal(PORTAL, model(), [ramp], Streams())

    assert portal.ground_truth() == (
        {
            "fault_id": "F-DEV-READRATE",
            "mode_id": "degraded_read_rate",
            "instance_id": FAULT,
            "portal_id": PORTAL,
            "onset_s": 20_000.0,
            "clear_s": 30_000.0,
            "delta_rate": 0.4,
            "ramp_h": 2.0,
            "clean_rate": 0.875,
            "degraded_rate": pytest.approx(0.475),
        },
    )
    assert portal.clean_rate == 0.875
    assert portal.faults == (ramp,)


# What is refused.


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (fault(mode_id="link_flap"), "a read rate fault is of the mode degraded_read_rate"),
        (fault(p_multiplier=0.7), r"not known \['p_multiplier'\]"),
        (
            FaultInstance(FAULT, DEGRADED_READ_RATE_MODE_ID, 0.0, None, (("delta_rate", 0.2),)),
            r"missing \['ramp_h'\]",
        ),
        (fault(delta_rate=0.0), "delta_rate of 0.0; it is the fall of a read probability"),
        (fault(delta_rate=1.5), "delta_rate of 1.5; it is the fall of a read probability"),
        (fault(delta_rate=True), "delta_rate of True"),
        (fault(ramp_h=-1.0), "ramp_h of -1.0; it is a finite number of hours of 0 or more"),
        (fault(ramp_h=float("inf")), "ramp_h of inf"),
        (fault(delta_rate=0.9), "takes 0.9 off the read rate of dock-3, which is 0.875"),
    ],
)
def test_an_instance_a_portal_can_not_take_is_refused(bad, message):
    with pytest.raises(ReadRateFaultError, match=message):
        DegradedPortal(PORTAL, model(), [bad], Streams())


def test_a_portal_that_is_not_one_is_refused():
    with pytest.raises(ReadRateFaultError, match="a portal has an id"):
        DegradedPortal("", model(), [], Streams())
    with pytest.raises(ReadRateFaultError, match=f"{FAULT} is on dock-3 twice"):
        DegradedPortal(PORTAL, model(), [fault(), fault(50.0)], Streams())


def test_a_pass_out_of_order_or_with_a_count_that_is_not_one_is_refused():
    portal = DegradedPortal(PORTAL, model(), [], Streams())
    portal.observe(10.0, 1)

    with pytest.raises(ReadRateFaultError, match="takes its passes in time order"):
        portal.observe(9.0, 1)
    for reads in (-1, 1.0, True):
        with pytest.raises(ReadRateFaultError, match="a whole number of reads of 0 or more"):
            portal.observe(11.0, cast(Any, reads))
    with pytest.raises(ReadRateFaultError, match="a pass is at a finite instant"):
        portal.observe(float("nan"), 1)
    # Two passes at one instant are in order.
    assert portal.observe(10.0, 0).reads == 0


def test_a_question_about_an_instance_the_portal_does_not_have_is_refused():
    portal = DegradedPortal(PORTAL, model(), [fault()], Streams())

    with pytest.raises(ReadRateFaultError, match=f"{OTHER} is no fault of dock-3"):
        portal.detectable_from(OTHER, subgroup_passes=200)
    for passes in (0, 2.5, True):
        with pytest.raises(ReadRateFaultError, match="a whole number of passes of 1 or more"):
            portal.detectable_from(FAULT, subgroup_passes=cast(Any, passes))
    for k in (0.0, -1.0, float("inf")):
        with pytest.raises(ReadRateFaultError, match="k is a finite number above 0"):
            portal.detectable_from(FAULT, subgroup_passes=200, k=k)
