"""Cycle-time findings: a slowdown is found, and a healthy right tail is not."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import pytest

from twinflow.lss import CycleTimeStandard, cycle_time_findings
from twinflow.lss.errors import LssError
from twinflow.rng import StreamRegistry

TICK_HZ = 1_000_000
STREAM = "lss.testing.cycle_time"
STANDARD = CycleTimeStandard(median_s=60.0, log_sigma=0.45)


@dataclass(frozen=True)
class Event:
    type: str
    twinflowsimts: str
    data: dict[str, Any]


def completions(durations: list[float], station: str = "putaway-01") -> list[Event]:
    return [
        Event(
            "twinflow.twin.activity_completed",
            str((index + 1) * 600 * TICK_HZ),
            {"station_id": station, "case_id": f"plt-{index:04d}", "duration_s": duration},
        )
        for index, duration in enumerate(durations)
    ]


def draws(n: int) -> list[float]:
    registry = StreamRegistry(base_seed=20260813)
    registry.register(STREAM)
    stream = registry.get(STREAM)
    return [60.0 * math.exp(0.45 * float(z)) for z in stream.standard_normal(n)]


def judge(events: list[Event], standards=None):
    return cycle_time_findings(
        events, standards or {"putaway-01": STANDARD}, run_id="r1", tick_hz=TICK_HZ
    )


def test_one_very_slow_pallet_is_named_with_the_rule_that_caught_it():
    (finding,) = judge(completions([60.0, 55.0, 60.0 * math.exp(3.1 * 0.45), 65.0]))

    assert finding.severity.level == "HIGH"
    assert finding.subject.value == "putaway-01"
    assert finding.detected_sim_time == 1800.0
    assert finding.evidence["rule_id"] == "we.1"
    assert finding.evidence["rule_statement"] == "one point beyond 3 sigma"
    assert finding.evidence["case_ids"] == ["plt-0002"]
    assert finding.evidence["direction"] == "above"


def test_a_process_that_slows_by_half_is_found_after_it_slows():
    healthy = draws(40)
    slowed = [duration * 1.5 for duration in draws(80)[40:]]

    after = [f for f in judge(completions(healthy + slowed)) if f.evidence_window.end_index >= 40]

    assert any(f.evidence["direction"] == "above" for f in after)


def test_the_right_tail_of_a_healthy_process_stays_near_the_published_rate():
    """One point beyond 3 sigma happens by chance 27 times in 10,000 for a normal
    quantity. The same durations charted in raw seconds would fire far more often,
    which is why the chart is on the log scale."""
    durations = draws(4000)
    beyond = [f for f in judge(completions(durations)) if f.evidence["rule_id"] == "we.1"]
    points = sum(f.evidence_window.n_points for f in beyond)
    mean_s = 60.0 * math.exp(0.45**2 / 2)
    sd_s = mean_s * math.sqrt(math.exp(0.45**2) - 1)

    assert points <= 25
    assert sum(abs(d - mean_s) > 3 * sd_s for d in durations) > 2 * points


def test_a_signal_is_raised_once_and_not_once_per_rule_set():
    findings = judge(completions([60.0] * 3 + [60.0 * math.exp(2.2 * 0.45)] * 2))

    assert [f.evidence["rule_id"] for f in findings] == ["we.2"]


def test_other_events_and_stations_without_a_standard_are_left_alone():
    events = [
        Event("twinflow.twin.wip_sampled", "0", {"station_id": "putaway-01"}),
        *completions([900.0] * 5, station="unknown-01"),
    ]

    assert judge(events) == []


def test_the_same_log_raises_the_same_findings():
    events = completions(draws(60))

    assert judge(events) == judge(events)


@pytest.mark.parametrize(("median_s", "log_sigma"), [(0.0, 0.4), (60.0, 0.0), (-1.0, 0.4)])
def test_a_standard_that_defines_no_chart_is_refused(median_s: float, log_sigma: float):
    with pytest.raises(LssError):
        CycleTimeStandard(median_s=median_s, log_sigma=log_sigma)
