"""The subject table of docs/compatibility.md, held to the registry of each tag.

Section 4 of that page says every cell is read from a tag or from the tree.
This file reads the same sources: `schemas/registry.yaml` on disk for the
last column, and `git show <tag>:schemas/registry.yaml` for the column of
each release. A subject with no row, a tag with no column, or a cell that
disagrees fails here.

A checkout with no tags, such as an archive, still holds the table to the
`since` of each subject: a subject is absent from a release older than the
one that added it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = REPO_ROOT / "docs" / "compatibility.md"
REGISTRY = REPO_ROOT / "schemas" / "registry.yaml"
UNRELEASED = "Unreleased"
ABSENT = "absent"


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _table(first_header: str) -> tuple[list[str], list[list[str]]]:
    """The header and the rows of the table of the page whose first header cell is given."""
    lines = PAGE.read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith(f"| {first_header} "))
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        rows.append(_cells(line))
    return _cells(lines[start]), rows


def _current(registry: dict) -> dict[str, tuple[str, str]]:
    """The current version of each subject of a registry, and the release that added it."""
    found = {}
    for subject, entry in registry["subjects"].items():
        (current,) = [one for one in entry["versions"] if one["status"] == "current"]
        found[subject] = (current["version"], current["since"])
    return found


def _release(name: str) -> tuple[int, ...]:
    return tuple(int(part) for part in name.lstrip("v").split("."))


def _git(*args: str) -> str | None:
    """What a git command prints, or None where git or the object is not there."""
    try:
        done = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def _tags() -> list[str]:
    """The release tags of the checkout, oldest first. Empty where there are none."""
    listed = _git("tag", "--list", "v[0-9]*") or ""
    tags = [tag for tag in listed.split() if re.fullmatch(r"v\d+\.\d+\.\d+", tag)]
    return sorted(tags, key=_release)


def _subject_table() -> tuple[list[str], dict[str, list[str]]]:
    header, rows = _table("Subject")
    return header[1:], {row[0].strip("`"): row[1:] for row in rows}


def test_the_table_has_a_row_for_each_subject_of_the_registry_in_its_order():
    _, rows = _subject_table()
    registry = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))

    assert list(rows) == list(registry["subjects"])


def test_the_last_column_is_the_current_version_of_each_subject_in_the_tree():
    columns, rows = _subject_table()
    registry = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))

    assert columns[-1] == UNRELEASED
    assert {subject: cells[-1] for subject, cells in rows.items()} == {
        subject: version for subject, (version, _) in _current(registry).items()
    }


def test_a_subject_is_absent_from_every_release_older_than_the_one_that_added_it():
    columns, rows = _subject_table()
    registry = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))

    for subject, (version, since) in _current(registry).items():
        expected = [
            version if _release(since) <= _release(column) else ABSENT for column in columns[:-1]
        ]
        assert rows[subject][:-1] == expected, subject


def test_the_page_has_a_column_and_a_row_for_each_tag_and_names_them():
    tags = _tags()
    if not tags:
        pytest.skip("this checkout has no release tags to hold the columns to")
    columns, _ = _subject_table()
    _, releases = _table("Release")
    page = PAGE.read_text(encoding="utf-8")
    sentence = page[page.index("There are ") : page.index("is unreleased.")]

    assert columns == [*tags, UNRELEASED]
    assert [row[0] for row in releases] == [*tags, UNRELEASED]
    assert re.findall(r"`(v\d+\.\d+\.\d+)`", sentence) == [*tags, tags[-1]]


def test_each_release_column_is_the_registry_of_its_tag():
    tags = _tags()
    if not tags:
        pytest.skip("this checkout has no release tags to read a registry from")
    columns, rows = _subject_table()

    for tag in tags:
        shown = _git("show", f"{tag}:schemas/registry.yaml")
        assert shown is not None, tag
        at_tag = {
            subject: version for subject, (version, _) in _current(yaml.safe_load(shown)).items()
        }
        column = columns.index(tag)
        assert {subject: cells[column] for subject, cells in rows.items()} == {
            subject: at_tag.get(subject, ABSENT) for subject in rows
        }, tag
        # A subject a tag holds is one the tree still holds: none is deleted.
        assert set(at_tag) <= set(rows), tag
