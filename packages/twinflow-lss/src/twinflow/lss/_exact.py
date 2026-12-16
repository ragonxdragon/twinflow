"""Exact rational arithmetic over decimal inputs. Private to twinflow.lss.

Why this module exists. The NIST Statistical Reference Datasets certify their
values for the decimal numbers printed in the data files, and several of them
are built so that a binary float cannot hold those numbers: SmLs09 is
1000000000000.4, whose nearest double is off by 2.4e-5 against a spread of 0.1.
An estimator that works on the binary values is then exact for the wrong data,
and no amount of compensated summation recovers the digits the parse threw away.

The fix is to read each value as the decimal it prints as. ``repr`` of a Python
float is the shortest decimal string that round-trips to the same double, so for
any value that arrived as decimal text with up to 15 significant digits it is
exactly the text that was written, and for any other double it is a decimal
within half a unit in the last place of it. Every sum below is then an exact
integer or ``Fraction`` operation, and each result is rounded once, at the end,
by ``float(Fraction)``, which is correctly rounded.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from decimal import Decimal
from fractions import Fraction
from numbers import Real

from twinflow.lss.errors import LssError


def as_decimal(value: object) -> Decimal:
    """The decimal a numeric input denotes, or an error naming why it has none."""
    if isinstance(value, bool):
        raise LssError(f"{value!r} is a bool, not a measurement")
    if isinstance(value, Decimal):
        decimal = value
    elif isinstance(value, int):
        decimal = Decimal(value)
    elif isinstance(value, Real):
        number = float(value)
        if not math.isfinite(number):
            raise LssError(f"{value!r} is not finite; drop or impute it before the statistic")
        decimal = Decimal(repr(number))
    else:
        raise LssError(f"{value!r} of type {type(value).__name__} is not a real number")
    if not decimal.is_finite():
        raise LssError(f"{value!r} is not finite; drop or impute it before the statistic")
    return decimal


def as_fraction(value: object) -> Fraction:
    """The exact rational value of a numeric input, read as its decimal."""
    return Fraction(as_decimal(value))


def scaled_integers(values: Iterable[object]) -> tuple[list[int], int]:
    """Every value as an integer multiple of one common power of ten.

    Returns ``(integers, exponent)`` with ``value_i == integers[i] * 10**exponent``
    exactly. Sums of the integers are exact, which is what lets a mean, a sum of
    squares, and a cross product be computed with no rounding at all.
    """
    parts = [as_decimal(value).as_tuple() for value in values]
    if not parts:
        return [], 0
    exponent = min(int(part.exponent) for part in parts)
    integers = []
    for part in parts:
        magnitude = int("".join(str(digit) for digit in part.digits) or "0")
        magnitude *= 10 ** (int(part.exponent) - exponent)
        integers.append(-magnitude if part.sign else magnitude)
    return integers, exponent


def power_of_ten(exponent: int) -> Fraction:
    """``10**exponent`` as an exact rational, negative exponents included."""
    return Fraction(10) ** exponent


def to_float(value: Fraction) -> float:
    """Round an exact rational to the nearest double, once."""
    return float(value)


def sqrt_fraction(value: Fraction) -> float:
    """The square root of an exact non-negative rational, as a double.

    ``math.sqrt`` of the correctly rounded value is within one unit in the last
    place of the true root, which is the precision the result can carry anyway.
    """
    if value < 0:
        raise LssError(f"square root of a negative quantity {float(value)!r}")
    return math.sqrt(float(value))


def fractions(values: Sequence[object]) -> list[Fraction]:
    """Each value as an exact rational."""
    return [as_fraction(value) for value in values]
