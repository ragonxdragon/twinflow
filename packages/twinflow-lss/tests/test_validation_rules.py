"""Gate VAL-GATE-WE-001: every run rule fires alone on its fixture and not on its near miss.

References, cited and not quoted, as the gate records:

- Western Electric Company, Statistical Quality Control Handbook, 1956, the
  four zone rules, as restated in the NIST/SEMATECH e-Handbook section 6.3.2
  and in design section 5.4 of docs/design/lss-engine.md.
- Lloyd S. Nelson, "The Shewhart Control Chart: Tests for Special Causes",
  Journal of Quality Technology 16(4), 237 to 239, October 1984, the eight
  tests, as stated in design section 5.4.

The fixtures are in sigma units against a standard-given chart with center 0
and sigma 1, so each value is its own zone distance. "No other rule" is judged
within the rule's own set: Western Electric rule 1 and Nelson test 1 are the
same statement, so a series that fires one fires the other by definition.

Boundary conventions, stated because implementations differ: "beyond k sigma"
is strict, "within 1 sigma" is strict, an equal neighbor breaks a trend and an
alternation, and a point exactly on the center line is on neither side. Nelson
test 8 requires the eight points to fall on both sides, as its name says.
"""

from __future__ import annotations

import pytest

from twinflow.lss.spc import RULE_SETS, ChartSpec, ControlChart, evaluate_rules

#: rule id -> (minimal firing series, near-miss series)
FIXTURES: dict[str, tuple[list[float], list[float]]] = {
    "we.1": ([3.5], [3.0]),
    "we.2": ([2.5, 0.0, 2.5], [2.5, 0.0, 2.0]),
    "we.3": ([1.5, 1.5, 0.0, 1.5, 1.5], [1.5, 1.5, 0.0, 1.5, 1.0]),
    "we.4": ([0.5] * 8, [0.5] * 7 + [0.0]),
    "nelson.1": ([-3.5], [-3.0]),
    "nelson.2": ([-0.5] * 9, [-0.5] * 8 + [0.0]),
    "nelson.3": ([0.0, 0.1, 0.2, 0.3, 0.4, 0.5], [0.0, 0.1, 0.2, 0.3, 0.4, 0.4]),
    "nelson.4": ([0.5, -0.5] * 7, [0.5, -0.5] * 6 + [0.5, 0.5]),
    "nelson.5": ([-2.5, 0.0, -2.5], [-2.5, 0.0, -2.0]),
    "nelson.6": ([-1.5, -1.5, 0.0, -1.5, -1.5], [-1.5, -1.5, 0.0, -1.5, -1.0]),
    "nelson.7": (
        [0.5, 0.5, -0.5, -0.5] * 3 + [0.5, 0.5, -0.5],
        [0.5, 0.5, -0.5, -0.5] * 3 + [0.5, 0.5, -1.0],
    ),  # fmt: skip
    "nelson.8": ([1.5, 1.5, -1.5, -1.5] * 2, [1.5, 1.5, -1.5, -1.5, 1.5, 1.5, -1.5, -1.0]),
}


def _fired(rule_id: str, series: list[float]) -> set[str]:
    rule_set = "western_electric" if rule_id.startswith("we.") else "nelson"
    spec = ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=(rule_set,))
    chart = ControlChart(spec)
    fit = chart.from_standard(0.0, 1.0)
    return {violation.rule_id for violation in chart.evaluate(series, fit)}


def test_every_rule_of_both_sets_has_a_fixture() -> None:
    declared = {rule.rule_id for rule_set in RULE_SETS.values() for rule in rule_set.rules}
    assert declared == set(FIXTURES)
    assert len(RULE_SETS["western_electric"].rules) == 4
    assert len(RULE_SETS["nelson"].rules) == 8


@pytest.mark.parametrize("rule_id", sorted(FIXTURES))
def test_we_001_the_minimal_series_fires_exactly_its_rule(rule_id: str) -> None:
    firing, _ = FIXTURES[rule_id]
    assert _fired(rule_id, firing) == {rule_id}


@pytest.mark.parametrize("rule_id", sorted(FIXTURES))
def test_we_001_the_near_miss_fires_nothing(rule_id: str) -> None:
    _, near_miss = FIXTURES[rule_id]
    assert _fired(rule_id, near_miss) == set()


@pytest.mark.parametrize("rule_id", sorted(FIXTURES))
def test_the_rules_are_location_and_scale_equivariant(rule_id: str) -> None:
    """A chart at center 40, sigma 2.5 reads the same series the same way."""
    firing, near_miss = FIXTURES[rule_id]
    rule_set = "western_electric" if rule_id.startswith("we.") else "nelson"
    spec = ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=(rule_set,))
    chart = ControlChart(spec)
    fit = chart.from_standard(40.0, 2.5)
    shifted = [40.0 + 2.5 * value for value in firing]
    assert {v.rule_id for v in chart.evaluate(shifted, fit)} == {rule_id}
    shifted = [40.0 + 2.5 * value for value in near_miss]
    assert {v.rule_id for v in chart.evaluate(shifted, fit)} == set()


def test_a_sustained_run_merges_into_one_growing_violation() -> None:
    """Overlapping firings of one rule share points, so they become one window (5.4)."""
    firings = evaluate_rules([0.5] * 20, [0.5] * 20, ["nelson.2"])
    assert firings == [("nelson.2", 0, 19, "above")]


def test_the_evidence_window_carries_sim_times_and_the_limits_in_force() -> None:
    spec = ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=("nelson",))
    chart = ControlChart(spec)
    fit = chart.from_standard(10.0, 2.0)
    series = [10.0, 10.0, 17.0, 10.0]
    times = [100.0, 101.0, 102.0, 103.0]
    (violation,) = chart.evaluate(series, fit, sim_times=times)
    assert violation.rule_id == "nelson.1"
    assert violation.direction == "above"
    assert violation.evidence_window.start_sim_time == 102.0
    assert violation.evidence_window.n_points == 1
    assert violation.points == ((2, 102.0, 17.0, 3.5),)
    assert violation.limits_at_detection["ucl"] == 16.0
    assert violation.open is False
