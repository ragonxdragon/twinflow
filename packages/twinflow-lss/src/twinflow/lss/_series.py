"""Shape checks for the two input layouts the charts and studies accept.

Private to twinflow.lss. A chart over individuals takes a flat sequence of
numbers; a chart over subgroups takes a sequence of sequences. The public
signatures accept either, and these two functions are where the layout is
checked, so a caller who passes the wrong shape gets an error naming it rather
than a ``TypeError`` from deep inside a list comprehension.
"""

from __future__ import annotations

from collections.abc import Sequence

from twinflow.lss.errors import LssError


def flat(series: Sequence[float] | Sequence[Sequence[float]]) -> list[float]:
    """Every entry of a flat series as a float; a nested entry is an error."""
    values: list[float] = []
    for entry in series:
        if isinstance(entry, Sequence):
            raise LssError("expected a flat sequence of numbers, found a nested sequence")
        values.append(float(entry))
    return values


def nested(series: Sequence[float] | Sequence[Sequence[float]]) -> list[list[float]]:
    """Every subgroup of a nested series as a list of floats; a bare number is an error."""
    groups: list[list[float]] = []
    for entry in series:
        if isinstance(entry, (int, float)):
            raise LssError("expected a sequence of subgroups, found a bare number")
        groups.append([float(value) for value in entry])
    return groups
