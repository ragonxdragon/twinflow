"""The full-suite path filter of E27 covers every AI-layer distribution.

docs/design/ai-layer.md section 5.14 says every distribution in the section 2
package table is either in configs/evals/scoring_paths.yaml or listed there as
accuracy-neutral with a reason, so a new package cannot quietly escape scoring.
The table is read from the design document rather than copied here, because a
copy would be the list that drifts.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DESIGN = REPO_ROOT / "docs" / "design" / "ai-layer.md"
FILTER = REPO_ROOT / "configs" / "evals" / "scoring_paths.yaml"


def _section_two_distributions() -> list[str]:
    text = DESIGN.read_text(encoding="utf-8")
    section = text.split("## 2. Packages", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^\|\s*`(twinflow-[a-z-]+)`\s*\|", section, flags=re.MULTILINE)


def _filter() -> dict:
    return yaml.safe_load(FILTER.read_text(encoding="utf-8"))


def _scored(name: str, patterns: list[str]) -> bool:
    probe = f"packages/{name}/src/module.py"
    return any(fnmatch.fnmatch(probe, pattern) for pattern in patterns)


def test_the_section_two_table_is_read():
    """A parser that finds nothing would pass the coverage test below vacuously."""
    names = _section_two_distributions()
    assert "twinflow-evals" in names
    assert len(names) >= 10


def test_scoring_paths_cover_ai_packages():
    document = _filter()
    patterns = document["scored"]
    neutral = document["accuracy_neutral"]
    escaped = [
        name
        for name in _section_two_distributions()
        if not _scored(name, patterns) and name not in neutral
    ]
    assert escaped == [], f"neither scored nor declared accuracy-neutral: {escaped}"


def test_a_neutral_package_states_its_reason_and_is_not_also_scored():
    document = _filter()
    for name, reason in document["accuracy_neutral"].items():
        assert isinstance(reason, str) and len(reason.split()) >= 8, name
        assert not _scored(name, document["scored"]), name


def test_the_paths_section_five_fourteen_names_are_scored():
    patterns = _filter()["scored"]
    for name in (
        "twinflow-accuracy",
        "twinflow-agent",
        "twinflow-semantics",
        "twinflow-evals",
        "twinflow-finops",
    ):
        assert _scored(name, patterns), name
    assert any(fnmatch.fnmatch("configs/evals/core.yaml", p) for p in patterns)
