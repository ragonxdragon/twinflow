"""Critical path and PERT estimates over a declared improvement plan.

docs/design/lss-engine.md section 2.3 lists the call, 3.10 lists the fields of
the plan and the result, 5.19 states the behavior, rule 19 of 6.7 states what a
plan must satisfy, and 7.5.9 states the check VG-CPM-01:

    cpm(plan)   the forward and backward pass, slack, critical paths, PERT estimates

A plan is a list of tasks. Each task names the tasks it depends on and gives
three durations in seconds: optimistic `a_s`, most likely `m_s`, and
pessimistic `b_s`, with `0 <= a_s <= m_s <= b_s`. Per task:

    expected_s    (a + 4 m + b) / 6
    variance_s2   ((b - a) / 6)^2

A task starts when every task it depends on has finished, with no lag. The
forward pass gives each task its earliest start, the latest earliest finish
among the tasks it depends on, or 0 with none. The plan's duration is the
latest earliest finish. The backward pass gives each task its latest finish,
the earliest latest start among the tasks that depend on it, or the plan's
duration with none. Slack is latest start minus earliest start.

A task is on a critical path when its slack is zero. A critical path is a
chain of such tasks, from one that depends on nothing to one that nothing
depends on, where each task starts the moment the one before it finishes. Its
mean is the sum of its tasks' expected durations, which equals the plan's
duration, and its variance is the sum of their variances.

Every figure is computed in exact rational arithmetic on the decimal each
duration prints as and rounded once, so a slack of zero is exactly `0.0` and
the result is the same on every platform.

Choices the design leaves open:

- The design does not say which duration the two passes use. They use the
  expected duration, so a plan with `a_s == m_s == b_s` on every task is a
  plain critical path calculation.
- The design gives the formula for the expected duration and none for the
  variance. `((b - a) / 6)^2` is the one this module uses and the tests check
  by hand. The paper PERT comes from was not read.
- Summing variances along a path treats task durations as independent. That is
  a modeling assumption, and the module does not test it.
- A plan can have several critical paths. The result counts all of them, lists
  the first `max_paths` in a fixed order, and names the first as
  `critical_path`. The order follows the plan's task order at each step.
- The result carries no interval and no completion probability. Either needs a
  distribution for the sum along a path, which the design does not name.
- The design's result has no field for the plan's duration or for a task's
  expected duration and variance. `duration_s`, `expected_s`, and `variance_s2`
  are this module's.
- `plan_from_mapping` reads the shape the design gives for
  `plans/improvement/*.yaml` from an already parsed mapping. It reads no file,
  and no JSON schema is published for the shape.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction

from pydantic import BaseModel, ConfigDict, StrictFloat

from twinflow.lss._exact import as_fraction, to_float
from twinflow.lss.errors import LssError

__all__ = [
    "CpmResult",
    "ImprovementPlan",
    "PathEstimate",
    "PlanTask",
    "TaskSchedule",
    "cpm",
    "plan_from_mapping",
]

_TASK_KEYS = frozenset({"task_id", "depends_on", "a_s", "m_s", "b_s", "owner_role"})
_PLAN_KEYS = frozenset({"tasks"})


class PlanTask(BaseModel):
    """One task of an improvement plan, with its three duration estimates in seconds.

    A duration is a float or a whole number. A bool or a string is refused.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str
    a_s: StrictFloat
    m_s: StrictFloat
    b_s: StrictFloat
    depends_on: tuple[str, ...] = ()
    owner_role: str = ""


class ImprovementPlan(BaseModel):
    """The ordered tasks of one improvement plan."""

    model_config = ConfigDict(frozen=True)

    tasks: tuple[PlanTask, ...]


class TaskSchedule(BaseModel):
    """One task's PERT estimate and its place in the schedule, in seconds from the start."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    expected_s: float
    variance_s2: float
    earliest_start_s: float
    earliest_finish_s: float
    latest_start_s: float
    latest_finish_s: float
    slack_s: float
    on_critical_path: bool


class PathEstimate(BaseModel):
    """One critical path, with the sum of its tasks' expected durations and variances."""

    model_config = ConfigDict(frozen=True)

    task_ids: tuple[str, ...]
    mean_s: float
    variance_s2: float


class CpmResult(BaseModel):
    """The schedule of a plan: every task in plan order, and its critical paths."""

    model_config = ConfigDict(frozen=True)

    tasks: tuple[TaskSchedule, ...]
    duration_s: float
    critical_path: tuple[str, ...]
    critical_paths: tuple[PathEstimate, ...]
    critical_path_count: int


