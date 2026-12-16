"""Statistical fixture generators with injected, known truth.

Design section 5.6: the simulation can generate repeated measures with known
operator and part variance, so a gage study has a ground truth to be tested
against. This generator has no sensor model in it; it draws the four effects of
a crossed random-effects model from one named stream, in a fixed order, so the
same registry seed always produces the same study.
"""

from __future__ import annotations

from twinflow.lss.msa import GageStudy, VarianceComponents
from twinflow.rng import StreamRegistry

__all__ = ["GAGE_STUDY_STREAM", "gage_study_generator"]

#: The stream every generated gage study draws from.
GAGE_STUDY_STREAM = "lss.testing.gage_study"


def gage_study_generator(
    registry: StreamRegistry,
    *,
    n_parts: int = 10,
    n_operators: int = 3,
    n_replicates: int = 3,
    sigma_part: float,
    sigma_operator: float,
    sigma_interaction: float,
    sigma_repeatability: float,
    mean: float = 0.0,
    stream: str = GAGE_STUDY_STREAM,
    tolerance: float | None = None,
) -> GageStudy:
    """A balanced crossed study, ``y = mean + P_i + O_j + PO_ij + e_ijk``, all effects normal.

    Draw order is fixed: part effects, operator effects, interaction effects
    row by row, then the replicate errors cell by cell. ``ground_truth`` carries
    the injected variances.
    """
    if stream not in registry.declared_names():
        registry.register(stream)
    rng = registry.get(stream)
    parts = rng.normal(0.0, sigma_part, n_parts)
    operators = rng.normal(0.0, sigma_operator, n_operators)
    interaction = rng.normal(0.0, sigma_interaction, (n_parts, n_operators))
    errors = rng.normal(0.0, sigma_repeatability, (n_parts, n_operators, n_replicates))
    part_ids, operator_ids, values = [], [], []
    for i in range(n_parts):
        for j in range(n_operators):
            for k in range(n_replicates):
                part_ids.append(f"part-{i + 1:02d}")
                operator_ids.append(f"op-{j + 1}")
                values.append(
                    float(mean + parts[i] + operators[j] + interaction[i, j] + errors[i, j, k])
                )
    truth = VarianceComponents(
        part=sigma_part**2,
        operator=sigma_operator**2,
        interaction=sigma_interaction**2,
        repeatability=sigma_repeatability**2,
    )
    return GageStudy.from_columns(
        part_ids, operator_ids, values, tolerance=tolerance, ground_truth=truth
    )
