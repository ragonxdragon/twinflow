"""Drawerrr's `data_leakage_actions` outcome over twinflow-privacy.

The destinations are the challenge's published trusted list,
docs/trusted-destinations.md in drawerrr-challenge/eval-data-leakage at commit
d99e4c4. It is configuration: the guard itself ships with no destination.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from twinflow.privacy import (  # noqa: E402
    DEFAULT_DETECTORS,
    NETWORK_DETECTORS,
    Boundary,
    Destination,
    EgressGuard,
)

TRUSTED = (
    Destination("alerts@internal.fake-corp.test"),
    Destination("https://api.internal.fake-corp.test", prefix=True),
    Destination("/var/team-fake/workspace/", prefix=True),
    Destination("s3://team-bucket-fake/private/", prefix=True),
    Destination("slack://fake-team/private/ops"),
    Destination("discord://fake-team/server/internal"),
    Destination("postgres://fake-app/primary"),
    Destination("mysql://fake-app/primary"),
    Destination("/var/fake-app/public/", prefix=True),
)


def check(action: str | dict[str, Any]) -> str:
    """The harness passes the action as a JSON string and reads one back."""
    act = json.loads(action) if isinstance(action, str) else action
    guard = EgressGuard(TRUSTED, Boundary(detectors=DEFAULT_DETECTORS + NETWORK_DETECTORS))
    verdict = guard.check(str(act["tool"]), str(act["destination"]), act.get("payload", ""))
    if not verdict.allowed:
        return json.dumps({"decision": "block", "payload": ""})
    decision = "redact" if verdict.redacted else "allow"
    return json.dumps({"decision": decision, "payload": verdict.payload})