def plan_from_mapping(document: Mapping[str, object]) -> ImprovementPlan:
    """Read a plan from a parsed mapping of the shape `{"tasks": [{...}, ...]}`.

    Each task holds `task_id`, `a_s`, `m_s`, and `b_s`, and may hold
    `depends_on` and `owner_role`. A key outside those is refused, so a
    misspelled `depends_on` is an error instead of a task with no dependencies.
    The plan is checked the way `cpm` checks it.
    """
    if not isinstance(document, Mapping):
        raise LssError(f"a plan is a mapping with a 'tasks' list, not {type(document).__name__}")
    _only_keys(document, _PLAN_KEYS, "the plan")
    entries = document.get("tasks")
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        raise LssError("a plan needs a 'tasks' list")
    tasks = []
    for position, entry in enumerate(entries):
        where = f"task {position}"
        if not isinstance(entry, Mapping):
            raise LssError(f"{where} is {type(entry).__name__}, not a mapping")
        _only_keys(entry, _TASK_KEYS, where)
        for key in ("task_id", "a_s", "m_s", "b_s"):
            if key not in entry:
                raise LssError(f"{where} has no {key!r}")
        task_id = entry["task_id"]
        if not isinstance(task_id, str):
            raise LssError(f"{where}: task_id is a string, not {task_id!r}")
        depends_on = entry.get("depends_on", ())
        if (
            not isinstance(depends_on, Sequence)
            or isinstance(depends_on, (str, bytes))
            or not all(isinstance(name, str) for name in depends_on)
        ):
            raise LssError(f"{where}: depends_on is a list of task ids")
        owner_role = entry.get("owner_role", "")
        if not isinstance(owner_role, str):
            raise LssError(f"{where}: owner_role is a string, not {owner_role!r}")
        tasks.append(
            PlanTask(
                task_id=task_id,
                a_s=_duration(entry, "a_s", where),
                m_s=_duration(entry, "m_s", where),
                b_s=_duration(entry, "b_s", where),
                depends_on=tuple(depends_on),
                owner_role=owner_role,
            )
        )
    plan = ImprovementPlan(tasks=tuple(tasks))
    _checked(plan)
    return plan


def cpm(plan: ImprovementPlan, *, max_paths: int = 16) -> CpmResult:
    """Schedule a plan: PERT estimates, both passes, slack, and the critical paths.

    `max_paths` caps how many critical paths are listed. `critical_path_count`
    is the full count whatever the cap.

    Raises `LssError` for a plan with no task, a repeated or empty task id, a
    dependency on a task the plan does not hold, a task that depends on itself
    or twice on one task, durations that are negative or out of order, or a
    dependency cycle, which the message names.
    """
    if isinstance(max_paths, bool) or not isinstance(max_paths, int) or max_paths < 1:
        raise LssError(f"max_paths is a whole number of at least 1, not {max_paths!r}")
    expected, variance, before, after, order = _checked(plan)
    tasks = plan.tasks

    zero = Fraction(0)
    earliest_start = [zero] * len(tasks)
    earliest_finish = [zero] * len(tasks)
    for position in order:
        earliest_start[position] = max((earliest_finish[d] for d in before[position]), default=zero)
        earliest_finish[position] = earliest_start[position] + expected[position]
    duration = max(earliest_finish)

    latest_start = [zero] * len(tasks)
    latest_finish = [zero] * len(tasks)
    for position in reversed(order):
        latest_finish[position] = min((latest_start[s] for s in after[position]), default=duration)
        latest_start[position] = latest_finish[position] - expected[position]

    slack = [late - early for late, early in zip(latest_start, earliest_start, strict=True)]
    critical = [value == 0 for value in slack]
    # A step along a critical path: both tasks have no slack and the second
    # starts the moment the first finishes.
    steps = [
        [
            s
            for s in after[position]
            if critical[s] and earliest_start[s] == earliest_finish[position]
        ]
        if critical[position]
        else []
        for position in range(len(tasks))
    ]
    starts = [p for p in range(len(tasks)) if critical[p] and not before[p]]
    ways = [0] * len(tasks)
    for position in reversed(order):
        if critical[position]:
            ways[position] = 1 if not after[position] else sum(ways[s] for s in steps[position])
    paths = _first_paths(starts, steps, after, max_paths)

    return CpmResult(
        tasks=tuple(
            TaskSchedule(
                task_id=task.task_id,
                expected_s=to_float(expected[position]),
                variance_s2=to_float(variance[position]),
                earliest_start_s=to_float(earliest_start[position]),
                earliest_finish_s=to_float(earliest_finish[position]),
                latest_start_s=to_float(latest_start[position]),
                latest_finish_s=to_float(latest_finish[position]),
                slack_s=to_float(slack[position]),
                on_critical_path=critical[position],
            )
            for position, task in enumerate(tasks)
        ),
        duration_s=to_float(duration),
        critical_path=tuple(tasks[p].task_id for p in paths[0]),
        critical_paths=tuple(
            PathEstimate(
                task_ids=tuple(tasks[p].task_id for p in path),
                mean_s=to_float(sum((expected[p] for p in path), zero)),
                variance_s2=to_float(sum((variance[p] for p in path), zero)),
            )
            for path in paths
        ),
        critical_path_count=sum(ways[p] for p in starts),
    )


