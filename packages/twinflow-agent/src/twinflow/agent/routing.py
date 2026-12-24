"""The context folder: what the planner reads before it plans.

A question is sorted into one route before any tool is planned. A route names
the tools that kind of question needs, the most steps its plan may hold, and
the playbook the planner and the composer are shown. The plan schema then holds
only the route's tools, so a question about one number cannot be planned as a
what-if, and the prompt holds one short playbook in place of every rule for
every kind of question. A small model follows six lines it was just shown. It
does not follow sixty.

The folder is `context/` beside this module, in two layers:

    CONTEXT.md           the routing table, one row per route
    playbooks/<id>.md    one route: front matter, then `## Plan` and `## Answer`

A playbook's front matter is the route's declaration:

    route        the route's id
    description  one sentence saying which questions take this route
    tools        the tools the route plans over, or `all`
    max_steps    the most steps a plan on this route may hold
    example      optional. One question that takes this route, shown to the
                 router beside the description
    choose       optional. What the pipeline settles in a call of its own
                 before the plan, as a comma-separated list. `metric` is the
                 one metric the question asks for. `window` is the part of
                 the run the question asks about
    says         optional. Words, as a comma-separated list. The route is
                 offered only for a question that says one of them

`description` and `example` are what the router is shown, so they are written
for the model that sorts the question and not for a reader browsing the folder.
An example is a question of that kind about some other facility. It is never a
question from the eval suite, which would be answering the test in the prompt. Exactly one route
declares `tools: all`. It is the fallback: the route a question takes when no
other fits, and the route the pipeline takes when the router's own answer does
not validate.

`says` is for a route whose questions are known by a word, such as the
bottleneck. A small model sent a question for one station's utilization to the
bottleneck route, and no wording of the description held it off without sending
some other question astray. A word is a rule a program applies, so the route is
left out of the list the router reads when the question says none of its words.

The table in `CONTEXT.md` is generated from the playbooks (`routing_table`),
and a test holds the file to it, so a route is added or changed in one place.

The front matter is read by a parser that knows `key: value` lines and nothing
else. The files are this package's own, their shape is fixed, and a YAML
library would be a dependency for the sake of a few keys.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

#: The `tools` value of the fallback route: every tool the registry holds.
ALL_TOOLS = "all"

#: What a route may have settled in a call of its own before the plan.
Choice = Literal["metric", "window"]

#: The markers `CONTEXT.md` keeps its generated table between.
TABLE_BEGIN = "<!-- routes:begin -->"
TABLE_END = "<!-- routes:end -->"

_FENCE = "---"
_SECTION = re.compile(r"^## +(?P<name>.+?) *$", re.MULTILINE)


class ContextError(ValueError):
    """The context folder is not one a pipeline can route by."""


class Route(BaseModel):
    """One kind of question: its tools, its plan bound, and its playbook.

    `tools` empty means every tool the registry holds, which is the fallback
    route. `plan` is shown to the planner and to a step repair. `answer` is
    shown to the composer. `choose` names what the pipeline settles in calls
    of their own before it plans, in the order the playbook lists them.
    `says` is the words a question has to say one of for the route to fit it,
    and empty means any question fits.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    when: str = Field(min_length=1)
    tools: tuple[str, ...]
    max_steps: int = Field(ge=1)
    plan: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    choose: tuple[Choice, ...] = ()
    example: str | None = Field(default=None, min_length=1)
    says: tuple[str, ...] = ()

    @property
    def is_fallback(self) -> bool:
        return not self.tools

    def fits(self, question: str) -> bool:
        """True when the question says one of the route's words, or the route
        names none. A word matches where it starts a word of the question, in
        any case, so `bottleneck` matches `Bottlenecks`."""
        if not self.says:
            return True
        return any(
            re.search(rf"\b{re.escape(word)}", question, re.IGNORECASE) for word in self.says
        )

    def tools_among(self, registered: Sequence[str]) -> tuple[str, ...]:
        """The tools this route plans over, in the registry's order."""
        if self.is_fallback:
            return tuple(registered)
        return tuple(name for name in registered if name in self.tools)

    def offered_by(self, registered: Sequence[str]) -> bool:
        """True when the registry holds every tool the route names. A route
        missing one is not offered: its playbook would describe a call the
        planner cannot make."""
        return all(name in registered for name in self.tools)


