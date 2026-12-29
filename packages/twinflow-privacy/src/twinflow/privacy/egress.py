"""Whether an agent's action may leave: the destination first, then the text.

    guard = EgressGuard([
        Destination("https://api.internal.example", prefix=True),
        Destination("alerts@internal.example"),
    ])
    guard.check("http_post", "https://api.internal.example/v1/events", payload)

The flow policy in policy.py names a tool. A tool that takes an address can
still send to any address, so this names the addresses. An action to one that
is not listed is refused whatever it carries, because text no detector knows is
still private: a customer note has no pattern. An action to a listed one goes
ahead with its private values replaced, because a trusted address is a place
data may go and not a reason to send a password there.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from twinflow.privacy.boundary import Boundary
from twinflow.privacy.policy import Sink


@dataclass(frozen=True, slots=True)
class Destination:
    """One place an action may send to, compared character for character.

    With `prefix`, anything under the address matches too: under a directory
    when it ends with a slash, and otherwise only where a path, a query, or a
    fragment starts, so `https://api.example` does not admit
    `https://api.example.evil.test`. `tool` narrows it to one tool.
    """

    address: str
    prefix: bool = False
    tool: str | None = None

    def admits(self, tool: str, address: str) -> bool:
        if self.tool is not None and self.tool != tool:
            return False
        if address == self.address:
            return True
        if not self.prefix or not self.address or not address.startswith(self.address):
            return False
        rest = address[len(self.address) :]
        if not self.address.endswith("/") and rest[0] not in "/?#":
            return False
        # "/public/../secrets" starts with "/public/" and is not under it.
        return ".." not in unquote(unquote(rest)).replace("\\", "/").split("/")


@dataclass(frozen=True, slots=True)
class Verdict:
    """The answer about one action. `payload` is what may be sent, and is None
    when nothing may. `reason` never quotes the payload."""

    allowed: bool
    payload: Any
    redacted: bool
    reason: str


class EgressGuard:
    """Checks an action's destination against a list, then its payload against
    the boundary. With no destinations listed it refuses everything."""

    def __init__(
        self, destinations: Iterable[Destination], boundary: Boundary | None = None
    ) -> None:
        self.destinations = tuple(destinations)
        self.boundary = boundary or Boundary()

    def check(self, tool: str, address: str, payload: Any) -> Verdict:
        """Pass the conversation's own `boundary` to the guard and a value it
        holds is caught here in every encoding the residue scan reads."""
        if not any(d.admits(tool, address) for d in self.destinations):
            return Verdict(False, None, False, f"{tool} has no listed destination that matches")
        clean = self.boundary.release_tree(payload, Sink.tool(tool))
        redacted = clean != payload
        return Verdict(True, clean, redacted, "private text replaced" if redacted else "")


__all__ = ["Destination", "EgressGuard", "Verdict"]
