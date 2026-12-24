"""Critical path and PERT estimates: check VG-CPM-01.

docs/design/lss-engine.md section 7.5.9 states the check: the critical path,
every slack, and every PERT mean and variance of hand-constructed networks
match values computed by hand, exactly. Each network below carries its
derivation, and a second set of tests compares every result with a listing of
every chain of tasks from a start to an end.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.lss.errors import LssError
from twinflow.lss.schedule import (
    CpmResult,
    ImprovementPlan,
    PlanTask,
    cpm,
    plan_from_mapping,
)


def _plan(*rows: tuple) -> ImprovementPlan:
    """A plan from rows of `(task_id, a_s, m_s, b_s, *depends_on)`."""
    return ImprovementPlan(
        tasks=tuple(
            PlanTask(task_id=row[0], a_s=row[1], m_s=row[2], b_s=row[3], depends_on=tuple(row[4:]))
            for row in rows
        )
    )


def _exact(value: Fraction | int) -> float:
    return float(Fraction(value))


def _by_id(result: CpmResult) -> dict:
    return {task.task_id: task for task in result.tasks}


# VG-CPM-01, network 1. Seven tasks, one critical path.
#
#   task  a  m  b   depends on   expected (a+4m+b)/6    variance ((b-a)/6)^2
#   A     2  4  6   -            (2+16+6)/6  = 4        (4/6)^2  = 4/9
#   B     3  5  13  -            (3+20+13)/6 = 6        (10/6)^2 = 25/9
#   C     4  5  6   A            (4+20+6)/6  = 5        (2/6)^2  = 1/9
#   D     1  2  9   A            (1+8+9)/6   = 3        (8/6)^2  = 16/9
#   E     2  5  8   B, C         (2+20+8)/6  = 5        (6/6)^2  = 1
#   F     3  3  3   D            3                      0
#   G     1  4  7   E, F         (1+16+7)/6  = 4        (6/6)^2  = 1
#
# Forward pass, earliest start and finish:
#   A 0-4, B 0-6, C 4-9, D 4-7, E max(6, 9)=9-14, F 7-10, G max(14, 10)=14-18.
#   The plan takes 18.
# Backward pass, latest start and finish:
#   G 14-18, E 9-14, F 11-14, C 4-9, D 8-11, B 3-9, A min(4, 8) - 4 = 0-4.
# Slack, latest start minus earliest start:
#   A 0, B 3, C 0, D 4, E 0, F 4, G 0.
# Critical path A, C, E, G: mean 4+5+5+4 = 18, variance 4/9 + 1/9 + 1 + 1 = 23/9.
NETWORK_1 = _plan(
    ("A", 2, 4, 6),
    ("B", 3, 5, 13),
    ("C", 4, 5, 6, "A"),
    ("D", 1, 2, 9, "A"),
    ("E", 2, 5, 8, "B", "C"),
    ("F", 3, 3, 3, "D"),
    ("G", 1, 4, 7, "E", "F"),
)


def test_vg_cpm_01_every_pert_mean_and_variance_matches_the_hand_values() -> None:
    tasks = _by_id(cpm(NETWORK_1))

    assert {name: task.expected_s for name, task in tasks.items()} == {
        "A": 4.0,
        "B": 6.0,
        "C": 5.0,
        "D": 3.0,
        "E": 5.0,
        "F": 3.0,
        "G": 4.0,
    }
    assert {name: task.variance_s2 for name, task in tasks.items()} == {
        "A": _exact(Fraction(4, 9)),
        "B": _exact(Fraction(25, 9)),
        "C": _exact(Fraction(1, 9)),
        "D": _exact(Fraction(16, 9)),
        "E": 1.0,
        "F": 0.0,
        "G": 1.0,
    }


def test_vg_cpm_01_both_passes_and_every_slack_match_the_hand_values() -> None:
    result = cpm(NETWORK_1)
    tasks = _by_id(result)

    assert result.duration_s == 18.0
    assert {
        name: (task.earliest_start_s, task.earliest_finish_s) for name, task in tasks.items()
    } == {
        "A": (0.0, 4.0),
        "B": (0.0, 6.0),
        "C": (4.0, 9.0),
        "D": (4.0, 7.0),
        "E": (9.0, 14.0),
        "F": (7.0, 10.0),
        "G": (14.0, 18.0),
    }
    assert {name: (task.latest_start_s, task.latest_finish_s) for name, task in tasks.items()} == {
        "A": (0.0, 4.0),
        "B": (3.0, 9.0),
        "C": (4.0, 9.0),
        "D": (8.0, 11.0),
        "E": (9.0, 14.0),
        "F": (11.0, 14.0),
        "G": (14.0, 18.0),
    }
    assert {name: task.slack_s for name, task in tasks.items()} == {
        "A": 0.0,
        "B": 3.0,
        "C": 0.0,
        "D": 4.0,
        "E": 0.0,
        "F": 4.0,
        "G": 0.0,
    }


def test_vg_cpm_01_the_critical_path_and_its_estimate_match_the_hand_values() -> None:
    result = cpm(NETWORK_1)

    assert result.critical_path == ("A", "C", "E", "G")
    assert result.critical_path_count == 1
    assert [task.task_id for task in result.tasks if task.on_critical_path] == ["A", "C", "E", "G"]
    (path,) = result.critical_paths
    assert path.task_ids == ("A", "C", "E", "G")
    assert path.mean_s == 18.0
    assert path.variance_s2 == _exact(Fraction(23, 9))


def test_the_result_lists_tasks_in_plan_order() -> None:
    assert [task.task_id for task in cpm(NETWORK_1).tasks] == list("ABCDEFG")


# VG-CPM-01, network 2. Durations that are not whole numbers, and two critical paths.
#
#   task   a    m    b    depends on   expected                 variance
#   prep   1    2    4    -            (1+8+4)/6     = 13/6     (3/6)^2   = 1/4
#   left   0.5  1.5  2.5  prep         (0.5+6+2.5)/6 = 3/2      (2/6)^2   = 1/9
#   right  1    1.5  2    prep         (1+6+2)/6     = 3/2      (1/6)^2   = 1/36
#   slow   0    0.5  1    prep         (0+2+1)/6     = 1/2      (1/6)^2   = 1/36
#   join   2    2    5    left, right, slow   (2+8+5)/6 = 5/2   (3/6)^2   = 1/4
#
# Forward: prep 0 to 13/6. left, right, and slow start at 13/6 and finish at
# 11/3, 11/3, and 8/3. join starts at 11/3 and finishes at 37/6, the duration.
# Backward: join 11/3 to 37/6. left, right, and slow must finish by 11/3, so
# they start no later than 13/6, 13/6, and 19/6. prep finishes by 13/6.
# Slack: slow 19/6 - 13/6 = 1, every other task 0.
# Critical paths: prep, left, join with variance 1/4 + 1/9 + 1/4 = 11/18, and
# prep, right, join with variance 1/4 + 1/36 + 1/4 = 19/36. Both have mean 37/6.
NETWORK_2 = _plan(
    ("prep", 1, 2, 4),
    ("left", 0.5, 1.5, 2.5, "prep"),
    ("right", 1, 1.5, 2, "prep"),
    ("slow", 0, 0.5, 1, "prep"),
    ("join", 2, 2, 5, "left", "right", "slow"),
)


def test_vg_cpm_01_a_network_with_fractional_durations_matches_the_hand_values() -> None:
    result = cpm(NETWORK_2)
    tasks = _by_id(result)

    assert result.duration_s == _exact(Fraction(37, 6))
    assert {name: task.expected_s for name, task in tasks.items()} == {
        "prep": _exact(Fraction(13, 6)),
        "left": 1.5,
        "right": 1.5,
        "slow": 0.5,
        "join": 2.5,
    }
    assert {name: task.variance_s2 for name, task in tasks.items()} == {
        "prep": 0.25,
        "left": _exact(Fraction(1, 9)),
        "right": _exact(Fraction(1, 36)),
        "slow": _exact(Fraction(1, 36)),
        "join": 0.25,
    }
    assert {name: task.earliest_start_s for name, task in tasks.items()} == {
        "prep": 0.0,
        "left": _exact(Fraction(13, 6)),
        "right": _exact(Fraction(13, 6)),
        "slow": _exact(Fraction(13, 6)),
        "join": _exact(Fraction(11, 3)),
    }
    assert {name: task.latest_start_s for name, task in tasks.items()} == {
        "prep": 0.0,
        "left": _exact(Fraction(13, 6)),
        "right": _exact(Fraction(13, 6)),
        "slow": _exact(Fraction(19, 6)),
        "join": _exact(Fraction(11, 3)),
    }
    assert {name: task.slack_s for name, task in tasks.items()} == {
        "prep": 0.0,
        "left": 0.0,
        "right": 0.0,
        "slow": 1.0,
        "join": 0.0,
    }


def test_vg_cpm_01_two_critical_paths_are_both_listed_in_plan_order() -> None:
    result = cpm(NETWORK_2)

    assert result.critical_path_count == 2
    assert result.critical_path == ("prep", "left", "join")
    assert [path.task_ids for path in result.critical_paths] == [
        ("prep", "left", "join"),
        ("prep", "right", "join"),
    ]
    assert [path.mean_s for path in result.critical_paths] == [_exact(Fraction(37, 6))] * 2
    assert [path.variance_s2 for path in result.critical_paths] == [
        _exact(Fraction(11, 18)),
        _exact(Fraction(19, 36)),
    ]


# Exact arithmetic


def test_decimal_durations_give_exactly_zero_slack_on_the_critical_path() -> None:
    # Two routes of equal length, 0.1 then 0.2 against 0.3. Added as binary
    # floats the first comes to more than the second, which would leave the
    # task on the second route with a slack that is not zero.
    assert 0.1 + 0.2 > 0.3
    result = cpm(
        _plan(
            ("a", 0.1, 0.1, 0.1),
            ("b", 0.1, 0.2, 0.3, "a"),
            ("c", 0.3, 0.3, 0.3),
            ("d", 0.7, 0.7, 0.7, "b", "c"),
        )
    )

    assert [task.expected_s for task in result.tasks] == [0.1, 0.2, 0.3, 0.7]
    assert [task.slack_s for task in result.tasks] == [0.0, 0.0, 0.0, 0.0]
    assert result.duration_s == 1.0
    assert result.critical_path_count == 2


def test_a_float_duration_is_read_as_the_decimal_it_prints_as() -> None:
    # ((0.4 - 0.1) / 6)^2 is 0.0025 as decimals. Worked in binary floats it is
    # not, because 0.4 - 0.1 comes to more than 0.3.
    assert ((0.4 - 0.1) / 6) ** 2 != 0.0025
    result = cpm(_plan(("only", 0.1, 0.2, 0.4)))

    assert result.tasks[0].variance_s2 == 0.0025
    assert result.duration_s == _exact(Fraction(13, 60))


def test_equal_three_point_durations_give_a_plain_critical_path() -> None:
    result = cpm(_plan(("a", 3, 3, 3), ("b", 5, 5, 5), ("c", 2, 2, 2, "a", "b")))

    assert result.duration_s == 7.0
    assert result.critical_path == ("b", "c")
    assert [task.variance_s2 for task in result.tasks] == [0.0, 0.0, 0.0]
    assert _by_id(result)["a"].slack_s == 2.0


# Shapes of plan


def test_one_task_is_its_own_critical_path() -> None:
    result = cpm(_plan(("only", 1, 2, 3)))

    assert result.critical_path == ("only",)
    assert result.duration_s == 2.0
    assert result.tasks[0].on_critical_path


def test_tasks_with_no_dependencies_between_them_run_side_by_side() -> None:
    result = cpm(_plan(("short", 1, 1, 1), ("long", 4, 4, 4), ("mid", 2, 2, 2)))

    assert result.duration_s == 4.0
    assert result.critical_path == ("long",)
    assert [task.slack_s for task in result.tasks] == [3.0, 0.0, 2.0]


def test_a_task_may_depend_on_one_listed_after_it() -> None:
    result = cpm(_plan(("second", 2, 2, 2, "first"), ("first", 1, 1, 1)))

    assert result.critical_path == ("first", "second")
    assert [task.earliest_start_s for task in result.tasks] == [1.0, 0.0]


def test_a_milestone_of_zero_duration_at_the_end_is_on_the_critical_path() -> None:
    result = cpm(_plan(("work", 2, 5, 8), ("done", 0, 0, 0, "work"), ("note", 0, 0, 0)))
    tasks = _by_id(result)

    assert result.critical_path == ("work", "done")
    assert tasks["done"].earliest_start_s == 5.0
    assert tasks["note"].slack_s == 5.0
    assert not tasks["note"].on_critical_path


def test_a_plan_of_only_milestones_takes_no_time_and_every_task_is_critical() -> None:
    result = cpm(_plan(("a", 0, 0, 0), ("b", 0, 0, 0), ("c", 0, 0, 0, "a")))

    assert result.duration_s == 0.0
    assert all(task.on_critical_path for task in result.tasks)
    assert [path.task_ids for path in result.critical_paths] == [("a", "c"), ("b",)]


def _diamonds(count: int) -> ImprovementPlan:
    """`count` diamonds in a row, each a choice of two equal tasks: 2**count critical paths."""
    rows: list[tuple] = [("gate0", 1, 1, 1)]
    for number in range(count):
        gate = f"gate{number}"
        rows.append((f"up{number}", 1, 2, 3, gate))
        rows.append((f"down{number}", 2, 2, 2, gate))
        rows.append((f"gate{number + 1}", 1, 1, 1, f"up{number}", f"down{number}"))
    return _plan(*rows)


def test_the_count_of_critical_paths_is_full_when_the_list_is_capped() -> None:
    result = cpm(_diamonds(6))

    assert result.critical_path_count == 64
    assert len(result.critical_paths) == 16
    assert len(set(result.critical_paths)) == 16
    assert result.critical_path == (
        "gate0",
        *(n for i in range(6) for n in (f"up{i}", f"gate{i + 1}")),
    )
    assert result.duration_s == 19.0
    assert all(path.mean_s == 19.0 for path in result.critical_paths)


def test_max_paths_sets_how_many_critical_paths_are_listed() -> None:
    plan = _diamonds(3)

    assert len(cpm(plan, max_paths=1).critical_paths) == 1
    assert len(cpm(plan, max_paths=5).critical_paths) == 5
    every = cpm(plan, max_paths=100).critical_paths
    assert len(every) == 8
    assert len({path.task_ids for path in every}) == 8
    assert cpm(plan, max_paths=5).critical_paths == every[:5]


def test_a_long_chain_does_not_exhaust_the_call_stack() -> None:
    rows = [("t0", 1, 1, 1)] + [(f"t{i}", 1, 1, 1, f"t{i - 1}") for i in range(1, 3000)]
    result = cpm(_plan(*rows))

    assert result.duration_s == 3000.0
    assert len(result.critical_path) == 3000


# Against a listing of every chain


def _chains(plan: ImprovementPlan) -> list[tuple[str, ...]]:
    """Every chain of tasks from one with no dependencies to one nothing depends on."""
    depended_on = {name for task in plan.tasks for name in task.depends_on}
    followers: dict[str, list[str]] = {task.task_id: [] for task in plan.tasks}
    for task in plan.tasks:
        for name in task.depends_on:
            followers[name].append(task.task_id)

    def extend(chain: tuple[str, ...]) -> list[tuple[str, ...]]:
        if chain[-1] not in depended_on:
            return [chain]
        return [found for name in followers[chain[-1]] for found in extend((*chain, name))]

    return [
        found for task in plan.tasks if not task.depends_on for found in extend((task.task_id,))
    ]


def _mean(task: PlanTask) -> Fraction:
    return (Fraction(task.a_s) + 4 * Fraction(task.m_s) + Fraction(task.b_s)) / 6


@st.composite
def plans(draw: st.DrawFn) -> ImprovementPlan:
    """A small plan: each task depends on some of the tasks drawn before it, then shuffled."""
    size = draw(st.integers(min_value=1, max_value=7))
    tasks = []
    for number in range(size):
        low, mid, high = sorted(draw(st.tuples(*[st.integers(min_value=0, max_value=6)] * 3)))
        earlier = [f"t{i}" for i in range(number)]
        depends_on = draw(st.lists(st.sampled_from(earlier), unique=True)) if earlier else []
        tasks.append(
            PlanTask(task_id=f"t{number}", a_s=low, m_s=mid, b_s=high, depends_on=tuple(depends_on))
        )
    return ImprovementPlan(tasks=tuple(draw(st.permutations(tasks))))


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(plan=plans())
def test_the_schedule_matches_a_listing_of_every_chain(plan: ImprovementPlan) -> None:
    result = cpm(plan, max_paths=1000)
    mean = {task.task_id: _mean(task) for task in plan.tasks}
    chains = _chains(plan)
    length = {chain: sum((mean[name] for name in chain), Fraction(0)) for chain in chains}
    longest = max(length.values())
    critical = [chain for chain in chains if length[chain] == longest]

    assert result.duration_s == float(longest)
    assert result.critical_path_count == len(critical)
    assert sorted(path.task_ids for path in result.critical_paths) == sorted(critical)
    assert result.critical_path == result.critical_paths[0].task_ids
    for task in result.tasks:
        through = max(length[chain] for chain in chains if task.task_id in chain)
        assert task.slack_s == float(longest - through)
        assert task.on_critical_path == (through == longest)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(plan=plans())
def test_the_two_passes_hold_their_definitions(plan: ImprovementPlan) -> None:
    result = cpm(plan)
    tasks = _by_id(result)
    followers: dict[str, list[str]] = {task.task_id: [] for task in plan.tasks}
    for task in plan.tasks:
        for name in task.depends_on:
            followers[name].append(task.task_id)

    assert result.duration_s == max(task.earliest_finish_s for task in result.tasks)
    for task in plan.tasks:
        row = tasks[task.task_id]
        assert row.earliest_start_s == max(
            (tasks[name].earliest_finish_s for name in task.depends_on), default=0.0
        )
        assert row.latest_finish_s == min(
            (tasks[name].latest_start_s for name in followers[task.task_id]),
            default=result.duration_s,
        )
        assert row.slack_s >= 0.0
        # The fields are each rounded once from exact values, so the difference
        # of two of them is the third to within rounding and not bit for bit.
        assert row.slack_s == pytest.approx(
            row.latest_finish_s - row.earliest_finish_s, rel=1e-12, abs=1e-12
        )


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(plan=plans(), data=st.data())
def test_the_order_tasks_are_listed_in_changes_no_figure(
    plan: ImprovementPlan, data: st.DataObject
) -> None:
    shuffled = ImprovementPlan(tasks=tuple(data.draw(st.permutations(plan.tasks))))

    first, second = cpm(plan, max_paths=1000), cpm(shuffled, max_paths=1000)

    assert _by_id(first) == _by_id(second)
    assert first.duration_s == second.duration_s
    assert sorted(path.task_ids for path in first.critical_paths) == sorted(
        path.task_ids for path in second.critical_paths
    )


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(plan=plans(), factor=st.integers(min_value=2, max_value=60))
def test_scaling_every_duration_scales_times_and_squares_into_variances(
    plan: ImprovementPlan, factor: int
) -> None:
    scaled = ImprovementPlan(
        tasks=tuple(
            PlanTask(
                task_id=task.task_id,
                a_s=task.a_s * factor,
                m_s=task.m_s * factor,
                b_s=task.b_s * factor,
                depends_on=task.depends_on,
            )
            for task in plan.tasks
        )
    )
    base, grown = _by_id(cpm(plan)), _by_id(cpm(scaled))

    for task in plan.tasks:
        mean = _mean(task)
        spread = ((Fraction(task.b_s) - Fraction(task.a_s)) / 6) ** 2
        assert base[task.task_id].expected_s == float(mean)
        assert grown[task.task_id].expected_s == float(mean * factor)
        assert grown[task.task_id].variance_s2 == float(spread * factor**2)
        assert grown[task.task_id].on_critical_path == base[task.task_id].on_critical_path


def test_the_same_plan_gives_the_same_result_twice() -> None:
    assert cpm(NETWORK_2) == cpm(NETWORK_2)


# What a plan must satisfy (rule 19 of 6.7, and the three-point order)


def test_a_two_task_cycle_is_named() -> None:
    with pytest.raises(LssError, match=r"cycle.*: (a -> b -> a|b -> a -> b)$"):
        cpm(_plan(("a", 1, 1, 1, "b"), ("b", 1, 1, 1, "a")))


def test_a_cycle_is_named_without_the_tasks_that_only_hang_off_it() -> None:
    plan = _plan(
        ("start", 1, 1, 1),
        ("x", 1, 1, 1, "start", "z"),
        ("y", 1, 1, 1, "x"),
        ("z", 1, 1, 1, "y"),
        ("tail", 1, 1, 1, "z"),
    )

    with pytest.raises(LssError) as caught:
        cpm(plan)

    message = str(caught.value)
    named = message.split(": ")[1].split(" -> ")
    assert named[0] == named[-1]
    assert sorted(named[:-1]) == ["x", "y", "z"]
    # Each task depends on the one before it.
    depends = {task.task_id: task.depends_on for task in plan.tasks}
    assert all(before in depends[after] for before, after in zip(named, named[1:], strict=False))


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (ImprovementPlan(tasks=()), "at least one task"),
        (_plan(("a", 1, 1, 1), ("a", 2, 2, 2)), "more than once"),
        (_plan(("", 1, 1, 1)), "non-empty string"),
        (_plan(("a", 1, 1, 1, "ghost")), "which the plan lacks"),
        (_plan(("a", 1, 1, 1, "a")), "depends on itself"),
        (_plan(("a", 1, 1, 1), ("b", 1, 1, 1, "a", "a")), "twice"),
        (_plan(("a", 2, 1, 3)), "a_s <= m_s <= b_s"),
        (_plan(("a", 1, 3, 2)), "a_s <= m_s <= b_s"),
        (_plan(("a", -1, 1, 2)), "0 <= a_s"),
        (_plan(("a", 1, float("nan"), 2)), "not finite"),
        (_plan(("a", 1, 2, float("inf"))), "not finite"),
    ],
)
def test_a_plan_that_breaks_a_rule_is_refused(plan: ImprovementPlan, message: str) -> None:
    with pytest.raises(LssError, match=message):
        cpm(plan)


@pytest.mark.parametrize("duration", [True, "2", None])
def test_a_task_refuses_a_duration_that_is_not_a_float_or_a_whole_number(duration) -> None:
    with pytest.raises(ValidationError, match="m_s"):
        PlanTask(task_id="a", a_s=1, m_s=duration, b_s=3)


def test_a_task_takes_whole_numbers_and_a_list_of_dependencies() -> None:
    task = PlanTask(task_id="b", a_s=1, m_s=2, b_s=3, depends_on=["a"])

    assert (task.a_s, task.m_s, task.b_s) == (1.0, 2.0, 3.0)
    assert task.depends_on == ("a",)


def test_a_result_is_frozen_and_writes_to_json() -> None:
    result = cpm(NETWORK_2)

    field = "duration_s"
    with pytest.raises(ValidationError, match="frozen"):
        setattr(result, field, 0.0)
    assert CpmResult.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize("max_paths", [0, -1, 1.5, True, None])
def test_max_paths_is_a_whole_number_of_at_least_one(max_paths) -> None:
    with pytest.raises(LssError, match="max_paths"):
        cpm(NETWORK_1, max_paths=max_paths)


def test_cpm_refuses_what_is_not_a_plan() -> None:
    not_a_plan: Any = {"tasks": []}

    with pytest.raises(LssError, match="ImprovementPlan"):
        cpm(not_a_plan)


def test_the_readme_example_prints_what_the_readme_shows() -> None:
    hour = 3600
    rows = [
        ("measure_baseline", 2, 4, 6, []),
        ("order_labels", 3, 5, 13, []),
        ("draft_standard_work", 4, 5, 6, ["measure_baseline"]),
        ("brief_shift_leads", 1, 2, 9, ["measure_baseline"]),
        ("set_up_station", 2, 5, 8, ["order_labels", "draft_standard_work"]),
        ("train_pickers", 3, 3, 3, ["brief_shift_leads"]),
        ("run_pilot", 1, 4, 7, ["set_up_station", "train_pickers"]),
    ]
    plan = plan_from_mapping(
        {
            "tasks": [
                {
                    "task_id": name,
                    "a_s": a * hour,
                    "m_s": m * hour,
                    "b_s": b * hour,
                    "depends_on": needs,
                }
                for name, a, m, b, needs in rows
            ]
        }
    )

    result = cpm(plan)

    assert result.duration_s / hour == 18.0
    assert result.critical_path == (
        "measure_baseline",
        "draft_standard_work",
        "set_up_station",
        "run_pilot",
    )
    assert {task.task_id: task.slack_s / hour for task in result.tasks if task.slack_s} == {
        "order_labels": 3.0,
        "brief_shift_leads": 4.0,
        "train_pickers": 4.0,
    }
    path = result.critical_paths[0]
    assert path.mean_s / hour == 18.0
    assert round(path.variance_s2**0.5 / hour, 2) == 1.6


# Reading a plan from a parsed mapping


def test_a_plan_reads_from_a_mapping_of_the_declared_shape() -> None:
    plan = plan_from_mapping(
        {
            "tasks": [
                {"task_id": "A", "a_s": 2, "m_s": 4, "b_s": 6, "owner_role": "process_engineer"},
                {"task_id": "B", "a_s": 3, "m_s": 5, "b_s": 13, "depends_on": []},
                {"task_id": "C", "a_s": 4, "m_s": 5, "b_s": 6, "depends_on": ["A"]},
                {"task_id": "D", "a_s": 1, "m_s": 2, "b_s": 9, "depends_on": ["A"]},
                {"task_id": "E", "a_s": 2, "m_s": 5, "b_s": 8, "depends_on": ["B", "C"]},
                {"task_id": "F", "a_s": 3, "m_s": 3, "b_s": 3, "depends_on": ["D"]},
                {"task_id": "G", "a_s": 1, "m_s": 4, "b_s": 7, "depends_on": ["E", "F"]},
            ]
        }
    )

    assert plan.tasks[0].owner_role == "process_engineer"
    assert plan.tasks[1].owner_role == ""
    assert plan.tasks[4].depends_on == ("B", "C")
    assert cpm(plan) == cpm(NETWORK_1)


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "a plan is a mapping"),
        ({}, "needs a 'tasks' list"),
        ({"tasks": "A"}, "needs a 'tasks' list"),
        ({"tasks": [], "name": "pilot"}, "does not read: name"),
        ({"tasks": []}, "at least one task"),
        ({"tasks": ["A"]}, "task 0 is str"),
        ({"tasks": [{"a_s": 1, "m_s": 1, "b_s": 1}]}, "task 0 has no 'task_id'"),
        ({"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1}]}, "task 0 has no 'b_s'"),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "depend_on": ["B"]}]},
            "does not read: depend_on",
        ),
        ({"tasks": [{"task_id": 7, "a_s": 1, "m_s": 1, "b_s": 1}]}, "task_id is a string"),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "depends_on": "B"}]},
            "depends_on is a list",
        ),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "depends_on": [3]}]},
            "depends_on is a list",
        ),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "owner_role": 3}]},
            "owner_role is a string",
        ),
        (
            {"tasks": [{"task_id": "A", "a_s": "1h", "m_s": 1, "b_s": 1}]},
            "task 0: a_s is a duration in seconds, not '1h'",
        ),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": True, "b_s": 1}]},
            "task 0: m_s is a duration in seconds, not True",
        ),
        (
            {"tasks": [{"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "depends_on": ["B"]}]},
            "which the plan lacks",
        ),
        (
            {
                "tasks": [
                    {"task_id": "A", "a_s": 1, "m_s": 1, "b_s": 1, "depends_on": ["B"]},
                    {"task_id": "B", "a_s": 1, "m_s": 1, "b_s": 1, "depends_on": ["A"]},
                ]
            },
            "dependency cycle",
        ),
    ],
)
def test_a_mapping_that_is_not_a_plan_is_refused(document, message: str) -> None:
    with pytest.raises(LssError, match=message):
        plan_from_mapping(document)
