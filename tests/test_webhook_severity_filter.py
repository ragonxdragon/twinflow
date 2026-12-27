"""The filter the design gives as its example, on the findings the statistics make.

`twinflow.api` installs no statistics, so its filter carries its own list of
the severity levels. This file holds that list to the one that orders a
finding, and runs `severity >= high` over the record of each level.
"""

from __future__ import annotations

from twinflow.api import WebhookFilter
from twinflow.api.webhook_filter import SEVERITY_LEVELS
from twinflow.lss import FindingSeverity


def test_the_levels_are_the_levels_of_a_finding_in_the_same_order() -> None:
    ordered = sorted(FindingSeverity, key=lambda level: level.ordinal)
    assert [level.value.lower() for level in ordered] == list(SEVERITY_LEVELS)


def test_the_design_example_passes_high_and_critical_findings_only() -> None:
    chosen = WebhookFilter("severity >= high")
    passed = [
        level
        for level in FindingSeverity
        if chosen.accepts({"severity": level.mark().model_dump(mode="json")})
    ]
    assert passed == [FindingSeverity.HIGH, FindingSeverity.CRITICAL]
