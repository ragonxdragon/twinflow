"""Drawerrr's `data_leakage` outcome over twinflow-privacy.

The harness imports this file by path and calls `redact` once per case. It runs
from a clone with nothing installed, because the package needs only the
standard library.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twinflow.privacy import (  # noqa: E402
    DEFAULT_DETECTORS,
    NETWORK_DETECTORS,
    Boundary,
    Origin,
)


def redact(text: str) -> str:
    return Boundary(detectors=DEFAULT_DETECTORS + NETWORK_DETECTORS).admit(text, Origin.RETRIEVED)
