"""The exceptions this package raises.

Every error is a ``ValueError`` subclass, so a caller that only wants to know
"the input was wrong" catches one type, and a caller that wants to branch on why
catches the specific one. The message always names the input that failed and
what would make it pass.
"""

from __future__ import annotations

__all__ = [
    "InsufficientDataError",
    "LssError",
    "RankDeficientError",
    "SingularCovarianceError",
    "UnbalancedDesignError",
    "UnsupportedChartError",
]


class LssError(ValueError):
    """Base class for every input error this package raises."""


class InsufficientDataError(LssError):
    """Too few observations for the statistic, or for the baseline a fit requires."""


class RankDeficientError(LssError):
    """A least squares design whose columns are linearly dependent."""


class SingularCovarianceError(LssError):
    """A covariance with no inverse: a baseline whose variables are linearly dependent."""


class UnbalancedDesignError(LssError):
    """A gage study whose cells hold different replicate counts."""


class UnsupportedChartError(LssError):
    """A chart type `ControlChart` does not fit: one not built yet, or one another module fits."""
