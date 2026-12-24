"""The stability study: design section 5.6.5.

The design names no gate for it. It is the X-bar and R chart of section 5.1
read on a master part, so the chart's own gates cover the limits and the
rules, and these tests cover what the study adds: the verdict, the range
signals, the bias against a reference, and measured counts on seeded series.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from twinflow.lss import stability_study as exported_stability_study
from twinflow.lss.errors import InsufficientDataError, LssError
from twinflow.lss.msa import StabilityResult, stability_study
from twinflow.lss.spc import CONSTANTS, ChartSpec, ControlChart, LimitPolicy
from twinflow.rng import StreamRegistry

STREAM = "lss.testing.msa_stability"
SHORT = LimitPolicy(min_subgroups=2)

STUDIES = 250
STUDY_SEED = 20261224
SUBGROUPS = 30
SUBGROUP_SIZE = 5
MASTER = 10.0
SIGMA = 0.2

#: 24 subgroups of two readings that straddle 10.0.
STEADY = [[9.9, 10.1], [10.1, 9.9]] * 12


def _stream(seed: int) -> np.random.Generator:
    registry = StreamRegistry(base_seed=seed)
    registry.register(STREAM)
    return registry.get(STREAM)


def _readings(rng: np.random.Generator) -> np.ndarray:
    return rng.normal(MASTER, SIGMA, size=(SUBGROUPS, SUBGROUP_SIZE))


# A study worked by hand. Four occasions, two readings on each:
#
#   readings   10 12   11 11    9 11   10 10
#   mean          11      11      10      10      center line 10.5
#   range          2       0       2       0      mean range 1
#
# The limits on the means are 10.5 +/- A2(2) times 1, and the upper limit on the
# range is D4(2) times 1, with the lower limit at D3(2) = 0.
HAND = [[10, 12], [11, 11], [9, 11], [10, 10]]


def test_a_stability_study_matches_the_hand_values() -> None:
    result = stability_study(HAND, reference=10, limits=SHORT)
    ranges = result.fit.dispersion

    assert (result.n_subgroups, result.subgroup_size) == (4, 2)
    assert result.fit.center_line == 10.5
    assert result.fit.statistic == (11.0, 11.0, 10.0, 10.0)
    assert result.fit.ucl[0] == pytest.approx(10.5 + CONSTANTS.A2(2), rel=1e-15)
    assert result.fit.lcl[0] == pytest.approx(10.5 - CONSTANTS.A2(2), rel=1e-15)
    assert ranges is not None
    assert ranges.statistic == (2.0, 0.0, 2.0, 0.0)
    assert (ranges.center_line, ranges.ucl, ranges.lcl) == (1.0, CONSTANTS.D4(2), 0.0)
    assert (result.reference, result.bias) == (10.0, 0.5)
    assert result.violations == ()
    assert result.range_signals == ()
    assert result.verdict == "stable"


def test_a_range_outside_its_limits_makes_the_study_unstable_by_itself() -> None:
    # Nine occasions agree exactly and one spreads by 10. The mean range is 1, so
    # the upper limit on the range is D4(2), about 3.27, and every mean is 10.
    result = stability_study([[10, 10]] * 9 + [[5, 15]], limits=SHORT)

    assert result.fit.statistic == (10.0,) * 10
    assert result.violations == ()
    assert result.stability_violations == ()
    assert result.range_signals == (9,)
    assert result.verdict == "unstable"


def test_a_mean_beyond_its_limit_fires_the_single_point_rules() -> None:
    result = stability_study([*STEADY, [12.0, 12.2]])
    last = [v.rule_id for v in result.violations if v.evidence_window.start_index == 24]

    assert sorted(last) == ["nelson.1", "we.1"]
    assert {"nelson.1", "we.1"} <= set(result.stability_violations)
    assert result.range_signals == ()
    assert result.verdict == "unstable"


def test_the_study_is_the_xbar_and_r_chart_read_on_its_own_baseline() -> None:
    data = _readings(_stream(1)).tolist()
    chart = ControlChart(
        ChartSpec(
            chart_id="msa.stability",
            chart_type="xbar_r",
            data_type="continuous",
            subgroup_size=SUBGROUP_SIZE,
        )
    )
    fit = chart.fit(data)

    result = stability_study(data, reference=MASTER)

    assert result.fit == fit
    assert result.violations == tuple(chart.evaluate(data, fit))
    assert result.verdict == "stable"
    assert result.bias == pytest.approx(fit.center_line - MASTER, abs=1e-15)
    assert abs(result.bias or 0.0) < 3.0 * SIGMA / (SUBGROUPS * SUBGROUP_SIZE) ** 0.5


def test_only_the_named_rules_decide_the_verdict_and_every_violation_is_returned() -> None:
    data = [*STEADY, [12.0, 12.2]]

    default = stability_study(data)
    none = stability_study(data, stability_rules=())
    one = stability_study(data, stability_rules=["nelson.7"])

    assert none.violations == default.violations == one.violations
    assert len(default.violations) > 0
    assert (none.stability_rules, none.stability_violations, none.verdict) == ((), (), "stable")
    assert default.stability_rules == ("we.1", "we.2", "nelson.1", "nelson.2")
    assert one.stability_violations == tuple(
        sorted({v.rule_id for v in one.violations} & {"nelson.7"})
    )
    assert one.verdict == ("unstable" if one.stability_violations else "stable")


def test_the_times_of_the_occasions_reach_the_evidence_windows() -> None:
    times = [60.0 * index for index in range(25)]

    result = stability_study([*STEADY, [12.0, 12.2]], sim_times=times)
    window = next(v.evidence_window for v in result.violations if v.rule_id == "we.1")

    assert (window.start_index, window.end_index) == (24, 24)
    assert (window.start_sim_time, window.end_sim_time) == (1440.0, 1440.0)


def test_a_shift_of_every_reading_moves_the_bias_and_nothing_else() -> None:
    data = [[10, 12], [11, 11], [9, 11], [10, 10], [12, 10], [11, 9]]

    result = stability_study(data, reference=10, limits=SHORT)
    moved = stability_study(
        [[value + 100 for value in group] for group in data], reference=110, limits=SHORT
    )

    assert moved.bias == result.bias
    assert moved.verdict == result.verdict
    assert moved.range_signals == result.range_signals
    assert [v.rule_id for v in moved.violations] == [v.rule_id for v in result.violations]
    assert moved.fit.dispersion == result.fit.dispersion


@pytest.mark.slow
def test_the_false_alarm_and_detection_counts_are_the_measured_ones() -> None:
    # 250 seeded studies for each case: 30 occasions of five readings with normal
    # reading noise of standard deviation 0.2. Each count is (unstable, by a rule on
    # the means, by a range).
    def stable(data: np.ndarray) -> np.ndarray:
        return data

    def step(data: np.ndarray) -> np.ndarray:
        data[20:] += 0.3
        return data

    def drift(data: np.ndarray) -> np.ndarray:
        return data + np.linspace(0.0, 0.4, SUBGROUPS)[:, None]

    def noisy(data: np.ndarray) -> np.ndarray:
        data[25] = MASTER + (data[25] - MASTER) * 4.0
        return data

    counts = {}
    for change in (stable, step, drift, noisy):
        rng = _stream(STUDY_SEED)
        unstable = by_rule = by_range = 0
        for _ in range(STUDIES):
            result = stability_study(change(_readings(rng)).tolist())
            unstable += result.verdict == "unstable"
            by_rule += bool(result.stability_violations)
            by_range += bool(result.range_signals)
        counts[change.__name__] = (unstable, by_rule, by_range)

    assert counts == {
        "stable": (62, 37, 29),
        "step": (250, 250, 29),
        "drift": (250, 250, 29),
        "noisy": (240, 108, 229),
    }


def test_a_result_is_frozen_and_round_trips_through_json() -> None:
    result = stability_study([*STEADY, [12.0, 12.2]], reference=10.0)
    field = "verdict"

    assert StabilityResult.model_validate_json(result.model_dump_json()) == result
    with pytest.raises(Exception, match="frozen"):
        setattr(result, field, "stable")
    assert exported_stability_study is stability_study


def test_a_short_study_is_refused_unless_the_policy_allows_it() -> None:
    with pytest.raises(InsufficientDataError, match="at least 25 subgroups"):
        stability_study(STEADY)

    assert stability_study(STEADY, limits=LimitPolicy(min_subgroups=24)).n_subgroups == 24


@pytest.mark.parametrize(
    ("subgroups", "kwargs", "error", "message"),
    [
        ([], {}, InsufficientDataError, "needs subgroups, got none"),
        ("ab", {}, LssError, "takes a sequence of subgroups"),
        (12.0, {}, LssError, "takes a sequence of subgroups"),
        ([1.0, 2.0], {}, LssError, "subgroup 0 is not a sequence of readings"),
        ([[1, 2], "ab"], {}, LssError, "subgroup 1 is not a sequence of readings"),
        ([[1], [2]], {}, InsufficientDataError, "2 or more readings in a subgroup, got 1"),
        ([[1, 2], [1]], {}, LssError, r"subgroups \[1\] do not have the declared size 2"),
        ([[1, 2], [3, 4]], {"stability_rules": ["we.9"]}, LssError, r"\['we.9'\] are not rule ids"),
        ([[1, 2], [3, 4]], {"reference": float("nan")}, LssError, "not finite"),
        ([[1, 2], [3, 4]], {"sim_times": [0.0]}, LssError, "1 sim_times for 2 points"),
    ],
)
def test_a_stability_study_refuses_what_it_cannot_chart(
    subgroups: Any, kwargs: Any, error: Any, message: str
) -> None:
    with pytest.raises(error, match=message):
        stability_study(subgroups, limits=SHORT, **kwargs)


def test_the_readme_example_prints_what_the_readme_shows() -> None:
    steady = [[9.9, 10.1], [10.1, 9.9]] * 12

    result = stability_study([*steady, [12.0, 12.2]], reference=10.0)

    assert (result.verdict, result.stability_violations) == (
        "unstable",
        ("nelson.1", "nelson.2", "we.1"),
    )
    assert (round(result.bias or 0.0, 3), result.range_signals) == (0.084, ())
