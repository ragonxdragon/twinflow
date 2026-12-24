"""Gates VAL-GATE-NIST-001, NIST-002, and NIST-003: the NIST StRD certified values.

Reference: NIST Statistical Reference Datasets, Standard Reference Database 140,
https://www.itl.nist.gov/div898/strd/, certified values computed in multiple
precision and printed to 15 significant digits. The files are vendored under
fixtures/strd; fixtures/README.md records where each came from and its sha256.

Agreement is the log relative error of McCullough, "Assessing the Reliability of
Statistical Software: Part I", The American Statistician 52(4), 1998, capped at
15: the number of significant digits that agree.

NumAcc4 carries a floor of 10 rather than 13 in gate NIST-001. Its values are
10000000.1, 10000000.2, and 10000000.3, which a binary double holds only to
about 9 significant digits of their spread, so any estimator that works on the
parsed doubles loses digits before it starts. This package reads each value as
the decimal it prints as (twinflow.lss._exact) and reaches the cap anyway; the
floor stays at the gate's 10 because that is what the gate asserts.

NIST-003 names the solver: Householder QR of the column-scaled design, refined
by the corrected semi-normal equations of Bjorck (1987) on exactly computed
gradients. The cross-product matrix X^T X is never formed, and
``test_the_solver_is_qr_not_the_normal_equations`` holds the code to that.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path

import pytest

from twinflow.lss import core
from twinflow.lss.core import least_squares, log_relative_error, polynomial_fit, summarize
from twinflow.lss.hypothesis import one_way_anova

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "strd"
README = Path(__file__).resolve().parent / "fixtures" / "README.md"

UNIVARIATE = ["Lottery", "Lew", "Mavro", "Michelso", "NumAcc1", "NumAcc2", "NumAcc3", "NumAcc4",
              "PiDigits"]  # fmt: skip
ANOVA = ["SiRstv", "SmLs01", "SmLs02", "SmLs03", "AtmWtAg", "SmLs04", "SmLs05", "SmLs06",
         "SmLs07", "SmLs08", "SmLs09"]  # fmt: skip
REGRESSION = ["Norris", "Pontius", "NoInt1", "NoInt2", "Filip", "Longley", "Wampler1",
              "Wampler2", "Wampler3", "Wampler4", "Wampler5"]  # fmt: skip

_NUMBER = r"([-+]?(?:\d[\d.]*|\.\d+)(?:[Ee][-+]?\d+)?)"


def _search(pattern: str, text: str) -> re.Match[str]:
    """The first match of ``pattern``; a reference file without it fails the test."""
    match = re.search(pattern, text)
    assert match is not None, pattern
    return match


def _lines(path: Path) -> list[str]:
    return path.read_bytes().decode("ascii").replace("\r", "").split("\n")


def _data_rows(lines: list[str]) -> list[list[str]]:
    start = max(i for i, line in enumerate(lines) if line.startswith("Data:"))
    rows = []
    for line in lines[start + 1 :]:
        fields = line.split()
        if fields and all(re.fullmatch(_NUMBER, field) for field in fields):
            rows.append(fields)
    return rows


def _declared_count(text: str) -> int:
    match = re.search(r"Number of Observations:\s+(\d+)", text) or re.search(
        r"(\d+)\s+Observations", text
    )
    assert match is not None, "no observation count"
    return int(match.group(1))


def univariate(name: str) -> tuple[dict[str, float], list[float]]:
    lines = _lines(FIXTURES / "univariate" / f"{name}.dat")
    text = "\n".join(lines)
    assert len(_data_rows(lines)) == _declared_count(text), name
    certified = {
        "mean": float(_search(r"Sample Mean\s+ybar:\s+" + _NUMBER, text).group(1)),
        "sd": float(_search(r"\(denom\. = n-1\)\s+s:\s+" + _NUMBER, text).group(1)),
        "r1": float(_search(r"r\(1\):\s+" + _NUMBER, text).group(1)),
    }
    return certified, [float(row[0]) for row in _data_rows(lines)]


def anova(name: str) -> tuple[dict[str, float], list[list[float]], str]:
    lines = _lines(FIXTURES / "anova" / f"{name}.dat")
    text = "\n".join(lines)
    assert len(_data_rows(lines)) == _declared_count(text), name
    between = _search(rf"Between \w+\s+\d+\s+{_NUMBER}\s+{_NUMBER}\s+{_NUMBER}", text)
    within = _search(rf"Within \w+\s+\d+\s+{_NUMBER}\s+{_NUMBER}", text)
    difficulty = _search(r"(Lower|Average|Higher) Level of Difficulty", text).group(1)
    certified = {
        "ss_between": float(between.group(1)),
        "ms_between": float(between.group(2)),
        "f": float(between.group(3)),
        "ss_within": float(within.group(1)),
        "ms_within": float(within.group(2)),
        "r_squared": float(_search(r"Certified R-Squared\s+" + _NUMBER, text).group(1)),
        "residual_sd": float(_search(r"Standard Deviation\s+" + _NUMBER, text).group(1)),
    }
    groups: dict[int, list[float]] = {}
    for treatment, response in _data_rows(lines):
        groups.setdefault(int(treatment), []).append(float(response))
    return certified, [groups[key] for key in sorted(groups)], difficulty


def regression(name: str) -> tuple[dict[str, float], list[list[float]]]:
    lines = _lines(FIXTURES / "regression" / f"{name}.dat")
    assert len(_data_rows(lines)) == _declared_count("\n".join(lines)), name
    certified = {}
    for line in lines:
        match = re.match(rf"\s+B(\d+)\s+{_NUMBER}\s+{_NUMBER}\s*$", line)
        if match:
            certified[f"B{match.group(1)}"] = float(match.group(2))
        match = re.match(rf"\s+Standard Deviation\s+{_NUMBER}\s*$", line)
        if match:
            certified["residual_sd"] = float(match.group(1))
    return certified, [[float(v) for v in row] for row in _data_rows(lines)]


# VAL-GATE-NIST-001


@pytest.mark.parametrize("name", UNIVARIATE)
def test_nist_001_univariate_summary_statistics(name: str) -> None:
    certified, values = univariate(name)
    summary = summarize(values)
    assert summary.sd is not None and summary.lag1_autocorrelation is not None
    floor = 10.0 if name == "NumAcc4" else 13.0
    lre = {
        "mean": log_relative_error(summary.mean, certified["mean"]),
        "sd": log_relative_error(summary.sd, certified["sd"]),
        "r1": log_relative_error(summary.lag1_autocorrelation, certified["r1"]),
    }
    assert min(lre.values()) >= floor, (name, lre)


# VAL-GATE-NIST-002


@pytest.mark.parametrize("name", ANOVA)
def test_nist_002_one_way_anova(name: str) -> None:
    certified, groups, difficulty = anova(name)
    table = one_way_anova(groups)
    floor = 8.0 if name in ("SmLs07", "SmLs08", "SmLs09") else 10.0
    lre = {
        "f": log_relative_error(table.f, certified["f"]),
        "ms_between": log_relative_error(table.ms_between, certified["ms_between"]),
        "ms_within": log_relative_error(table.ms_within, certified["ms_within"]),
    }
    assert min(lre.values()) >= floor, (name, difficulty, lre)
    # Reported beside the gated three, held to the same floor.
    for key in ("ss_between", "ss_within", "r_squared", "residual_sd"):
        assert log_relative_error(getattr(table, key), certified[key]) >= floor, (name, key)


def test_nist_002_floors_follow_the_printed_difficulty() -> None:
    """The 8-digit floor applies exactly to the sets the source prints as Higher."""
    higher = {name for name in ANOVA if anova(name)[2] == "Higher"}
    assert higher == {"SmLs07", "SmLs08", "SmLs09"}


# VAL-GATE-NIST-003


def _fit(name: str, rows: list[list[float]], n_coefficients: int):
    y = [row[0] for row in rows]
    if name == "Longley":
        return least_squares([row[1:] for row in rows], y)
    x = [row[1] for row in rows]
    if name.startswith("NoInt"):
        return polynomial_fit(x, y, 1, intercept=False)
    return polynomial_fit(x, y, n_coefficients - 1)


@pytest.mark.parametrize("name", REGRESSION)
def test_nist_003_linear_regression(name: str) -> None:
    certified, rows = regression(name)
    keys = sorted((k for k in certified if k.startswith("B")), key=lambda k: int(k[1:]))
    fit = _fit(name, rows, len(keys))
    floor = 7.0 if name == "Filip" else 10.0
    lre = {
        key: log_relative_error(value, certified[key])
        for key, value in zip(keys, fit.coefficients, strict=True)
    }
    lre["residual_sd"] = log_relative_error(fit.residual_sd, certified["residual_sd"])
    assert min(lre.values()) >= floor, (name, lre)


def test_the_solver_is_qr_not_the_normal_equations() -> None:
    """The falsifier of NIST-003 names the normal equations, so the code is read for them.

    The solver must factor the design with QR, and nothing in the module may
    form the cross-product matrix: no ``X.T @ X``, ``np.dot(X.T, X)``, or a
    ``numpy.linalg.solve`` / ``inv`` that would only make sense on one.
    """
    source = Path(core.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "qr" in called
    assert not called & {"solve", "inv", "pinv", "lstsq", "cholesky"}
    matmuls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.MatMult)
    ]
    for node in matmuls:
        left = ast.unparse(node.left)
        assert not left.endswith(".T") or "q" in left.lower(), ast.unparse(node)
    solver = core.LeastSquaresFit.model_fields["solver"].default
    assert solver == "householder_qr_with_csne_refinement"


def test_the_vendored_files_match_their_recorded_checksums() -> None:
    """A reference file edited to make a failing test pass shows up here."""
    recorded = dict(re.findall(r"\| `(strd/[^`]+)`\s+\| `([0-9a-f]{64})` \|", README.read_text()))
    vendored = {path.relative_to(FIXTURES.parent).as_posix() for path in FIXTURES.rglob("*.dat")}
    # Every file on disk has a recorded checksum, the nonlinear files of
    # test_validation_strd_nonlinear.py included, and no row names a file that is gone.
    assert set(recorded) == vendored
    assert len(recorded) == len(UNIVARIATE) + len(ANOVA) + len(REGRESSION) + 14
    for relative, digest in sorted(recorded.items()):
        path = FIXTURES.parent / relative
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, relative
