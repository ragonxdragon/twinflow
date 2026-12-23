"""`get_work_in_process`, held to its contract in ai-layer section 5.2.

The tool reads the units in the system through a port, so every test here
drives a fake producer. The claims under test are the tool's own: the instant
it asks about, the count, the cut, and the source it refuses.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    GET_WORK_IN_PROCESS,
    GET_WORK_IN_PROCESS_SPEC,
    WORK_IN_PROCESS_LIST_CAP,
    AutonomyTier,
    ExecutionTrace,
    SideEffect,
    ToolError,
    WorkInProcessQuery,
    WorkInProcessResult,
    WorkInProcessSource,
    build_default_registry,
    get_work_in_process,
)

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 1_800_000_000, "end_sim_ticks": 3_600_000_000}
QUERY = WorkInProcessQuery.model_validate({"window": WINDOW})


class FakeTape:
    def __init__(self, units: list[str]) -> None:
        self.units = units
        self.asked: list[int] = []

    def units_in_system(self, at_sim_ticks: int) -> list[str]:
        self.asked.append(at_sim_ticks)
        return list(self.units)


def test_the_units_are_read_at_the_end_of_the_window_and_kept_in_order():
    tape = FakeTape(["plt-0007", "plt-0003", "plt-0011"])
    out = get_work_in_process(QUERY, source=tape)

    assert tape.asked == [3_600_000_000]
    assert out.as_of_sim_ticks == 3_600_000_000
    assert out.unit_ids == ("plt-0007", "plt-0003", "plt-0011")
    assert (out.total, out.truncated) == (3, False)


def test_a_line_that_holds_nothing_is_a_measured_zero_and_an_empty_list():
    out = get_work_in_process(QUERY, source=FakeTape([]))

    assert (out.total, out.unit_ids, out.truncated) == (0, (), False)


def test_a_line_that_holds_more_than_the_cap_lists_the_oldest_and_says_so():
    units = [f"plt-{n:04d}" for n in range(WORK_IN_PROCESS_LIST_CAP + 3)]
    out = get_work_in_process(QUERY, source=FakeTape(units))

    assert out.total == WORK_IN_PROCESS_LIST_CAP + 3
    assert out.unit_ids == tuple(units[:WORK_IN_PROCESS_LIST_CAP])
    assert out.truncated is True


def test_a_source_that_names_a_unit_twice_is_refused():
    """The total would count one unit as two."""
    with pytest.raises(ToolError, match=r"named \['plt-0003'\] more than once"):
        get_work_in_process(QUERY, source=FakeTape(["plt-0003", "plt-0007", "plt-0003"]))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"total": 5}, "lists 3 of 5 units and says truncated is False"),
        ({"total": 2}, "lists 3 of 2 units"),
        ({"truncated": True}, "says truncated is True"),
        ({"as_of_sim_ticks": 1_800_000_000}, "read at the end of the window"),
        ({"unit_ids": ["plt-0003", "plt-0003", "plt-0011"]}, "a unit is listed once"),
        ({"unit_ids": ["plt-0003", "", "plt-0011"]}, "a unit id is not empty"),
    ],
)
def test_a_result_that_contradicts_itself_cannot_be_built(change, message):
    held = get_work_in_process(QUERY, source=FakeTape(["plt-0007", "plt-0003", "plt-0011"]))
    with pytest.raises(ValidationError, match=message):
        WorkInProcessResult.model_validate({**held.model_dump(mode="json"), **change})


@pytest.mark.parametrize("bad", [{}, {"window": WINDOW, "limit": 5}, {"window": None}])
def test_the_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        WorkInProcessQuery.model_validate(bad)


def test_the_tool_is_registered_with_its_producer_and_not_without_it(repo_root):
    tape = FakeTape(["plt-0007"])
    assert isinstance(tape, WorkInProcessSource)

    bare = build_default_registry(metrics_path=repo_root / METRICS)
    held = build_default_registry(metrics_path=repo_root / METRICS, work_in_process=tape)

    assert GET_WORK_IN_PROCESS not in bare.names()
    assert held.spec(GET_WORK_IN_PROCESS) is GET_WORK_IN_PROCESS_SPEC
    assert GET_WORK_IN_PROCESS_SPEC.tier is AutonomyTier.L1
    assert GET_WORK_IN_PROCESS_SPEC.side_effects is SideEffect.NONE


def test_the_trace_holds_the_count_as_a_number_and_each_id_as_a_name(repo_root):
    registry = build_default_registry(
        metrics_path=repo_root / METRICS, work_in_process=FakeTape(["plt-0007", "plt-0003"])
    )
    trace = ExecutionTrace()
    trace.record_tool(
        registry.invoke(
            registry.bind(GET_WORK_IN_PROCESS, {"window": WINDOW}), tier=AutonomyTier.L1
        )
    )

    assert {n.path: n.value for n in trace.numerals()}["total"] == 2
    assert {"plt-0007", "plt-0003"} <= {name for _, name in trace.identifiers()}
