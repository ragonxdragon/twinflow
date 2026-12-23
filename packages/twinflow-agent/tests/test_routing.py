"""The context folder: the playbooks load into routes, and the table follows them.

Nothing here runs a pipeline. `test_answer.py` holds what a route does to a
plan, a repair, and an answer. These tests hold the folder to its own rules:
the shipped playbooks load, the routing table in `CONTEXT.md` is the one they
generate, and a folder that breaks a rule is refused with the file and the
rule named.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from twinflow.agent import (
    DESIGNED_TOOLS,
    MAX_PLAN_STEPS,
    AgentContext,
    ContextError,
    Route,
    routing_table,
)
from twinflow.agent.__main__ import run
from twinflow.agent.routing import context_page, table_in, with_table

PLAYBOOK = """---
title: A playbook
description: Questions of one kind.
route: {route}
tools: {tools}
max_steps: 2
---

# A playbook

## Plan

- Plan one step.

## Answer

- State the value.
"""


def folder(tmp_path: Path, **pages: str) -> Path:
    playbooks = tmp_path / "playbooks"
    playbooks.mkdir()
    for name, text in pages.items():
        (playbooks / f"{name}.md").write_text(text, encoding="utf-8")
    return tmp_path


def page(route: str, tools: str = "query_metric") -> str:
    return PLAYBOOK.format(route=route, tools=tools)


def test_the_shipped_context_loads_with_one_fallback_route():
    context = AgentContext.load()
    assert context.fallback.id == "general"
    assert [route.id for route in context.routes if route.is_fallback] == ["general"]
    assert {"single_value", "ranking", "what_if", "findings"} <= {r.id for r in context.routes}


def test_every_shipped_route_names_designed_tools_and_fits_a_plan():
    for route in AgentContext.load().routes:
        assert set(route.tools) <= set(DESIGNED_TOOLS), route.id
        assert route.max_steps <= MAX_PLAN_STEPS, route.id


def test_the_routing_table_in_context_md_is_the_one_the_playbooks_generate():
    """A stale table is fixed with `python -m twinflow.agent routes --write`."""
    shipped = context_page().read_text(encoding="utf-8")
    assert table_in(shipped) == routing_table(AgentContext.load())


def test_the_routes_command_prints_the_table():
    status, text = run(["routes"])
    assert status == 0
    assert text == routing_table(AgentContext.load())


def test_writing_the_table_changes_nothing_outside_the_markers():
    before = "# Page\n\n<!-- routes:begin -->\nold\n<!-- routes:end -->\n\nAfter.\n"
    after = with_table(before, "| new |")
    assert table_in(after) == "| new |"
    assert after.startswith("# Page\n\n<!-- routes:begin -->") and after.endswith("\n\nAfter.\n")


def test_a_route_is_offered_only_when_the_registry_holds_its_tools():
    context = AgentContext.load()
    offered = {route.id for route in context.offered(("query_metric",))}
    assert offered == {"general", "ranking", "single_value", "top_member"}


def test_the_fallback_plans_over_every_registered_tool_in_registry_order():
    context = AgentContext.load()
    held = ("run_whatif", "query_metric")
    assert context.fallback.tools_among(held) == held
    assert context.get("single_value").tools_among(held) == ("query_metric",)


def test_a_folder_with_the_same_layout_loads_the_same_way(tmp_path):
    root = folder(tmp_path, counts=page("counts"), rest=page("rest", "all"))
    context = AgentContext.load(root)
    counts = context.get("counts")
    assert counts == Route(
        id="counts",
        when="Questions of one kind.",
        tools=("query_metric",),
        max_steps=2,
        plan="- Plan one step.",
        answer="- State the value.",
    )
    assert context.fallback.id == "rest"


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ({"a": page("a")}, "exactly one route declares `tools: all`"),
        ({"a": page("a", "all"), "b": page("b", "all")}, "this folder has 2: a, b"),
        ({"a": page("b", "all")}, "a playbook is named for its route"),
        ({"a": "# No front matter\n"}, "a playbook opens with front matter"),
        ({"a": "---\nroute: a\n"}, "the front matter never closes"),
        ({"a": page("a", "all").replace("max_steps: 2\n", "")}, "has no max_steps"),
        ({"a": page("a", "all").replace("max_steps: 2", "max_steps: two")}, "is not a number"),
        ({"a": page("a", "all").replace("- State the value.", "")}, "no text under ## Answer"),
        ({"a": page("a", "all").replace("tools: all", "tools: ,")}, "tools names a tool"),
        ({"a": page("a", "all").replace("max_steps: 2", "max_steps: 0")}, "a.md: max_steps: "),
        (
            {"a": page("a", "all").replace("tools: all", "tools: all\nchoose: route")},
            "a.md: choose: ",
        ),
    ],
)
def test_a_folder_that_breaks_a_rule_is_refused_naming_it(tmp_path, pages, message):
    with pytest.raises(ContextError, match=message):
        AgentContext.load(folder(tmp_path, **pages))


def test_a_folder_with_no_playbook_is_refused(tmp_path):
    with pytest.raises(ContextError, match="has no playbooks folder"):
        AgentContext.load(tmp_path)
    (tmp_path / "playbooks").mkdir()
    with pytest.raises(ContextError, match="holds no playbook"):
        AgentContext.load(tmp_path)


def test_an_unknown_route_is_refused_by_name():
    with pytest.raises(ContextError, match="no route is named 'nope'"):
        AgentContext.load().get("nope")


def test_a_playbook_may_give_an_example_and_ask_for_the_metric_first(tmp_path):
    extra = "max_steps: 2\nchoose: metric\nexample: How many pallets came in?"
    first = page("counts").replace("max_steps: 2", extra)
    context = AgentContext.load(folder(tmp_path, counts=first, rest=page("rest", "all")))
    assert context.get("counts").choose == ("metric",)
    assert context.get("counts").example == "How many pallets came in?"
    assert context.get("rest").choose == () and context.get("rest").example is None
    counts = next(row for row in routing_table(context).split("\n") if row.startswith("| `counts`"))
    assert [cell.strip() for cell in counts.strip("|").split("|")] == [
        "`counts`",
        "Questions of one kind.",
        "`query_metric`",
        "2",
        "metric",
    ]


def test_a_playbook_may_name_the_words_a_question_has_to_say(tmp_path):
    """A route for the bottleneck took questions for one station's
    utilization, and the wording of its description could not hold them off.
    `says` is a rule a program applies: the route fits a question that says
    one of its words, and no other."""
    named = page("limits").replace("max_steps: 2", "max_steps: 2\nsays: bottleneck, constraint")
    context = AgentContext.load(folder(tmp_path, limits=named, rest=page("rest", "all")))
    limits, rest = context.get("limits"), context.get("rest")

    assert limits.says == ("bottleneck", "constraint")
    for question in (
        "Where is the bottleneck?",
        "Which stations are BOTTLENECKS today?",
        "What is the constraint on the line?",
    ):
        assert limits.fits(question), question
    for question in (
        "What was the utilization of station putaway-01?",
        "Is the line unconstrained?",
    ):
        assert not limits.fits(question), question
    assert rest.says == () and rest.fits("What was the utilization of station putaway-01?")


def test_the_shipped_bottleneck_route_fits_a_question_that_says_the_word():
    route = AgentContext.load().get("bottleneck")
    assert route.fits("Where is the bottleneck, and how sure are the detectors?")
    assert not route.fits("What was the utilization of station putaway-01 over the shift?")


def test_every_row_of_the_routing_table_is_one_width():
    """The Markdown lint holds a table to aligned columns, and the table is
    generated, so the generator pads it."""
    rows = routing_table(AgentContext.load()).split("\n")
    assert len({len(row) for row in rows}) == 1
    assert {row.count("|") for row in rows} == {6}


def test_every_shipped_route_gives_the_router_an_example():
    for route in AgentContext.load().routes:
        assert route.example, route.id
