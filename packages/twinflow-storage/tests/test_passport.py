"""Requirement E10a: the passport fields, named against Regulation (EU) 2024/1781.

The names live in three places: the code, the table of design section 5.17, and
the table of this package's README. The tests read the two tables back. They
also read the payloads of the design, so a field cannot name a genealogy record
or a key that the design does not have.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from twinflow.storage import (
    ESPR_ELEMENTS,
    PASSPORT_FIELDS,
    PassportField,
    PassportGroup,
    TermMatch,
    elements_without_a_field,
    fields_from_record,
    fields_named_by,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DESIGN = REPO_ROOT / "docs" / "design" / "production-quality.md"
README = Path(__file__).resolve().parents[1] / "README.md"
in_repository = pytest.mark.skipif(not DESIGN.is_file(), reason="installed without the repository")

#: How the table of 5.17 writes each field, where it is not the name with spaces.
IN_THE_DESIGN = {
    "digital_link_uri": "Digital Link URI",
    "gtin": "GTIN",
    "manufacturer_gln": "manufacturer GLN",
    "facility_gln": "facility GLN",
    "substances_of_concern": "substances-of-concern flags",
    "cradle_to_gate_kgco2e": "cradle-to-gate kgCO2e",
    "spare_part_item_ids": "spare-part item ids",
    "recycled_content_fraction": "recycled-content fraction",
    "coa_ref": "CoA reference",
    "inspection_severity": "inspection severity at release",
    "open_ncr_refs": "open NCR references",
    "custody_transfers": "custody transfers with signing parties",
    "merkle_root": "Merkle root",
    "inclusion_proof": "inclusion proof bundle",
}


def table_after(text: str, heading: str) -> list[list[str]]:
    """The rows of the first table under a heading, without its header."""
    lines = text[text.index(heading) :].splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("|"))
    rows = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]])
    return rows[2:]


def named(name: str) -> PassportField:
    return next(field for field in PASSPORT_FIELDS if field.name == name)


def test_annex_iii_is_listed_whole():
    points = [e.ref.removeprefix("annex_iii.") for e in ESPR_ELEMENTS if e.within is None]
    assert "".join(points) == "abcdefghijkl"
    assert [e.ref for e in ESPR_ELEMENTS if e.ref.startswith("annex_i.")] == [
        f"annex_i.{point}" for point in "abcdefghijklmnopqrst"
    ]


def test_an_element_is_listed_once_and_after_the_one_that_refers_to_it():
    seen: set[str] = set()
    for element in ESPR_ELEMENTS:
        assert element.ref not in seen
        assert element.within is None or element.within in seen
        seen.add(element.ref)


def test_a_field_is_named_once_against_elements_that_exist():
    refs = {element.ref for element in ESPR_ELEMENTS}
    names = [field.name for field in PASSPORT_FIELDS]
    assert len(set(names)) == len(names)
    for field in PASSPORT_FIELDS:
        assert set(field.elements) <= refs, field.name


@in_repository
def test_the_fields_are_the_attributes_of_the_design_table():
    rows = table_after(DESIGN.read_text(encoding="utf-8"), "### 5.17 Digital product passport")
    in_design = {row[0].lower(): row[1].split(", ") for row in rows}
    in_code = {
        str(group): [
            IN_THE_DESIGN.get(field.name, field.name.replace("_", " "))
            for field in PASSPORT_FIELDS
            if field.group is group
        ]
        for group in PassportGroup
    }
    assert in_code == in_design


@in_repository
def test_a_source_is_a_field_the_design_gives_a_genealogy_record():
    text = DESIGN.read_text(encoding="utf-8")
    events = {
        row[0].strip("`"): set(re.findall(r"\w+", row[2]))
        for row in table_after(text, "### 4.2 Published by `twinflow-genealogy`")
    }
    node = {row[0].strip("`"): row[2] for row in table_after(text, "### 3.2 Genealogy entities")}
    for field in PASSPORT_FIELDS:
        for source in field.sources:
            if source.startswith("Node.attributes."):
                key = source.removeprefix("Node.attributes.")
                assert key in re.findall(r"\w+", node["attributes"]), source
            elif source.startswith("Node."):
                assert source.removeprefix("Node.") in node, source
            else:
                record, key = source.rsplit(".", 1)
                assert key in events[record], source


@in_repository
def test_a_field_without_a_record_names_a_requirement_of_the_plan():
    plan = yaml.safe_load((REPO_ROOT / "requirements.yaml").read_text(encoding="utf-8"))
    ids = {row["id"] for row in plan["requirements"]}
    assert {field.filled_by for field in PASSPORT_FIELDS if field.filled_by} <= ids


def test_the_readme_table_says_what_the_code_says():
    rows = table_after(README.read_text(encoding="utf-8"), "## The fields of a product passport")
    assert rows == [
        [
            f"`{field.name}`",
            str(field.match),
            ", ".join(f"`{ref}`" for ref in field.elements) or "none",
            ", ".join(f"`{source}`" for source in field.sources) or f"{field.filled_by}, later",
        ]
        for field in PASSPORT_FIELDS
    ]


def test_the_three_levels_of_the_identifier_are_told_apart():
    """Article 9(2)(d) has a passport at model, batch, or item level."""
    fields = fields_named_by("annex_iii.b")
    assert [field.name for field in fields] == ["digital_link_uri", "lot", "serial"]
    assert [field.match for field in fields] == [
        TermMatch.EXACT,
        TermMatch.PARTIAL,
        TermMatch.PARTIAL,
    ]


def test_a_carbon_figure_that_stops_at_the_gate_is_not_the_carbon_footprint():
    field = named("cradle_to_gate_kgco2e")
    assert field.elements == ("annex_i.n",)
    assert field.match is TermMatch.PARTIAL


def test_a_record_gives_the_fields_it_carries():
    assert [f.name for f in fields_from_record("genealogy.custody_transfer")] == [
        "facility_gln",
        "custody_transfers",
    ]
    assert fields_from_record("genealogy.custody") == ()


def test_an_element_that_does_not_exist_is_refused():
    with pytest.raises(KeyError, match="annex_iii.m"):
        fields_named_by("annex_iii.m")


def test_the_elements_of_annex_iii_no_field_holds():
    missing = [e.ref for e in elements_without_a_field()]
    assert [ref for ref in missing if ref.startswith("annex_iii.")] == [
        "annex_iii.e",
        "annex_iii.f",
        "annex_iii.j",
        "annex_iii.k",
        "annex_iii.l",
    ]
    # Point (a) is named through the articles it refers to, and only through them.
    assert fields_named_by("annex_iii.a") == ()
    assert "article_7_2_b.i" not in missing
    assert not {ref for field in PASSPORT_FIELDS for ref in field.elements} & set(missing)


@pytest.mark.parametrize(
    ("match", "elements", "sources", "filled_by", "note", "reason"),
    [
        ("none", ("annex_iii.b",), ("Node.x",), None, "why", "names 1 elements"),
        ("partial", (), ("Node.x",), None, "why", "names 0 elements"),
        ("exact", ("annex_iii.b",), (), None, "", "and not both"),
        ("exact", ("annex_iii.b",), ("Node.x",), "E17", "", "and not both"),
        ("partial", ("annex_iii.b",), ("Node.x",), None, "", "no note"),
    ],
)
def test_a_field_that_contradicts_itself_is_refused(
    match: str,
    elements: tuple[str, ...],
    sources: tuple[str, ...],
    filled_by: str | None,
    note: str,
    reason: str,
):
    with pytest.raises(ValueError, match=reason):
        PassportField(
            "x",
            PassportGroup.CARBON,
            TermMatch(match),
            elements,
            sources,
            filled_by,
            note,
        )
