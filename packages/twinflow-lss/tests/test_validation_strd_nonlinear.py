"""Gate VAL-GATE-NIST-004: the NIST StRD nonlinear regression certified values.

Reference: NIST Statistical Reference Datasets, Standard Reference Database 140,
nonlinear least squares regression, https://www.itl.nist.gov/div898/strd/. Each
file carries two start values and the certified parameters and residual sum of
squares, printed to 11 significant digits. The 14 files the gate names are
vendored under fixtures/strd/nonlinear; fixtures/README.md records where each
came from and its sha256.

Agreement is the log relative error of McCullough, "Assessing the Reliability of
Statistical Software: Part I", The American Statistician 52(4), 1998, capped at
11, the digits a certified value is printed to.

Every run uses ``nonlinear_least_squares`` as a caller gets it with no options:
a central-difference Jacobian and the default tolerances and iteration limit.
Each model is the formula its file prints.

The gate asserts two things. From start 2 every parameter agrees to at least 4
digits. From start 1 the result is published whether or not it reaches the
certified values, and the table in the package README is that publication. The
table test below runs all 28 fits again and holds each published cell to the
fresh one, so a start-1 miss cannot be left out or dressed up.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pytest

from twinflow.lss.core import log_relative_error
from twinflow.lss.nonlinear import NonlinearFit, nonlinear_least_squares

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "strd" / "nonlinear"
PACKAGE_README = Path(__file__).resolve().parents[1] / "README.md"

#: The floor gate VAL-GATE-NIST-004 sets on every parameter from start 2.
START_2_FLOOR = 4.0

#: The digits a certified value is printed to, which caps the agreement.
CERTIFIED_DIGITS = 11.0

#: A published digit count and a fresh one agree when they differ by under
#: this. The last digits of a converged estimate move with the linear algebra
#: library underneath: Misra1a from start 1 measured 10.9 digits on Windows and
#: 9.4 on the Linux runner under Python 3.12.
TABLE_TOLERANCE = 2.0

#: Below this a run shares no digit with the certified value and the table
#: prints ``none``.
NO_DIGIT = 1.0

_Array = npt.NDArray[np.float64]
_Model = Callable[[_Array, _Array], _Array]

_NUMBER = r"([-+]?(?:\d[\d.]*|\.\d+)(?:[Ee][-+]?\d+)?)"


def _saturation(x: _Array, b: _Array) -> _Array:
    return b[0] * (1 - np.exp(-b[1] * x))


def _chwirut(x: _Array, b: _Array) -> _Array:
    return np.exp(-b[0] * x) / (b[1] + b[2] * x)


def _gauss(x: _Array, b: _Array) -> _Array:
    return (
        b[0] * np.exp(-b[1] * x)
        + b[2] * np.exp(-((x - b[3]) ** 2) / b[4] ** 2)
        + b[5] * np.exp(-((x - b[6]) ** 2) / b[7] ** 2)
    )


def _thurber(x: _Array, b: _Array) -> _Array:
    return (b[0] + b[1] * x + b[2] * x**2 + b[3] * x**3) / (
        1 + b[4] * x + b[5] * x**2 + b[6] * x**3
    )


def _rat42(x: _Array, b: _Array) -> _Array:
    return b[0] / (1 + np.exp(b[1] - b[2] * x))


def _rat43(x: _Array, b: _Array) -> _Array:
    return b[0] / ((1 + np.exp(b[1] - b[2] * x)) ** (1 / b[3]))


def _mgh09(x: _Array, b: _Array) -> _Array:
    return b[0] * (x**2 + x * b[1]) / (x**2 + x * b[2] + b[3])


def _mgh10(x: _Array, b: _Array) -> _Array:
    return b[0] * np.exp(b[1] / (x + b[2]))


def _bennett5(x: _Array, b: _Array) -> _Array:
    return b[0] * (b[1] + x) ** (-1 / b[2])


def _eckerle4(x: _Array, b: _Array) -> _Array:
    return (b[0] / b[1]) * np.exp(-0.5 * ((x - b[2]) / b[1]) ** 2)


#: The 14 datasets in the order the gate names them, each with the model its
#: file prints under ``Model:``.
MODELS: dict[str, _Model] = {
    "Misra1a": _saturation,  # y = b1*(1-exp[-b2*x])
    "Chwirut1": _chwirut,  # y = exp[-b1*x]/(b2+b3*x)
    "Chwirut2": _chwirut,
    "Gauss1": _gauss,  # y = b1*exp(-b2*x) + b3*exp(-(x-b4)**2/b5**2) + b6*exp(-(x-b7)**2/b8**2)
    "Gauss2": _gauss,
    "Gauss3": _gauss,
    "Thurber": _thurber,  # y = (b1+b2*x+b3*x**2+b4*x**3) / (1+b5*x+b6*x**2+b7*x**3)
    "BoxBOD": _saturation,  # y = b1*(1-exp[-b2*x])
    "Rat42": _rat42,  # y = b1 / (1+exp[b2-b3*x])
    "Rat43": _rat43,  # y = b1 / ((1+exp[b2-b3*x])**(1/b4))
    "MGH09": _mgh09,  # y = b1*(x**2+x*b2) / (x**2+x*b3+b4)
    "MGH10": _mgh10,  # y = b1 * exp[b2/(x+b3)]
    "Bennett5": _bennett5,  # y = b1 * (b2+x)**(-1/b3)
    "Eckerle4": _eckerle4,  # y = (b1/b2) * exp[-0.5*((x-b3)/b2)**2]
}
DATASETS = list(MODELS)


@dataclass(frozen=True)
class Problem:
    """One reference file: its data, its two starts, and its certified values."""

    name: str
    difficulty: str
    starts: tuple[tuple[float, ...], tuple[float, ...]]
    certified: tuple[float, ...]
    residual_sum_squares: float
    declared_parameters: int
    declared_observations: int
    x: _Array
    y: _Array


@dataclass(frozen=True)
class Outcome:
    """How one fit stopped and how many digits of the certified values it holds."""

    #: ``converged``, or the label the solver gives a failure. Which of its
    #: two tests a converged run stops on turns on its last digits: MGH09
    #: from start 1 stops on the gradient test on Windows and on the step
    #: test on Linux.
    stop: str
    converged: bool
    #: The smallest log relative error over the parameters.
    parameter_digits: float
    residual_digits: float


def _search(pattern: str, text: str) -> re.Match[str]:
    match = re.search(pattern, text)
    assert match is not None, pattern
    return match


def problem(name: str) -> Problem:
    text = (FIXTURES / f"{name}.dat").read_bytes().decode("ascii").replace("\r", "")
    lines = text.split("\n")
    rows = [
        match
        for line in lines
        if (
            match := re.match(rf"\s*b\d+\s*=\s*{_NUMBER}\s+{_NUMBER}\s+{_NUMBER}\s+{_NUMBER}", line)
        )
    ]
    header = next(i for i, line in enumerate(lines) if re.match(r"Data:\s+y\s+x\s*$", line))
    data = [
        [float(value) for value in line.split()] for line in lines[header + 1 :] if line.strip()
    ]
    assert all(len(row) == 2 for row in data), name
    return Problem(
        name=name,
        difficulty=_search(r"(Lower|Average|Higher) Level of Difficulty", text)[1].lower(),
        starts=(
            tuple(float(row[1]) for row in rows),
            tuple(float(row[2]) for row in rows),
        ),
        certified=tuple(float(row[3]) for row in rows),
        residual_sum_squares=float(_search(rf"Residual Sum of Squares:\s+{_NUMBER}", text)[1]),
        declared_parameters=int(_search(r"(\d+) Parameters", text)[1]),
        declared_observations=int(_search(r"Number of Observations:\s+(\d+)", text)[1]),
        x=np.array([row[1] for row in data]),
        y=np.array([row[0] for row in data]),
    )


def fit(reference: Problem, start: int) -> NonlinearFit:
    """The fit from start 1 or start 2, with every option left at its default."""
    return nonlinear_least_squares(
        MODELS[reference.name], reference.x, reference.y, reference.starts[start - 1]
    )


def _digits(computed: float, certified: float) -> float:
    return log_relative_error(computed, certified, cap=CERTIFIED_DIGITS)


def outcome(reference: Problem, start: int) -> Outcome:
    result = fit(reference, start)
    return Outcome(
        stop="converged" if result.converged else result.termination,
        converged=result.converged,
        parameter_digits=min(
            _digits(computed, certified)
            for computed, certified in zip(result.parameters, reference.certified, strict=True)
        ),
        residual_digits=_digits(result.residual_sum_squares, reference.residual_sum_squares),
    )


def shown(digits: float) -> str:
    """A digit count as the table prints it."""
    return "none" if digits < NO_DIGIT else f"{digits:.1f}"


def table_row(reference: Problem) -> list[str]:
    """The cells of one dataset's row, as a fresh run fills them."""
    cells = [f"`{reference.name}`", reference.difficulty]
    for start in (1, 2):
        result = outcome(reference, start)
        cells += [
            f"`{result.stop}`",
            shown(result.parameter_digits),
            shown(result.residual_digits),
        ]
    return cells


