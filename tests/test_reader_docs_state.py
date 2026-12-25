"""The build state three reader pages give, held to the data of the tree.

`docs/reading-guide.md`, `docs/index.md`, and `ROADMAP.md` are written by
hand, and each states a count or a status the tree also holds as data: the
workspace members on disk, the design files, the status of each work
package in `roadmap.yaml`, the phase and the kind of each gate in
`gates.yaml`, and the tags. This file reads both sides and fails when a
page is behind.

The test of the tags is skipped in a checkout that has none, such as an
archive.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE = REPO_ROOT / "docs" / "reading-guide.md"
INDEX = REPO_ROOT / "docs" / "index.md"
ROADMAP = REPO_ROOT / "ROADMAP.md"
WORDS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
    "twenty-one",
    "twenty-two",
    "twenty-three",
    "twenty-four",
    "twenty-five",
    "twenty-six",
    "twenty-seven",
    "twenty-eight",
    "twenty-nine",
    "thirty",
]


#: ROADMAP.md names the causal phase by the requirement it delivers.
PHASE_LABELS = {"CAUSAL": "E30"}


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _rows(page: Path) -> list[list[str]]:
    return [
        _cells(line)
        for line in page.read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    ]


def _tags() -> list[str]:
    found = subprocess.run(
        ["git", "tag", "--list", "v*"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    return found.stdout.split()


def test_the_reading_guide_counts_the_workspace_members_on_disk():
    packages = sorted(
        path.parent.name for path in (REPO_ROOT / "packages").glob("*/pyproject.toml")
    )
    assert all(name.startswith("twinflow-") for name in packages)
    (row,) = [cells for cells in _rows(GUIDE) if cells[0] == "What installs"]

    counted = re.match(
        r"(\w+) workspace members, each alone: the (\w+) `twinflow-\*` packages", row[1]
    )

    assert counted is not None
    # The members are the packages and the one tool, `twinflow-roadmap`.
    assert (REPO_ROOT / "tools" / "roadmap" / "pyproject.toml").is_file()
    assert counted.group(1).lower() == WORDS[len(packages) + 1]
    assert counted.group(2) == WORDS[len(packages)]


def test_the_docs_index_lists_every_design_file_and_counts_them():
    files = sorted(path.name for path in (REPO_ROOT / "docs" / "design").glob("*.md"))
    text = INDEX.read_text(encoding="utf-8")
    listed = sorted(
        link
        for cells in _rows(INDEX)
        for link in re.findall(r"\]\(design/([A-Za-z-]+\.md)\)", cells[0])
        if cells[1] != "Read"
    )
    counted = re.search(r"(\w+) sections plus the doctrine", text)

    assert "DOCTRINE.md" in files
    assert sorted(set(listed)) == files
    assert counted is not None
    assert counted.group(1).lower() == WORDS[len(files) - 1]


def test_the_roadmap_phase_table_gives_each_phase_the_status_of_its_work_packages():
    plan = yaml.safe_load((REPO_ROOT / "roadmap.yaml").read_text(encoding="utf-8"))
    statuses: dict[str, set[str]] = {}
    for package in plan["work_packages"]:
        statuses.setdefault(package["phase"], set()).add(package["status"])
    table = {
        cells[0].split()[0]: cells[-1]
        for cells in _rows(ROADMAP)
        if len(cells) == 5 and cells[0].split()[0] in statuses
    }

    def status(phase: str) -> str:
        if statuses[phase] == {"done"}:
            return "done"
        return "in progress" if "done" in statuses[phase] else "not started"

    assert {"P0", "P1", "P2", "P3"} <= set(table)
    assert table == {phase: status(phase) for phase in table}


def test_every_gate_row_of_the_roadmap_gives_the_phase_and_kind_of_the_registry():
    gates = yaml.safe_load((REPO_ROOT / "gates.yaml").read_text(encoding="utf-8"))["gates"]
    kinds = {gate["kind"] for gate in gates.values()}
    # A gate row whose second cell is a phase: section 7 has several tables
    # of them, and the first also gives the kind.
    rows = {
        cells[0].strip("`"): cells
        for cells in _rows(ROADMAP)
        if cells[0].startswith("`VAL-GATE-") and re.fullmatch(r"[A-Za-z0-9-]{2,8}", cells[1])
    }

    assert len(rows) >= 60
    assert {gate: cells[1] for gate, cells in rows.items()} == {
        gate: PHASE_LABELS.get(gates[gate]["first_phase"], gates[gate]["first_phase"])
        for gate in rows
    }
    kinded = {gate: cells[2] for gate, cells in rows.items() if cells[2] in kinds}
    assert len(kinded) >= 16
    assert kinded == {gate: gates[gate]["kind"] for gate in kinded}
    # The row of section 2 gives the release the replay gate starts at.
    replay = gates["VAL-GATE-E1-001"]["assertion"]
    since = re.match(r"From (v\d+\.\d+\.\d+) onward", replay)
    assert since is not None
    (row,) = [
        cells for cells in _rows(ROADMAP) if len(cells) == 2 and cells[0] == "`VAL-GATE-E1-001`"
    ]
    assert row[1].startswith(f"From {since.group(1)} onward")


def test_the_reading_guide_names_every_tag():
    tags = _tags()
    if not tags:
        pytest.skip("this checkout has no tags")
    (row,) = [cells for cells in _rows(GUIDE) if cells[0] == "What is tagged"]

    assert [tag for tag in tags if tag not in row[1]] == []