class AgentContext:
    """The routes a pipeline sorts questions into.

        context = AgentContext.load()
        pipeline = AnswerPipeline(registry=registry, adapter=adapter, context=context)

    `load()` reads the folder this package ships. `load(folder)` reads another
    with the same layout, which is how a deployment adds a route for a tool of
    its own.
    """

    def __init__(self, routes: Iterable[Route]) -> None:
        self._routes = tuple(sorted(routes, key=lambda route: route.id))
        ids = [route.id for route in self._routes]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            raise ContextError(f"route ids are declared twice: {', '.join(repeated)}")
        fallbacks = [route.id for route in self._routes if route.is_fallback]
        if len(fallbacks) != 1:
            raise ContextError(
                f"exactly one route declares `tools: {ALL_TOOLS}` and is the fallback; "
                f"this folder has {len(fallbacks)}: {', '.join(fallbacks) or 'none'}"
            )
        self._fallback = next(route for route in self._routes if route.is_fallback)

    @classmethod
    def load(cls, folder: Path | Traversable | None = None) -> AgentContext:
        root = files("twinflow.agent") / "context" if folder is None else folder
        playbooks = root / "playbooks"
        if not playbooks.is_dir():
            raise ContextError(f"{root} has no playbooks folder")
        pages = sorted(
            (page for page in playbooks.iterdir() if page.name.endswith(".md")),
            key=lambda page: page.name,
        )
        if not pages:
            raise ContextError(f"{playbooks} holds no playbook")
        return cls(_route(page.name, page.read_text(encoding="utf-8")) for page in pages)

    @property
    def routes(self) -> tuple[Route, ...]:
        return self._routes

    @property
    def fallback(self) -> Route:
        return self._fallback

    def get(self, route_id: str) -> Route:
        for route in self._routes:
            if route.id == route_id:
                return route
        raise ContextError(f"no route is named {route_id!r}")

    def offered(self, registered: Sequence[str]) -> tuple[Route, ...]:
        """The routes a registry can serve, the fallback among them."""
        return tuple(route for route in self._routes if route.offered_by(registered))


def routing_table(context: AgentContext) -> str:
    """The routing table as `CONTEXT.md` holds it, one row per route."""
    rows = [("Route", "Questions that take it", "Tools", "Most steps", "Chosen first")]
    for route in context.routes:
        tools = ", ".join(f"`{name}`" for name in route.tools) or "every registered tool"
        first = ", ".join(route.choose) or "nothing"
        rows.append((f"`{route.id}`", route.when, tools, str(route.max_steps), first))
    # Padded to one width a column, which is the table style the Markdown lint holds.
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    rows.insert(1, tuple("-" * width for width in widths))
    return "\n".join(
        "| " + " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)) + " |"
        for row in rows
    )


def table_in(page: str) -> str:
    """The generated table a `CONTEXT.md` text holds between its markers."""
    begin, end = _table_span(page)
    return page[begin:end].replace("\r\n", "\n").strip()


def with_table(page: str, table: str) -> str:
    """A `CONTEXT.md` text with `table` between its markers."""
    begin, end = _table_span(page)
    return f"{page[:begin]}\n\n{table}\n\n{page[end:]}"


def context_page() -> Traversable:
    """The `CONTEXT.md` this package ships."""
    return files("twinflow.agent") / "context" / "CONTEXT.md"


def _table_span(page: str) -> tuple[int, int]:
    try:
        begin = page.index(TABLE_BEGIN) + len(TABLE_BEGIN)
        end = page.index(TABLE_END, begin)
    except ValueError:
        raise ContextError(
            f"CONTEXT.md keeps its routing table between {TABLE_BEGIN} and {TABLE_END}"
        ) from None
    return begin, end


# --------------------------------------------------------------------------
# internals
# --------------------------------------------------------------------------


def _route(name: str, text: str) -> Route:
    matter, body = _split(name, text.replace("\r\n", "\n"))
    missing = sorted({"route", "description", "tools", "max_steps"} - set(matter))
    if missing:
        raise ContextError(f"{name}: the front matter has no {', '.join(missing)}")
    if matter["route"] != name.removesuffix(".md"):
        raise ContextError(
            f"{name}: declares route {matter['route']!r}; a playbook is named for its route"
        )
    try:
        max_steps = int(matter["max_steps"])
    except ValueError:
        raise ContextError(f"{name}: max_steps {matter['max_steps']!r} is not a number") from None
    sections = _sections(body)
    absent = [section for section in ("Plan", "Answer") if not sections.get(section)]
    if absent:
        raise ContextError(f"{name}: no text under {' or '.join('## ' + s for s in absent)}")
    try:
        return Route(
            id=matter["route"],
            when=matter["description"],
            tools=_tools(name, matter["tools"]),
            max_steps=max_steps,
            plan=sections["Plan"],
            answer=sections["Answer"],
            choose=_listed(matter.get("choose", "")),  # ty: ignore[invalid-argument-type]
            example=matter.get("example"),
            says=_listed(matter.get("says", "")),
        )
    except ValidationError as error:
        problem = error.errors()[0]
        where = str(problem["loc"][0])
        raise ContextError(f"{name}: {where}: {problem['msg']}") from None


def _split(name: str, text: str) -> tuple[dict[str, str], str]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != _FENCE:
        raise ContextError(f"{name}: a playbook opens with front matter")
    matter: dict[str, str] = {}
    for number, line in enumerate(lines[1:], start=1):
        if line.strip() == _FENCE:
            return matter, "\n".join(lines[number + 1 :])
        if not line.strip():
            continue
        key, colon, value = line.partition(":")
        if not colon or not key.strip():
            raise ContextError(f"{name}: front matter line {number} is not `key: value`")
        matter[key.strip()] = value.strip().strip("\"'")
    raise ContextError(f"{name}: the front matter never closes")


def _sections(body: str) -> dict[str, str]:
    found: dict[str, str] = {}
    marks = list(_SECTION.finditer(body))
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        found[mark.group("name")] = body[mark.end() : end].strip()
    return found


def _listed(declared: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in declared.split(",") if item.strip())


def _tools(name: str, declared: str) -> tuple[str, ...]:
    if declared == ALL_TOOLS:
        return ()
    tools = _listed(declared)
    if not tools:
        raise ContextError(f"{name}: tools names a tool, or is `{ALL_TOOLS}`")
    return tools
