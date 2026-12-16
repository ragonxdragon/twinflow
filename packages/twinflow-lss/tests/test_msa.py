"""Behavior of the crossed Gage R and R study."""

from __future__ import annotations

import pytest

from twinflow.lss.errors import UnbalancedDesignError
from twinflow.lss.findings import FindingKind, SubjectRef, gage_rr_findings
from twinflow.lss.msa import GageStudy, MsaConfig, gage_rr
from twinflow.lss.testing import gage_study_generator
from twinflow.rng import StreamRegistry


def _study(
    seed: int = 7,
    *,
    sigma_part: float = 2.0,
    sigma_operator: float = 0.5,
    sigma_interaction: float = 0.3,
    sigma_repeatability: float = 0.4,
) -> GageStudy:
    return gage_study_generator(
        StreamRegistry(base_seed=seed),
        mean=50.0,
        tolerance=24.0,
        sigma_part=sigma_part,
        sigma_operator=sigma_operator,
        sigma_interaction=sigma_interaction,
        sigma_repeatability=sigma_repeatability,
    )


def test_the_two_error_terms_share_components_and_differ_in_f() -> None:
    study = _study()
    never_pool = dict(interaction_pool_alpha=1.0)
    by_interaction = gage_rr(study, MsaConfig(error_term="interaction", **never_pool))
    by_repeatability = gage_rr(study, MsaConfig(error_term="repeatability", **never_pool))
    assert by_interaction.grr == by_repeatability.grr
    part_i = by_interaction.anova_table[0]
    part_r = by_repeatability.anova_table[0]
    interaction_ms = by_interaction.anova_table[2].ms
    repeatability_ms = by_repeatability.anova_table[3].ms
    assert part_i.ms is not None and part_r.ms is not None
    assert interaction_ms is not None and repeatability_ms is not None
    assert part_i.f == pytest.approx(part_i.ms / interaction_ms)
    assert part_r.f == pytest.approx(part_r.ms / repeatability_ms)
    assert part_i.f != part_r.f


def test_the_sums_of_squares_add_up() -> None:
    table = gage_rr(_study(), MsaConfig(interaction_pool_alpha=1.0)).anova_table
    rows = {row.source: row for row in table}
    parts = sum(rows[s].ss for s in ("part", "operator", "part_x_operator", "repeatability"))
    assert parts == pytest.approx(rows["total"].ss, rel=1e-12)
    assert sum(rows[s].df for s in rows if s != "total") == rows["total"].df == 89


def test_a_weak_interaction_is_pooled_and_recorded() -> None:
    result = gage_rr(_study(sigma_interaction=0.0), MsaConfig())
    assert result.interaction_pooled
    assert [row.source for row in result.anova_table] == [
        "part", "operator", "repeatability", "total"
    ]  # fmt: skip


def test_percentages_and_ndc_follow_their_definitions() -> None:
    result = gage_rr(_study(), MsaConfig(interaction_pool_alpha=1.0))
    assert result.pct_study_var["grr"] == pytest.approx(100 * result.grr / result.tv)
    assert result.pct_tolerance["grr"] == pytest.approx(100 * 6 * result.grr / 24.0)
    assert result.ndc == int(1.41 * result.pv / result.grr)
    contributions = {c.source: c.pct_contribution for c in result.components}
    assert contributions["grr"] + contributions["part"] == pytest.approx(100.0)


def test_relabelling_operators_and_parts_changes_nothing() -> None:
    study = _study()
    relabelled = GageStudy(
        measurements=tuple(
            m.model_copy(update={"part": "z" + m.part, "operator": m.operator[::-1]})
            for m in study.measurements
        )
    )
    assert gage_rr(relabelled).grr == pytest.approx(gage_rr(study).grr, rel=1e-15)


def test_an_unbalanced_study_is_refused_with_the_reason() -> None:
    study = _study()
    with pytest.raises(UnbalancedDesignError, match="same number of times"):
        gage_rr(GageStudy(measurements=study.measurements[:-1]))


def test_a_poor_gauge_raises_the_critical_finding() -> None:
    result = gage_rr(_study(sigma_repeatability=3.0))
    assert result.verdict == "unacceptable"
    findings = gage_rr_findings(
        result, run_id="run-1", subject=SubjectRef(type="device_id", value="rfid-p3")
    )
    kinds = {f.kind for f in findings}
    assert FindingKind.MSA_UNACCEPTABLE in kinds
    assert FindingKind.MSA_NDC_INSUFFICIENT in kinds
