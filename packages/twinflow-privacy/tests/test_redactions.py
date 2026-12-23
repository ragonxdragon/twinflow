"""The published expected redactions, configs/leakbench/redactions.yaml.

The file is the test set a reader can run against any other redactor: text in,
the text that should come out. Each line here is one case, so a detector change
that alters any expected output names the line it broke.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from twinflow.privacy import Boundary, Origin

SET = Path(__file__).resolve().parents[3] / "configs" / "leakbench" / "redactions.yaml"
CASES = yaml.safe_load(SET.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["text"][:40] for c in CASES])
def test_admission_produces_the_published_redaction(case):
    boundary = Boundary()
    for name in case.get("declare", ()):
        boundary.declare(name)
    assert boundary.admit(case["text"], Origin.USER_PROMPT) == case["expected"]


def test_the_set_holds_both_private_text_and_lookalikes():
    changed = [c for c in CASES if c["text"] != c["expected"]]
    unchanged = [c for c in CASES if c["text"] == c["expected"]]
    assert len(changed) >= 10
    assert len(unchanged) >= 4
