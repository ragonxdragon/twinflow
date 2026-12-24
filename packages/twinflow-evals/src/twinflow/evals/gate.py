"""Gate VAL-GATE-AGT-001: the eval suite at a tag, and its figures in the release notes.

The gate has three clauses, and each has a check here or in the test that
names this module:

- The suite runs at every tag. A tag has no model, so the run is a replay of
  the published cassette, and `gate_problems` holds the published run to it.
  The published figures are then the scores of the recorded answers at the
  tagged commit, not figures carried over from an earlier one.
- Accuracy and the abstention rate are in the release notes. `release_notes`
  writes them from the run document, and the release workflow appends its
  output to the notes of the tag.
- Accuracy above the abstention threshold is at least the target. The figure
  is `conditional_accuracy_above_threshold`: accuracy on the test-split
  questions the fitted policy answers. A policy that answers nothing has no
  such accuracy, and the gate fails on it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["GATE_KEYS", "gate_problems", "release_notes"]

#: The fields of a run document that a replay of its cassette reproduces. The
#: commit, the dates, and the transport are the replay's own.
GATE_KEYS = ("suite", "suite_version", "selection", "seed", "n_cases", "model_ids", "metrics")

_ABOVE_THRESHOLD = "conditional_accuracy_above_threshold"

_NOTED = (
    ("agent_eval_accuracy", "Eval-suite accuracy"),
    ("calibrated_abstention_rate", "Abstention under the calibrated policy"),
    (_ABOVE_THRESHOLD, "Accuracy on the questions the policy answers"),
    ("grounding_pass_rate", "Grounding pass"),
    ("retry_resolution_rate", "Retry resolution"),
)


def gate_problems(
    published: Mapping[str, Any], replayed: Mapping[str, Any], *, target: float
) -> list[str]:
    """Every reason the published run fails the gate. An empty list passes.

    `published` is the committed run document and `replayed` is the document a
    replay of the committed cassette writes at this commit.
    """
    problems = []
    if published.get("selection") != "full":
        problems.append(
            f"the published run is the {published.get('selection')!r} selection, and the gate "
            "reads the full suite"
        )
    problems.extend(
        f"the published run and a replay of its cassette differ in `{key}`"
        for key in GATE_KEYS
        if published.get(key) != replayed.get(key)
    )
    rate = replayed.get("metrics", {}).get(_ABOVE_THRESHOLD)
    if not rate or not rate["denominator"] or rate["value"] is None:
        problems.append(
            "the fitted policy answers no question of the test split, so the run has no "
            "accuracy above the abstention threshold"
        )
    elif rate["value"] < target:
        problems.append(
            f"accuracy above the abstention threshold is {round(rate['value'], 4)!r} "
            f"({rate['numerator']} of {rate['denominator']}), below the {target!r} the gate "
            "asks for"
        )
    return problems


def release_notes(document: Mapping[str, Any]) -> str:
    """The eval paragraph of a tag's release notes, as Markdown.

    It names the suite, the model, and the commit of the run, then gives each
    rate with its count. A rate with nothing in its denominator is printed as
    not measured, never as zero.
    """
    models = ", ".join(f"`{model}`" for model in document["model_ids"]) or "no named model"
    commit = str(document.get("commit") or "unknown")[:7]
    lines = [
        f"The agent eval suite `{document['suite']}` {document['suite_version']}, "
        f"{document['selection']} selection: {document['n_cases']} questions answered by "
        f"{models} at commit `{commit}`.",
        "",
    ]
    for name, label in _NOTED:
        rate = document["metrics"][name]
        if rate["value"] is None:
            lines.append(f"- {label} is not measured: no answer counts toward it.")
        else:
            lines.append(
                f"- {label} is {round(rate['value'], 4)!r}, which is {rate['numerator']} of "
                f"{rate['denominator']}."
            )
    return "\n".join(lines) + "\n"
