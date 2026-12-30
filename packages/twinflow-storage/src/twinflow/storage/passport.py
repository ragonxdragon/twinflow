"""The fields of a product passport, named against the EU regulation that defines one.

WP-P3-10, requirement E10a, docs/design/production-quality.md 5.17. The
regulation is Regulation (EU) 2024/1781, the ecodesign framework (ESPR). Its
Annex III lists the elements a digital product passport can hold. This module
puts two lists side by side:

- `ESPR_ELEMENTS`, what the regulation names. Annex III, first paragraph, is
  twelve points. Point (a) refers to Article 7(2), point (b), and to Article
  7(5), and Article 7(2), point (b)(i), refers to the product parameters of
  Annex I, so those are listed below it.
- `PASSPORT_FIELDS`, what the passport of 5.17 holds. Each field says which
  elements it is named against, how closely, and which genealogy record
  carries its value.

`TermMatch` is how closely. `exact` is the element itself. `partial` is less
than the element asks for, and the note says what is missing. `none` is a
field the regulation has no element for.

The text was read from the consolidated version of 28 June 2024 on EUR-Lex
(CELEX 02024R1781-20240628, with the corrigenda of 7 August 2024 and 28 April
2025), retrieved 2026-12-30. `subject` is a short description in our words and
is not the legal text.

A name here is no claim of conformity. Article 9(2) leaves the data a passport
must hold to a delegated act for each product group.

Not here: a passport with values in it, the audience of each field, and the
resolver of 5.17. No package of this repository writes a genealogy record yet,
so `sources` names records of the design. `filled_by` is the requirement that
supplies a field no genealogy record carries.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "ESPR_ELEMENTS",
    "PASSPORT_FIELDS",
    "EsprElement",
    "PassportField",
    "PassportGroup",
    "TermMatch",
    "elements_without_a_field",
    "fields_from_record",
    "fields_named_by",
]


class PassportGroup(StrEnum):
    """The attribute groups of 5.17."""

    IDENTIFICATION = "identification"
    COMPOSITION = "composition"
    CARBON = "carbon"
    DURABILITY_AND_REPAIR = "durability and repair"
    CIRCULARITY = "circularity"
    COMPLIANCE = "compliance"
    CHAIN_OF_CUSTODY = "chain of custody"
    VERIFICATION = "verification"


class TermMatch(StrEnum):
    """How closely a field answers the elements it is named against."""

    EXACT = "exact"
    PARTIAL = "partial"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class EsprElement:
    """One element of Regulation (EU) 2024/1781 a passport can hold."""

    #: The provision, such as `annex_iii.b`.
    ref: str
    #: What it is about, in our words.
    subject: str
    #: The element that refers to this one, or None for a point of Annex III.
    within: str | None = None


@dataclass(frozen=True, slots=True)
class PassportField:
    """One field of the passport of 5.17."""

    name: str
    group: PassportGroup
    match: TermMatch
    #: The `ref` of each element the field is named against. Empty for `none`.
    elements: tuple[str, ...]
    #: The genealogy records that carry the value, as `record.field`. `Node` is
    #: the entity of 3.2, and every other record is an event of 4.2.
    sources: tuple[str, ...]
    #: The requirement that supplies the value when no genealogy record does.
    filled_by: str | None
    #: What a reader of the name should know. Empty when the match is exact.
    note: str

    def __post_init__(self) -> None:
        if (self.match is TermMatch.NONE) == bool(self.elements):
            raise ValueError(
                f"{self.name} is matched as {self.match} and names {len(self.elements)} elements"
            )
        if bool(self.sources) == (self.filled_by is not None):
            raise ValueError(
                f"{self.name} needs a genealogy record or a requirement that fills it, and not both"
            )
        if self.match is not TermMatch.EXACT and not self.note:
            raise ValueError(f"{self.name} is not an exact match and has no note that says why")


def _points(prefix: str, within: str | None, subjects: dict[str, str]) -> tuple[EsprElement, ...]:
    return tuple(
        EsprElement(f"{prefix}.{point}", subject, within) for point, subject in subjects.items()
    )


#: The elements of the regulation, in its order.
ESPR_ELEMENTS: tuple[EsprElement, ...] = (
    *_points(
        "annex_iii",
        None,
        {
            "a": "product information under Article 7(2)(b), Article 7(5), or other Union law",
            "b": "unique product identifier, at the level the delegated act sets",
            "c": "GTIN of the product or its parts, under ISO/IEC 15459-6 or equivalent",
            "d": "commodity codes, such as a TARIC code",
            "e": "compliance documents, such as the declaration of conformity",
            "f": "manuals, instructions, warnings, and safety information",
            "g": "manufacturer information, such as its unique operator identifier",
            "h": "unique operator identifiers of the other operators",
            "i": "unique facility identifiers",
            "j": "importer information, with its EORI number",
            "k": "the operator in the Union responsible for market surveillance tasks",
            "l": "the service provider that hosts the back-up copy of the passport",
        },
    ),
    *_points(
        "article_7_2_b",
        "annex_iii.a",
        {
            "i": "performance against the product parameters of Annex I",
            "ii": "how to install, use, maintain, repair, and return the product",
            "iii": "disassembly, reuse, refurbishment, recycling, and disposal",
            "iv": "other information that helps a sustainable choice or handling",
        },
    ),
    *_points(
        "article_7_5",
        "annex_iii.a",
        {
            "a": "name or numerical code of each substance of concern",
            "b": "where each substance of concern is in the product",
            "c": "concentration of each substance of concern",
            "d": "instructions for safe use",
            "e": "disassembly, reuse, recycling, and end-of-life management",
        },
    ),
    *_points(
        "annex_i",
        "article_7_2_b.i",
        {
            "a": "durability and reliability",
            "b": "ease of repair and maintenance",
            "c": "ease of upgrading, reuse, remanufacturing, and refurbishment",
            "d": "design for recycling, with material composition",
            "e": "avoidance of designs that hinder reuse, repair, and recycling",
            "f": "use of substances, and of substances of concern",
            "g": "use of energy, water, and other resources",
            "h": "recycled material content, and recovery of materials",
            "i": "sustainable renewable material content",
            "j": "weight and volume of the product and its packaging",
            "k": "incorporation of used components",
            "l": "consumables needed for use and maintenance",
            "m": "environmental footprint",
            "n": "carbon footprint",
            "o": "material footprint",
            "p": "microplastic and nanoplastic release",
            "q": "emissions to air, water, or soil",
            "r": "amounts of waste generated",
            "s": "functional performance and conditions for use",
            "t": "lightweight design",
        },
    ),
)

_ID = PassportGroup.IDENTIFICATION
_COMPOSITION = PassportGroup.COMPOSITION
_DURABILITY = PassportGroup.DURABILITY_AND_REPAIR
_CIRCULARITY = PassportGroup.CIRCULARITY
_COMPLIANCE = PassportGroup.COMPLIANCE
_VERIFICATION = PassportGroup.VERIFICATION
_EXACT, _PARTIAL, _NONE = TermMatch.EXACT, TermMatch.PARTIAL, TermMatch.NONE

#: The fields of the passport, in the order of the table in 5.17.
PASSPORT_FIELDS: tuple[PassportField, ...] = (
    PassportField(
        "digital_link_uri",
        _ID,
        _EXACT,
        ("annex_iii.b",),
        ("dpp.passport.issued.digital_link_uri",),
        None,
        "",
    ),
    PassportField("gtin", _ID, _EXACT, ("annex_iii.c",), ("Node.node_id",), None, ""),
    PassportField(
        "lot",
        _ID,
        _PARTIAL,
        ("annex_iii.b",),
        ("Node.node_id",),
        None,
        "The batch part of the identifier. It is unique only together with the GTIN.",
    ),
    PassportField(
        "serial",
        _ID,
        _PARTIAL,
        ("annex_iii.b",),
        ("Node.node_id",),
        None,
        "The item part of the identifier. It is unique only together with the GTIN.",
    ),
    PassportField(
        "item_revision",
        _ID,
        _NONE,
        (),
        ("Node.item_revision",),
        None,
        "The regulation speaks of model, batch, and item, and of no revision.",
    ),
    PassportField(
        "manufacturer_gln",
        _ID,
        _PARTIAL,
        ("annex_iii.g",),
        (),
        "E10",
        "The operator identifier alone, without the name and the contact details.",
    ),
    PassportField(
        "facility_gln",
        _ID,
        _EXACT,
        ("annex_iii.i",),
        ("genealogy.observation.biz_location_gln", "genealogy.custody_transfer.location_gln"),
        None,
        "",
    ),
    PassportField(
        "commodity_code",
        _ID,
        _PARTIAL,
        ("annex_iii.d",),
        ("Node.attributes.hs_code",),
        None,
        "An HS code. The example the regulation gives is a TARIC code.",
    ),
    PassportField(
        "production_date",
        _ID,
        _NONE,
        (),
        ("Node.created_at",),
        None,
        "Annex III has no point for a date of production.",
    ),
    PassportField(
        "component_lots",
        _COMPOSITION,
        _PARTIAL,
        ("annex_iii.c",),
        ("genealogy.transformation.inputs",),
        None,
        "The regulation asks for the GTIN of a part. A lot has one only when its id is an EPC URI.",
    ),
    PassportField(
        "materials",
        _COMPOSITION,
        _PARTIAL,
        ("annex_i.d",),
        (),
        "E37",
        "Material composition is one of the characteristics the parameter lists.",
    ),
    PassportField(
        "substances_of_concern",
        _COMPOSITION,
        _PARTIAL,
        ("article_7_5.a", "annex_i.f"),
        (),
        "E37",
        "A flag for each substance. Article 7(5) also asks where it is and how much there is.",
    ),
    PassportField(
        "cradle_to_gate_kgco2e",
        PassportGroup.CARBON,
        _PARTIAL,
        ("annex_i.n",),
        ("Node.attributes.carbon_kgco2e",),
        None,
        "Article 2(25) rests a footprint on a life cycle assessment. This one stops at the gate.",
    ),
    PassportField(
        "spec_characteristics",
        _DURABILITY,
        _PARTIAL,
        ("annex_i.s",),
        (),
        "E37",
        "The specified values, and not a measured performance.",
    ),
    PassportField(
        "expected_life",
        _DURABILITY,
        _PARTIAL,
        ("annex_i.a",),
        (),
        "E37",
        "One lifetime. The parameter also lists the mean time between failures and others.",
    ),
    PassportField(
        "spare_part_item_ids",
        _DURABILITY,
        _PARTIAL,
        ("annex_i.b",),
        (),
        "E37",
        "Which parts, without their availability, delivery time, or price.",
    ),
    PassportField(
        "recycled_content_fraction",
        _CIRCULARITY,
        _PARTIAL,
        ("annex_i.h",),
        (),
        "6a4",
        "One fraction, with no critical raw material named.",
    ),
    PassportField(
        "disposition_history",
        _CIRCULARITY,
        _NONE,
        (),
        (),
        "6a4",
        "The regulation asks how a product can be treated, and not how one was.",
    ),
    PassportField(
        "recovery_route",
        _CIRCULARITY,
        _PARTIAL,
        ("article_7_2_b.iii", "article_7_5.e"),
        (),
        "6a4",
        "The route, without the instructions for disassembly.",
    ),
    PassportField(
        "coa_ref",
        _COMPLIANCE,
        _NONE,
        (),
        (),
        "6a11",
        "Annex III(e) is for documents Union law requires. A certificate of analysis is a record "
        "of the quality system.",
    ),
    PassportField(
        "inspection_severity",
        _COMPLIANCE,
        _NONE,
        (),
        (),
        "6a11",
        "A record of the quality system.",
    ),
    PassportField(
        "open_ncr_refs",
        _COMPLIANCE,
        _NONE,
        (),
        (),
        "6a11",
        "A record of the quality system.",
    ),
    PassportField(
        "custody_transfers",
        PassportGroup.CHAIN_OF_CUSTODY,
        _PARTIAL,
        ("annex_iii.h",),
        ("genealogy.custody_transfer.from_party", "genealogy.custody_transfer.to_party"),
        None,
        "The parties that held the product. Another operator of the value chain is not among them.",
    ),
    PassportField(
        "merkle_root",
        _VERIFICATION,
        _NONE,
        (),
        ("dpp.passport.issued.merkle_root",),
        None,
        "Article 11(g) asks for data integrity. That is a duty on the passport and not data in it.",
    ),
    PassportField(
        "inclusion_proof",
        _VERIFICATION,
        _NONE,
        (),
        (),
        "E35",
        "Article 11(g) asks for data integrity. That is a duty on the passport and not data in it.",
    ),
)


def fields_named_by(ref: str) -> tuple[PassportField, ...]:
    """The fields named against one element of the regulation, such as `annex_iii.b`."""
    if all(element.ref != ref for element in ESPR_ELEMENTS):
        raise KeyError(f"{ref!r} is not an element of the regulation this module lists")
    return tuple(field for field in PASSPORT_FIELDS if ref in field.elements)


def fields_from_record(record: str) -> tuple[PassportField, ...]:
    """The fields one genealogy record carries, such as `genealogy.custody_transfer`."""
    return tuple(
        field
        for field in PASSPORT_FIELDS
        if any(source.startswith(f"{record}.") for source in field.sources)
    )


def elements_without_a_field() -> tuple[EsprElement, ...]:
    """The elements no field is named against, in the order of the regulation.

    An element that refers to others counts as named when one of them is.
    """
    above = {element.ref: element.within for element in ESPR_ELEMENTS}
    named: set[str] = set()
    for field in PASSPORT_FIELDS:
        for ref in field.elements:
            at: str | None = ref
            while at is not None:
                named.add(at)
                at = above[at]
    return tuple(element for element in ESPR_ELEMENTS if element.ref not in named)