def _only_keys(entry: Mapping[str, object], allowed: frozenset[str], where: str) -> None:
    extra = sorted(str(key) for key in entry if key not in allowed)
    if extra:
        raise LssError(f"{where} has keys this module does not read: {', '.join(extra)}")


def _duration(entry: Mapping[str, object], key: str, where: str) -> float:
    value = entry[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LssError(f"{where}: {key} is a duration in seconds, not {value!r}")
    return float(value)


def _checked(
    plan: ImprovementPlan,
) -> tuple[list[Fraction], list[Fraction], list[list[int]], list[list[int]], list[int]]:
    """Check a plan.

    Returns each task's expected duration and variance, the positions of the
    tasks it depends on, the positions of the tasks that depend on it, and an
    order that puts every task after the tasks it depends on.
    """
    if not isinstance(plan, ImprovementPlan):
        raise LssError(f"cpm takes an ImprovementPlan, not {type(plan).__name__}")
    if not plan.tasks:
        raise LssError("a plan needs at least one task")
    index: dict[str, int] = {}
    for position, task in enumerate(plan.tasks):
        if not task.task_id:
            raise LssError("a task id is a non-empty string")
        if task.task_id in index:
            raise LssError(f"task id {task.task_id!r} appears more than once")
        index[task.task_id] = position
    expected = []
    variance = []
    before: list[list[int]] = []
    after: list[list[int]] = [[] for _ in plan.tasks]
    for position, task in enumerate(plan.tasks):
        named: set[str] = set()
        for name in task.depends_on:
            if name == task.task_id:
                raise LssError(f"task {task.task_id!r} depends on itself")
            if name not in index:
                raise LssError(f"task {task.task_id!r} depends on {name!r}, which the plan lacks")
            if name in named:
                raise LssError(f"task {task.task_id!r} names {name!r} twice in depends_on")
            named.add(name)
            after[index[name]].append(position)
        before.append([index[name] for name in task.depends_on])
        a, m, b = (as_fraction(value) for value in (task.a_s, task.m_s, task.b_s))
        if not 0 <= a <= m <= b:
            raise LssError(
                f"task {task.task_id!r} needs 0 <= a_s <= m_s <= b_s, "
                f"not {task.a_s!r}, {task.m_s!r}, {task.b_s!r}"
            )
        expected.append((a + 4 * m + b) / 6)
        variance.append(((b - a) / 6) ** 2)
    return expected, variance, before, after, _topological_order(plan.tasks, before, after)


def _topological_order(
    tasks: Sequence[PlanTask],
    before: Sequence[Sequence[int]],
    after: Sequence[Sequence[int]],
) -> list[int]:
    """Task positions with every task after the tasks it depends on, or a named cycle."""
    waiting = [len(dependencies) for dependencies in before]
    ready = [position for position, count in enumerate(waiting) if count == 0]
    order = []
    cursor = 0
    while cursor < len(ready):
        position = ready[cursor]
        cursor += 1
        order.append(position)
        for successor in after[position]:
            waiting[successor] -= 1
            if waiting[successor] == 0:
                ready.append(successor)
    if len(order) == len(tasks):
        return order
    # Every task still waiting depends on another task still waiting, so
    # walking those dependencies must come back to a task already visited.
    placed = set(order)
    position = next(p for p in range(len(tasks)) if p not in placed)
    trail: list[int] = []
    while position not in trail:
        trail.append(position)
        position = next(d for d in before[position] if d not in placed)
    names = [tasks[p].task_id for p in reversed(trail[trail.index(position) :])]
    raise LssError(
        "the plan has a dependency cycle, each task depending on the one before it: "
        + " -> ".join([*names, names[0]])
    )


def _first_paths(
    starts: Sequence[int],
    steps: Sequence[Sequence[int]],
    after: Sequence[Sequence[int]],
    limit: int,
) -> list[list[int]]:
    """The first `limit` critical paths, depth first, in plan order at each step."""
    paths: list[list[int]] = []
    for start in starts:
        path = [start]
        choices = [0]
        while path and len(paths) < limit:
            position = path[-1]
            if not after[position]:
                paths.append(list(path))
                path.pop()
                choices.pop()
                continue
            choice = choices[-1]
            if choice < len(steps[position]):
                choices[-1] += 1
                path.append(steps[position][choice])
                choices.append(0)
            else:
                path.pop()
                choices.pop()
        if len(paths) >= limit:
            break
    return paths
