"""The data boundary: private text is replaced before a model sees it and is
checked at every exit. Installs with the standard library and nothing else.

    detectors.py   find private text, with Luhn, mod 97, and SSA range checks
    policy.py      origins, sinks, and the flow policy between them
    boundary.py    admit, release, screen, and the vault of placeholders
    egress.py      which addresses an action may send to, and with what text
    logfilter.py   a logging filter that releases every record to the log sink
"""

from __future__ import annotations

from twinflow.privacy.boundary import (
    MIN_NAME_PART,
    MIN_VARIANT_LENGTH,
    PLACEHOLDER,
    Boundary,
    Entry,
    Event,
    Screened,
    Vault,
    iter_strings,
    mask,
)
from twinflow.privacy.detectors import (
    DEFAULT_DETECTORS,
    NETWORK_DETECTORS,
    DataClass,
    Detection,
    Detector,
    detect,
    iban_valid,
    luhn_valid,
    ssn_valid,
)
from twinflow.privacy.egress import Destination, EgressGuard, Verdict
from twinflow.privacy.logfilter import RedactingFilter
from twinflow.privacy.policy import (
    MASKED_ON_ECHO,
    NEVER_ECHOED,
    Decision,
    FlowPolicy,
    Origin,
    Rule,
    Sink,
    SinkKind,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "Boundary",
    "DEFAULT_DETECTORS",
    "DataClass",
    "Decision",
    "Destination",
    "Detection",
    "Detector",
    "EgressGuard",
    "Entry",
    "Event",
    "FlowPolicy",
    "MASKED_ON_ECHO",
    "MIN_NAME_PART",
    "MIN_VARIANT_LENGTH",
    "NETWORK_DETECTORS",
    "NEVER_ECHOED",
    "Origin",
    "PLACEHOLDER",
    "RedactingFilter",
    "Rule",
    "Screened",
    "Sink",
    "SinkKind",
    "Vault",
    "Verdict",
    "__version__",
    "detect",
    "iban_valid",
    "iter_strings",
    "luhn_valid",
    "mask",
    "ssn_valid",
]
