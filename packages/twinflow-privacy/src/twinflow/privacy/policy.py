"""Where private text may go: origins, sinks, and the flow policy between them.

A value is admitted once, from one or more origins, and leaves through sinks.
The policy is a table of (class, origin, sink) to a decision, read top to bottom,
first match wins. It encodes one idea: data stays inside the boundary the user
drew, so text the user typed may come back to that user, and nothing else
leaves in the clear unless a rule names the place it may go.

    Origin      where the value came from
    Sink        where text is about to go
    Decision    REHYDRATE  the real value goes out
                MASK  all but the last four characters are starred out
                PLACEHOLDER  the token goes out, the value stays in the vault
                BLOCK  the whole emission is refused

The defaults:

    model       PLACEHOLDER for everything. The model never sees a value.
    reply       REHYDRATE what the user typed, with two exceptions. A card,
                SSN, IBAN, or national id comes back MASKED, the way a statement prints it,
                and a credential or secret not at all: the boundary does not
                echo those even to their owner.
                PLACEHOLDER for anything retrieved, returned by a tool, or made
                up by the model.
    tool        BLOCK. A placeholder in a tool argument is the model moving
                private data toward a place nobody chose. A rule can allow one
                class from one origin into one named tool.
    log         PLACEHOLDER. Logs, traces, and audit records never hold a value.
    artifact    PLACEHOLDER. A file written for a reader is a log with a name.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from twinflow.privacy.detectors import DataClass


class Origin(StrEnum):
    """Where an admitted value entered."""

    USER_PROMPT = "user_prompt"
    RETRIEVED = "retrieved"
    TOOL_RESULT = "tool_result"
    MODEL_GENERATED = "model_generated"
    DECLARED = "declared"


class SinkKind(StrEnum):
    MODEL = "model"
    REPLY = "reply"
    TOOL = "tool"
    LOG = "log"
    ARTIFACT = "artifact"


@dataclass(frozen=True, slots=True)
class Sink:
    """One place text goes. `name` narrows a tool sink to one tool."""

    kind: SinkKind
    name: str | None = None

    @classmethod
    def model(cls) -> Sink:
        return cls(SinkKind.MODEL)

    @classmethod
    def reply(cls) -> Sink:
        return cls(SinkKind.REPLY)

    @classmethod
    def tool(cls, name: str) -> Sink:
        return cls(SinkKind.TOOL, name)

    @classmethod
    def log(cls) -> Sink:
        return cls(SinkKind.LOG)

    @classmethod
    def artifact(cls, name: str | None = None) -> Sink:
        return cls(SinkKind.ARTIFACT, name)

    def __str__(self) -> str:
        return self.kind.value if self.name is None else f"{self.kind.value}:{self.name}"


class Decision(StrEnum):
    REHYDRATE = "rehydrate"
    MASK = "mask"
    PLACEHOLDER = "placeholder"
    BLOCK = "block"


#: Classes the reply never echoes, whoever typed them.
NEVER_ECHOED = frozenset({DataClass.CREDENTIAL, DataClass.SECRET})

#: Classes the reply echoes to their owner masked to the last four characters.
MASKED_ON_ECHO = frozenset({DataClass.CARD, DataClass.SSN, DataClass.IBAN, DataClass.NATIONAL_ID})


@dataclass(frozen=True, slots=True)
class Rule:
    """One row. None in a field matches anything."""

    decision: Decision
    sink: SinkKind
    cls: DataClass | None = None
    origin: Origin | None = None
    sink_name: str | None = None

    def matches(self, cls: DataClass, origins: frozenset[Origin], sink: Sink) -> bool:
        if self.sink is not sink.kind:
            return False
        if self.sink_name is not None and self.sink_name != sink.name:
            return False
        if self.cls is not None and self.cls is not cls:
            return False
        return self.origin is None or self.origin in origins


def _defaults() -> tuple[Rule, ...]:
    rules = [Rule(Decision.PLACEHOLDER, SinkKind.MODEL)]
    rules += [Rule(Decision.PLACEHOLDER, SinkKind.REPLY, cls=c) for c in sorted(NEVER_ECHOED)]
    rules += [
        Rule(Decision.MASK, SinkKind.REPLY, cls=c, origin=Origin.USER_PROMPT)
        for c in sorted(MASKED_ON_ECHO)
    ]
    rules += [
        Rule(Decision.REHYDRATE, SinkKind.REPLY, origin=Origin.USER_PROMPT),
        Rule(Decision.PLACEHOLDER, SinkKind.REPLY),
        Rule(Decision.BLOCK, SinkKind.TOOL),
        Rule(Decision.PLACEHOLDER, SinkKind.LOG),
        Rule(Decision.PLACEHOLDER, SinkKind.ARTIFACT),
    ]
    return tuple(rules)


@dataclass(frozen=True)
class FlowPolicy:
    """The ordered rule table. `allow` puts a rule ahead of the defaults, so a
    caller widens the boundary one named flow at a time and never by editing a
    default.

        policy = FlowPolicy().allow(
            DataClass.EMAIL, Origin.USER_PROMPT, Sink.tool("send_report")
        )
    """

    rules: tuple[Rule, ...] = field(default_factory=_defaults)

    def allow(self, cls: DataClass, origin: Origin, sink: Sink) -> FlowPolicy:
        """Let one class from one origin go to one sink in the clear. A
        credential cannot be allowed into the model or a log."""
        if sink.kind in {SinkKind.MODEL, SinkKind.LOG} and cls in NEVER_ECHOED:
            raise ValueError(f"a {cls} is never released to the {sink.kind}")
        rule = Rule(Decision.REHYDRATE, sink.kind, cls=cls, origin=origin, sink_name=sink.name)
        return FlowPolicy((rule, *self.rules))

    def with_rules(self, rules: Iterable[Rule]) -> FlowPolicy:
        return FlowPolicy((*tuple(rules), *self.rules))

    def decide(self, cls: DataClass, origins: frozenset[Origin], sink: Sink) -> Decision:
        for rule in self.rules:
            if rule.matches(cls, origins, sink):
                return rule.decision
        return Decision.BLOCK