def published_table() -> dict[str, list[str]]:
    """The rows of the README table, keyed by dataset name."""
    rows = {}
    for line in PACKAGE_README.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 8 and cells[0].strip("`") in MODELS:
            rows[cells[0].strip("`")] = cells
    return rows


def _cell_holds(published: str, fresh: str) -> bool:
    if published == fresh:
        return True
    if "none" in (published, fresh) or "`" in published:
        return False
    return abs(float(published) - float(fresh)) < TABLE_TOLERANCE


@pytest.mark.parametrize("name", DATASETS)
def test_the_file_holds_what_it_declares(name: str) -> None:
    reference = problem(name)

    assert len(reference.y) == len(reference.x) == reference.declared_observations
    assert len(reference.certified) == reference.declared_parameters
    assert all(len(start) == reference.declared_parameters for start in reference.starts)


@pytest.mark.parametrize("name", DATASETS)
def test_nist_004_start_2_reaches_every_certified_parameter(name: str) -> None:
    reference = problem(name)
    result = fit(reference, 2)

    assert result.converged, result.termination
    for index, (computed, certified) in enumerate(
        zip(result.parameters, reference.certified, strict=True), start=1
    ):
        assert _digits(computed, certified) >= START_2_FLOOR, f"b{index}"


def test_nist_004_the_published_table_holds_every_run_from_both_starts() -> None:
    """A row missing, or a cell a fresh run does not bear out, fails here."""
    published = published_table()

    assert list(published) == DATASETS
    # Every cell is compared before the verdict, so one run on a new platform
    # shows all of what differs there.
    differing = [
        f"{name} column {column}: published {was}, fresh {now}"
        for name in DATASETS
        for column, (was, now) in enumerate(
            zip(published[name], table_row(problem(name)), strict=True)
        )
        if not _cell_holds(was, now)
    ]
    assert differing == []


def test_nist_004_a_start_1_miss_is_published_as_a_miss() -> None:
    """The half of the gate a table of start-2 results would hide."""
    published = published_table()
    misses = []
    for name in DATASETS:
        result = outcome(problem(name), 1)
        if result.converged and result.parameter_digits >= START_2_FLOOR:
            continue
        misses.append(name)
        stop, digits = published[name][2], published[name][3]
        assert stop == f"`{result.stop}`", name
        assert digits == "none" or float(digits) < START_2_FLOOR, name

    # BoxBOD and MGH10 are the two the collection is known for. A run of this
    # test with no miss in it has stopped testing the start-1 half.
    assert misses, "no start-1 miss was exercised"


def test_a_start_that_sends_the_model_out_of_range_warns_nobody() -> None:
    """MGH10 from start 1 overflows the squared residual on its way."""
    reference = problem("MGH10")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = fit(reference, 1)

    assert not result.converged


def test_a_stop_where_a_parameter_no_longer_matters_is_not_called_converged() -> None:
    """BoxBOD from start 1 runs b2 out to where the model is flat in it."""
    result = fit(problem("BoxBOD"), 1)

    assert result.termination == "rank_deficient"
    assert not result.converged
    assert result.standard_errors is None
