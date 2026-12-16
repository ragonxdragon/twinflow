"""Gates VAL-GATE-EHB-001, EHB-002, EHB-005, and MTB-001: the e-Handbook worked examples.

Reference: NIST/SEMATECH e-Handbook of Statistical Methods,
https://www.itl.nist.gov/div898/handbook/, a US Government work in the public
domain. The pages were read from an HTTrack mirror dated 17 Feb 2017 and
retrieved on 2026-12-16; fixtures/README.md names the mirror and records the
sha256 of every page read. The values below are transcribed from those pages
and each test names its section.

The e-Handbook prints rounded results, so a printed figure is matched to half a
unit in its last printed place unless a test says otherwise and says why. The
estimators underneath the printed figures are checked separately against the
NIST StRD univariate sets at 13 digits, and both checks are reported, so a pass
on the printed digits cannot hide a weak estimator.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from pathlib import Path

import pytest

from twinflow.lss.capability import CapabilityConfig, SpecLimits, capability, capability_indices
from twinflow.lss.core import log_relative_error
from twinflow.lss.spc import (
    CONSTANTS,
    ChartSpec,
    Constants,
    ControlChart,
    LimitPolicy,
    select_chart,
)

STRD = Path(__file__).resolve().parent / "fixtures" / "strd" / "univariate"
UNIVARIATE = ["Lottery", "Lew", "Mavro", "Michelso", "NumAcc1", "NumAcc2", "NumAcc3", "NumAcc4",
              "PiDigits"]  # fmt: skip
_NUMBER = r"([-+]?(?:\d[\d.]*|\.\d+)(?:[Ee][-+]?\d+)?)"


def _search(pattern: str, text: str) -> re.Match[str]:
    """The first match of ``pattern``; a reference file without it fails the test."""
    match = re.search(pattern, text)
    assert match is not None, pattern
    return match


def _strd(name: str) -> tuple[float, float, list[float]]:
    text = (STRD / f"{name}.dat").read_bytes().decode("ascii").replace("\r", "")
    mean = float(_search(r"Sample Mean\s+ybar:\s+" + _NUMBER, text).group(1))
    sd = float(_search(r"\(denom\. = n-1\)\s+s:\s+" + _NUMBER, text).group(1))
    body = text.split("\n")
    start = max(i for i, line in enumerate(body) if line.startswith("Data:"))
    values = [
        float(line) for line in body[start + 1 :] if re.fullmatch(r"\s*" + _NUMBER + r"\s*", line)
    ]
    return mean, sd, values


def _floor(name: str) -> float:
    return 10.0 if name == "NumAcc4" else 13.0


def _half_unit(printed: str) -> float:
    decimals = len(printed.split(".")[1]) if "." in printed else 0
    return 0.5 * 10.0**-decimals


def assert_printed(value: float | None, printed: str, *, units: float = 0.5) -> None:
    """``value`` exists and agrees with the printed text within ``units`` of its last place."""
    assert value is not None, printed
    tolerance = _half_unit(printed) * (units / 0.5)
    assert abs(value - float(printed)) <= tolerance + 1e-15, (value, printed, tolerance)


# VAL-GATE-EHB-001

#: e-Handbook 6.3.2.1, "Factors for Calculating Limits for X-bar and R Charts",
#: n, A2, D3, D4, printed to three decimals.
FACTOR_TABLE = {
    2: ("1.880", "0", "3.267"),
    3: ("1.023", "0", "2.575"),
    4: ("0.729", "0", "2.282"),
    5: ("0.577", "0", "2.115"),
    6: ("0.483", "0", "2.004"),
    7: ("0.419", "0.076", "1.924"),
    8: ("0.373", "0.136", "1.864"),
    9: ("0.337", "0.184", "1.816"),
    10: ("0.308", "0.223", "1.777"),
}


@pytest.mark.parametrize("n", sorted(FACTOR_TABLE))
def test_ehb_001_factor_table(n: int) -> None:
    """A2, D3, and D4 from the analytic d2 and d3 match the 6.3.2.1 table.

    One printed digit is a double-rounding artifact, and the test pins it rather
    than loosening the tolerance for every entry. At n = 5 the exact
    D4 = 1 + 3 d3/d2 is 2.114489, which rounds to 2.114 at three decimals. The
    table prints 2.115, which is what rounding first to four decimals (2.1145)
    and then half up to three produces. The page's own formula,
    D4 = 1 + 3 d3/d2, gives 2.114489, so the printed 2.115 is not reachable at
    half a unit from any route that rounds once. The assertion below accepts
    exactly that explanation and nothing wider: the analytic value must round
    to 2.1145 at four decimals.
    """
    a2, d3, d4 = FACTOR_TABLE[n]
    assert_printed(CONSTANTS.A2(n), a2)
    assert_printed(CONSTANTS.D3(n), d3)
    if n == 5:
        exact = CONSTANTS.D4(5)
        assert round(exact, 3) == 2.114
        assert f"{exact:.4f}" == "2.1145"
    else:
        assert_printed(CONSTANTS.D4(n), d4)


def test_ehb_001_individuals_chart_flow_rate_example() -> None:
    """e-Handbook 6.3.2.2, the flow-rate example of 10 batches.

    The page prints x-bar 50.81, MR-bar 1.8778, center line 50.81, UCL 55.8041,
    and LCL 45.8159, computed as x-bar +/- 3 MR-bar / 1.128. The 1.128 is d2(2)
    rounded to three decimals, and the printed limits carry that rounding, so
    the chart is fitted with the tabulated d2 the page used. The analytic route
    is reported beside it: d2(2) = 2 / sqrt(pi) gives UCL 55.80241, which
    differs from the printed value in the third decimal because of the
    constant, not the estimator.
    """
    flow = [49.6, 47.6, 49.9, 51.3, 47.8, 51.2, 52.6, 52.4, 53.6, 52.1]
    printed_mr = ["2.0", "2.3", "1.4", "3.5", "3.4", "1.4", "0.2", "1.2", "1.5"]
    spec = select_chart("continuous", 1)
    chart = ControlChart(
        spec, LimitPolicy(min_points_individuals=10), constants=Constants(d2={2: 1.128})
    )
    fit = chart.fit(flow)
    assert fit.dispersion is not None
    for value, printed in zip(fit.dispersion.statistic, printed_mr, strict=True):
        assert_printed(value, printed)
    assert_printed(fit.center_line, "50.81")
    assert_printed(fit.dispersion.center_line, "1.8778")
    assert_printed(fit.ucl[0], "55.8041")
    assert_printed(fit.lcl[0], "45.8159")
    # The page states that no point falls outside the limits.
    assert all(v.rule_id not in ("we.1", "nelson.1") for v in chart.evaluate(flow, fit))

    analytic = ControlChart(spec, LimitPolicy(min_points_individuals=10)).fit(flow)
    assert CONSTANTS.d2(2) == pytest.approx(2.0 / math.sqrt(math.pi), rel=1e-13)
    assert f"{analytic.ucl[0]:.5f}" == "55.80241"


def test_ehb_001_xbar_r_limits_match_the_published_formulas() -> None:
    """e-Handbook 6.3.2.1 prints the X-bar and R formulas and no numeric example.

    So the limits are checked against an independent evaluation of those
    formulas, x-double-bar +/- A2 R-bar and D3 R-bar to D4 R-bar, on real data:
    the Michelson speed-of-light observations from StRD in subgroups of 5, with
    the grand mean and the average range computed in exact rational arithmetic.
    """
    _, _, values = _strd("Michelso")
    groups = [values[i : i + 5] for i in range(0, len(values), 5)]
    chart = ControlChart(select_chart("continuous", 5), LimitPolicy(min_subgroups=20))
    fit = chart.fit(groups)
    exact = [[Fraction(repr(v)) for v in group] for group in groups]
    grand = sum(sum(group) / 5 for group in exact) / len(exact)
    r_bar = sum(max(group) - min(group) for group in exact) / len(exact)
    a2 = CONSTANTS.A2(5)
    assert fit.center_line == pytest.approx(float(grand), rel=1e-15)
    assert fit.ucl[0] == pytest.approx(float(grand) + a2 * float(r_bar), rel=1e-9)
    assert fit.lcl[0] == pytest.approx(float(grand) - a2 * float(r_bar), rel=1e-9)
    assert fit.dispersion is not None
    assert fit.dispersion.ucl == pytest.approx(CONSTANTS.D4(5) * float(r_bar), rel=1e-9)
    assert fit.dispersion.lcl == pytest.approx(CONSTANTS.D3(5) * float(r_bar), rel=1e-9)


@pytest.mark.parametrize("name", UNIVARIATE)
def test_ehb_001_the_estimators_under_the_limits_reach_strd(name: str) -> None:
    """The center line is the sample mean and the sample_sd sigma is s, at 13 digits."""
    mean, sd, values = _strd(name)
    spec = ChartSpec(
        chart_type="i_mr", data_type="continuous", params={"sigma_method": "sample_sd"}
    )
    fit = ControlChart(spec, LimitPolicy(min_points_individuals=2)).fit(values)
    assert log_relative_error(fit.center_line, mean) >= _floor(name)
    assert log_relative_error(fit.sigma_hat, sd) >= _floor(name)


# VAL-GATE-EHB-002


def test_ehb_002_capability_index_example() -> None:
    """e-Handbook 6.1.6, Capability Index Example: USL 20, LSL 8, mean 16, s 2.

    The page prints Cp 1.0, k 0.3333, Cpk 0.6667, Cpu 0.6667, and Cpl 1.3333.
    Pp, Ppk, the sigma level, and DPMO have no printed value in this example and
    are not claimed here; ROADMAP.md section 7 lists them as open questions.
    """
    indices = capability_indices(16.0, 2.0, SpecLimits(lsl=8.0, usl=20.0))
    assert_printed(indices.cp, "1.0")
    assert_printed(indices.k, "0.3333")
    assert_printed(indices.cpk, "0.6667")
    assert_printed(indices.cpu, "0.6667")
    assert_printed(indices.cpl, "1.3333")
    # The page also states Cpk = Cp (1 - k) is the algebraic equivalent of the minimum.
    assert indices.cp is not None and indices.k is not None
    assert indices.cpk == pytest.approx(indices.cp * (1.0 - indices.k), rel=1e-15)


@pytest.mark.parametrize("name", UNIVARIATE)
def test_ehb_002_the_estimators_under_the_indices_reach_strd(name: str) -> None:
    """The mean and the overall standard deviation that feed Pp and Cpk, at 13 digits."""
    mean, sd, values = _strd(name)
    spec = SpecLimits(lsl=mean - 6 * sd, usl=mean + 6 * sd)
    result = capability(values, spec, CapabilityConfig(require_stability=False))
    assert log_relative_error(result.mean, mean) >= _floor(name)
    assert log_relative_error(result.sigma_overall, sd) >= _floor(name)


# VAL-GATE-EHB-005

#: e-Handbook 6.3.2.4, the 20 sample points and the 21 printed EWMA statistics,
#: the first of which is EWMA_0.
EWMA_DATA = [52.0, 47.0, 53.0, 49.3, 50.1, 47.0, 51.0, 50.1, 51.2, 50.5, 49.6, 47.6, 49.9, 51.3,
             47.8, 51.2, 52.6, 52.4, 53.6, 52.1]  # fmt: skip
EWMA_PRINTED = ["50.00", "50.60", "49.52", "50.56", "50.18", "50.16", "49.21", "49.75", "49.85",
                "50.26", "50.33", "50.11", "49.36", "49.52", "50.05", "49.38", "49.92", "50.73",
                "51.23", "51.94", "51.99"]  # fmt: skip


def _ewma_chart(form: str) -> ControlChart:
    spec = ChartSpec(
        chart_type="ewma",
        data_type="continuous",
        params={"lambda": 0.3, "L": 3.0, "limit_form": form},
    )
    return ControlChart(spec)


def test_ehb_005_ewma_example() -> None:
    """e-Handbook 6.3.2.4: EWMA_0 50, s 2.0539, lambda 0.3, k 3.

    Printed: lambda / (2 - lambda) = 0.1765, its square root 0.4201, UCL
    52.5884, LCL 47.4115, and the EWMA series to two decimals. The statistic
    and the ratio match at half a unit.

    The limits match at one unit in the fourth decimal, not half, and that
    allowance is not slack. The printed pair implies half widths of 2.5884 and
    2.5885, so no single computation reproduces both. The exact route gives
    52.588432 and 47.411568; the route through the printed 0.4201 gives
    52.588530 and 47.411470. Each printed limit is within one unit of each
    route, and neither route is within half a unit of both.
    """
    chart = _ewma_chart("asymptotic")
    fit = chart.from_standard(50.0, 2.0539)
    plotted = chart.points(EWMA_DATA, fit)
    assert_printed(fit.center_line, EWMA_PRINTED[0])
    for value, printed in zip(plotted.statistic, EWMA_PRINTED[1:], strict=True):
        assert_printed(value, printed)
    ratio = 0.3 / (2.0 - 0.3)
    assert_printed(ratio, "0.1765")
    assert_printed(math.sqrt(ratio), "0.4201")
    assert_printed(plotted.ucl[0], "52.5884", units=1.0)
    assert_printed(plotted.lcl[0], "47.4115", units=1.0)
    assert f"{plotted.ucl[0]:.6f}" == "52.588432"
    assert f"{plotted.lcl[0]:.6f}" == "47.411568"
    rounded_route = (50.0 + 3 * 0.4201 * 2.0539, 50.0 - 3 * 0.4201 * 2.0539)
    assert (f"{rounded_route[0]:.6f}", f"{rounded_route[1]:.6f}") == ("52.588530", "47.411470")
    assert not (abs(plotted.ucl[0] - 52.5884) <= 0.5e-4 and abs(plotted.lcl[0] - 47.4115) <= 0.5e-4)
    # The page reads the chart as in control: no EWMA point outside its limits.
    assert all(v.rule_id not in ("we.1", "nelson.1") for v in chart.evaluate(EWMA_DATA, fit))


def test_ehb_005_recursion_against_the_closed_form() -> None:
    """EWMA_t = (1 - l)^t EWMA_0 + l sum (1 - l)^(t - i) Y_i, evaluated exactly.

    The recursion must reach 12 digits against the closed form at every t.
    """
    chart = _ewma_chart("time_varying")
    fit = chart.from_standard(50.0, 2.0539)
    plotted = chart.points(EWMA_DATA, fit)
    lam = Fraction(3, 10)
    ys = [Fraction(repr(y)) for y in EWMA_DATA]
    for t, value in enumerate(plotted.statistic, start=1):
        closed = (1 - lam) ** t * 50 + lam * sum(
            (1 - lam) ** (t - i) * ys[i - 1] for i in range(1, t + 1)
        )
        assert log_relative_error(value, float(closed)) >= 12.0, t
    # The time-varying limits approach the asymptotic ones the page prints.
    asymptotic_chart = _ewma_chart("asymptotic")
    asymptotic = asymptotic_chart.points(EWMA_DATA, asymptotic_chart.from_standard(50.0, 2.0539))
    assert plotted.ucl[-1] == pytest.approx(asymptotic.ucl[-1], rel=1e-6)
    assert plotted.ucl[0] < asymptotic.ucl[0]


# VAL-GATE-MTB-001

#: e-Handbook 6.3.3.2, Example of a p-chart: 30 wafers, 50 chips each, and the
#: fraction defective of each wafer printed to two decimals.
WAFER_FRACTIONS = ["0.24", "0.30", "0.16", "0.20", "0.08", "0.14", "0.32", "0.18", "0.28",
                   "0.20", "0.10", "0.12", "0.34", "0.24", "0.44", "0.16", "0.20", "0.10",
                   "0.26", "0.22", "0.40", "0.36", "0.48", "0.30", "0.18", "0.24", "0.14",
                   "0.26", "0.18", "0.12"]  # fmt: skip


def test_mtb_001_p_chart_wafer_example() -> None:
    """e-Handbook 6.3.3.2, the wafer p-chart.

    Each printed fraction times 50 is a whole number of defective chips, which
    is the count the chart is fitted on, and every plotted proportion reproduces
    its printed two decimals. The page prints the chart as a figure and no
    numeric limit, so the center line and the per-point limits are checked
    against an independent evaluation of the published formulas,
    p-bar = sum D_i / (m n) and p-bar +/- 3 sqrt(p-bar (1 - p-bar) / n), in
    exact arithmetic, to relative error 1e-9.
    """
    counts = []
    for printed in WAFER_FRACTIONS:
        exact = Fraction(printed) * 50
        assert exact.denominator == 1, printed
        counts.append(int(exact))
    spec = select_chart("binary", 50, constant_size=False)
    assert spec.chart_type == "p"
    chart = ControlChart(spec)
    fit = chart.fit(counts, sizes=50)
    for value, printed in zip(fit.statistic, WAFER_FRACTIONS, strict=True):
        assert_printed(value, printed)
    p_bar = Fraction(sum(counts), 30 * 50)
    assert fit.center_line == pytest.approx(float(p_bar), rel=1e-12)
    half = 3 * math.sqrt(float(p_bar * (1 - p_bar) / 50))
    for upper, lower in zip(fit.ucl, fit.lcl, strict=True):
        assert upper == pytest.approx(float(p_bar) + half, rel=1e-9)
        assert lower == pytest.approx(max(float(p_bar) - half, 0.0), rel=1e-9)
    # Varying subgroup sizes give per-point limits from the same formula.
    sizes = [50 + (i % 3) * 10 for i in range(30)]
    varied = chart.fit(counts, sizes=sizes)
    p_varied = Fraction(sum(counts), sum(sizes))
    for upper, size in zip(varied.ucl, sizes, strict=True):
        expected = float(p_varied) + 3 * math.sqrt(float(p_varied * (1 - p_varied) / size))
        assert upper == pytest.approx(expected, rel=1e-9)
