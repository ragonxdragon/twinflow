"""Gate VAL-GATE-ARL-001: the in-control run length of a three-sigma individuals chart.

Reference: NIST/SEMATECH e-Handbook of Statistical Methods, section 6.3.1, What
are Control Charts?, which leaves 0.0027 of a normal process outside three-sigma
limits, both tails together. The run length in control is its reciprocal, 370.4
samples. ``docs/design/variability-and-faults.md`` F.7 carries the gate as
VG-VAR-01.

The sample is 1,000,000 draws from a normal process with mean 50 and standard
deviation 2, from the named stream ``lss.testing.in_control_run_length`` at base
seed 0. The chart is an individuals chart with the standard given, and its alarm
is Western Electric rule 1.

Noise floor: the alarm count is binomial, so the tolerance is the 95 percent
Clopper-Pearson interval around the 2,700 alarms the reference expects, turned
into a run length of 356.7 to 384.7. A correct chart lands outside that interval
at about one seed in twenty. The seed is fixed, so the test is not flaky, and a
change of seed needs the measured count published again.

The combined Western Electric rules are VG-VAR-02 of the same table. That row
stays pending, because its paper is not retrieved. The last test here computes
the run length of the engine's four rules exactly and is not a gate.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import binomtest, norm

from twinflow.lss.spc import RULE_SETS, ChartSpec, ControlChart, evaluate_rules
from twinflow.rng import StreamRegistry

DESIGN = Path(__file__).resolve().parents[3] / "docs" / "design" / "variability-and-faults.md"
STREAM = "lss.testing.in_control_run_length"
SEED = 0
SAMPLES = 1_000_000
MEAN = 50.0
SIGMA = 2.0
#: The share of a normal process outside three-sigma limits, as the handbook prints it.
PUBLISHED_SHARE = 0.0027
#: The alarm count of the declared sample. A fresh run reproduces it.
MEASURED_ALARMS = 2748
#: Points the chart reads in one call, which bounds the memory of the test.
CHUNK = 10_000


def in_control_sample() -> np.ndarray:
    registry = StreamRegistry(base_seed=SEED)
    registry.register(STREAM)
    return registry.get(STREAM).normal(MEAN, SIGMA, SAMPLES)


def alarms(series: np.ndarray, center: float, sigma: float) -> int:
    """The points an individuals chart puts beyond its limits, rule 1 alone."""
    spec = ChartSpec(chart_type="i_mr", data_type="continuous", rule_sets=("western_electric",))
    chart = ControlChart(spec)
    fit = chart.from_standard(center, sigma)
    return sum(
        violation.evidence_window.n_points
        for start in range(0, len(series), CHUNK)
        for violation in chart.evaluate(series[start : start + CHUNK].tolist(), fit)
        if violation.rule_id == "we.1"
    )


def run_length_interval(samples: int = SAMPLES) -> tuple[float, float]:
    """The run lengths the noise floor admits around the published share."""
    share = binomtest(round(samples * PUBLISHED_SHARE), samples).proportion_ci(
        confidence_level=0.95, method="exact"
    )
    return 1.0 / share.high, 1.0 / share.low


def design_row(gate: str) -> str:
    (row,) = [
        line
        for line in DESIGN.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"| {gate} ")
    ]
    return row


def test_arl_001_the_tolerance_is_the_interval_the_design_states() -> None:
    low, high = run_length_interval()

    assert f"{1 / PUBLISHED_SHARE:.1f}" == "370.4"
    assert f"{low:.1f} to {high:.1f}" == "356.7 to 384.7"
    assert "outside 356.7 to 384.7" in design_row("VG-VAR-01")


def test_arl_001_the_measured_run_length_is_inside_the_interval() -> None:
    count = alarms(in_control_sample(), MEAN, SIGMA)
    low, high = run_length_interval()

    assert low <= SAMPLES / count <= high, f"{count} alarms, run length {SAMPLES / count:.1f}"
    assert count == MEASURED_ALARMS
    assert design_row("VG-VAR-01").rstrip().endswith("| PASSING |")


def test_arl_001_the_interval_on_the_measured_run_length_contains_371() -> None:
    """The run-length half of VG-SPC-11 in docs/design/lss-engine.md."""
    share = binomtest(MEASURED_ALARMS, SAMPLES).proportion_ci(confidence_level=0.95, method="exact")

    assert f"{1 / share.high:.1f} to {1 / share.low:.1f}" == "350.6 to 377.9"


@pytest.mark.parametrize(
    ("limit", "run_length"),
    [(2.9, 266.5), (3.1, 506.8)],
)
def test_arl_001_a_limit_a_tenth_of_a_sigma_off_fails(limit: float, run_length: float) -> None:
    count = alarms(in_control_sample(), MEAN, SIGMA * limit / 3.0)
    low, high = run_length_interval()

    assert round(SAMPLES / count, 1) == run_length
    assert not low <= SAMPLES / count <= high


def test_arl_001_a_skewed_process_on_the_same_chart_fails() -> None:
    """A lognormal process charted raw, against its own true mean and deviation."""
    shape = 0.5
    skewed = np.exp((in_control_sample() - MEAN) / SIGMA * shape)
    mean = math.exp(shape**2 / 2.0)
    deviation = mean * math.sqrt(math.exp(shape**2) - 1.0)
    count = alarms(skewed, mean, deviation)

    assert round(SAMPLES / count, 1) == 64.8
    assert SAMPLES / count < run_length_interval()[0]


# The combined rules, computed exactly. Not a gate.

#: A value inside each one-sigma zone, by signed zone number.
ZONE_VALUE = {sign * zone: sign * (zone - 0.5) for zone in (1, 2, 3) for sign in (1, -1)}
#: How far back the zone rules read once the next point is added, and the run rule.
ZONE_MEMORY = 4
RUN_MEMORY = 7

State = tuple[tuple[int, ...], int]


def _step(state: State, zone: int, rule_ids: list[str]) -> State | None:
    """The state after one more point, or None when the engine raises an alarm."""
    recent, run = state
    side = 1 if zone > 0 else -1
    # Points older than the zone memory matter to the run rule alone, so the
    # innermost zone on the side of the run stands in for them.
    older = [recent[-1] // abs(recent[-1])] * max(run - len(recent), 0) if recent else []
    values = [ZONE_VALUE[z] for z in (*older, *recent, zone)]
    if evaluate_rules(values, values, rule_ids):
        return None
    same_side = bool(recent) and recent[-1] * side > 0
    return (*recent, zone)[-ZONE_MEMORY:], min(run + 1, RUN_MEMORY) if same_side else 1


def exact_run_length(rule_ids: list[str]) -> float:
    """Mean samples to the first alarm, from the Markov chain of the zones."""
    inside = {z: float(norm.cdf(abs(z)) - norm.cdf(abs(z) - 1)) for z in ZONE_VALUE}
    index: dict[State, int] = {((), 0): 0}
    moves: list[tuple[int, int, float]] = []
    queue: list[State] = [((), 0)]
    for state in queue:
        for zone, share in inside.items():
            after = _step(state, zone, rule_ids)
            if after is None:
                continue
            if after not in index:
                index[after] = len(index)
                queue.append(after)
            moves.append((index[state], index[after], share))
    system = np.eye(len(index))
    for row, column, share in moves:
        system[row, column] -= share
    return float(np.linalg.solve(system, np.ones(len(index)))[0])


def test_the_exact_chain_gives_the_closed_form_for_the_single_rule() -> None:
    assert exact_run_length(["we.1"]) == pytest.approx(1.0 / (2.0 * norm.sf(3.0)), rel=1e-9)


def test_the_four_western_electric_rules_have_the_run_length_the_design_quotes() -> None:
    rule_ids = [rule.rule_id for rule in RULE_SETS["western_electric"].rules]

    assert f"{exact_run_length(rule_ids):.2f}" == "91.75"
    assert "| 91.75, printed to two decimals." in design_row("VG-VAR-02")
    assert design_row("VG-VAR-02").rstrip().endswith("| PENDING |")
