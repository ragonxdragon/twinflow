"""Health scoring and time to detect: INV-HS-1 to INV-HS-5, INV-HS-7, and INV-MTTD-1.

docs/design/iot-fleet.md 7.2 states the invariants and 5.13 the rules behind
them. INV-HS-6, the bounded transition count, is a property of the registry's
lifecycle and is held in test_registry.py.
"""

from __future__ import annotations

import itertools
import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.fleet import (
    DetectedFault,
    DetectionHistory,
    DetectionPrior,
    DetectionPriorEntry,
    DetectionTable,
    FmeaMode,
    HealthConfig,
    HealthError,
    HealthScorer,
    InjectedFault,
    LeakageError,
    MissingPriorError,
    MttdAccountant,
    MttdConfig,
    OccurrenceHistory,
    OccurrencePrior,
    OccurrencePriorEntry,
    OccurrenceTable,
    RatingBand,
    health_product,
    rpn_collisions,
)

MODES = ["bearing_wear", "belt_slip", "junction_open", "winding_hot"]


def _scorer(**config) -> HealthScorer:
    return HealthScorer(
        config=HealthConfig(**config),
        occurrence_prior=OccurrencePrior(
            entries=tuple(
                OccurrencePriorEntry(
                    mode_id=mode, device_type="motor", rating=4, basis="repo-defined test prior"
                )
                for mode in MODES
            )
        ),
        detection_prior=DetectionPrior(
            entries=tuple(
                DetectionPriorEntry(
                    detector_id="pdm.trend", mode_id=mode, rating=5, basis="repo-defined test prior"
                )
                for mode in MODES
            )
        ),
    )


def _measured(mode_id: str, severity: int, confidence: float, *, o_rate: float, d_ratio: float):
    return FmeaMode(
        mode_id=mode_id,
        detector_id="pdm.trend",
        severity=severity,
        confidence=confidence,
        occurrence_history=OccurrenceHistory(device_hours=1000.0, incidents=round(o_rate * 1000)),
        detection_history=DetectionHistory(
            matched_detections=12, mttd_p90_s=d_ratio * 1000.0, pf_interval_s=1000.0
        ),
    )


rated = st.tuples(st.integers(1, 1000), st.floats(min_value=1e-6, max_value=1.0))
factor_lists = st.lists(rated, min_size=0, max_size=6).map(
    lambda items: [(f"mode-{i:02d}", rpn, c) for i, (rpn, c) in enumerate(items)]
)


@pytest.mark.property
@given(factors=factor_lists)
def test_inv_hs_1_the_score_lies_in_0_to_100(factors):
    assert 0.0 <= health_product(factors) <= 100.0


@pytest.mark.property
@given(factors=factor_lists.filter(bool), data=st.data())
def test_inv_hs_2_the_score_never_rises_with_an_rpn_or_a_confidence(factors, data):
    index = data.draw(st.integers(0, len(factors) - 1))
    mode_id, rpn, confidence = factors[index]
    worse_rpn = data.draw(st.integers(rpn, 1000))
    worse_confidence = data.draw(st.floats(min_value=confidence, max_value=1.0))
    base = health_product(factors)

    higher_rpn = [*factors[:index], (mode_id, worse_rpn, confidence), *factors[index + 1 :]]
    higher_c = [*factors[:index], (mode_id, rpn, worse_confidence), *factors[index + 1 :]]

    assert health_product(higher_rpn) <= base
    assert health_product(higher_c) <= base


@pytest.mark.property
@given(factors=factor_lists, data=st.data())
def test_inv_hs_3_the_score_does_not_depend_on_the_order_modes_were_raised_in(factors, data):
    shuffled = data.draw(st.permutations(factors))

    assert health_product(shuffled) == health_product(factors)


def test_inv_hs_3_holds_through_the_scorer_for_every_order_of_four_modes():
    modes = [
        _measured("bearing_wear", 7, 0.9, o_rate=0.002, d_ratio=0.3),
        _measured("belt_slip", 4, 0.6, o_rate=0.02, d_ratio=0.04),
        _measured("junction_open", 8, 0.8, o_rate=0.0002, d_ratio=0.6),
        _measured("winding_hot", 6, 0.7, o_rate=0.05, d_ratio=0.15),
    ]
    scorer = _scorer()

    scores = {
        scorer.score("conv-02-motor", "motor", order).health_score
        for order in itertools.permutations(modes)
    }

    assert len(scores) == 1


def test_inv_hs_4_clearing_a_mode_restores_the_score_from_before_it_was_raised():
    scorer = _scorer()
    standing = [
        _measured("belt_slip", 4, 0.6, o_rate=0.02, d_ratio=0.04),
        _measured("winding_hot", 6, 0.7, o_rate=0.05, d_ratio=0.15),
    ]
    before = scorer.score("conv-02-motor", "motor", standing).health_score

    raised = scorer.score(
        "conv-02-motor",
        "motor",
        [*standing, _measured("bearing_wear", 7, 0.9, o_rate=0.002, d_ratio=0.3)],
    ).health_score
    after = scorer.score("conv-02-motor", "motor", standing).health_score

    assert raised < before
    assert abs(after - before) <= math.ulp(before)


@pytest.mark.property
@given(first=rated, second=rated)
def test_inv_hs_5_two_active_modes_score_no_higher_than_either_alone(first, second):
    a = ("mode-a", *first)
    b = ("mode-b", *second)

    both = health_product([a, b])

    assert both <= health_product([a])
    assert both <= health_product([b])


def test_inv_hs_7_a_device_with_no_history_has_a_score_and_names_its_priors():
    scorer = _scorer()
    mode = FmeaMode(mode_id="bearing_wear", detector_id="pdm.trend", severity=7, confidence=0.8)

    score = scorer.score("conv-02-motor", "motor", [mode])

    # S 7, prior O 4, prior D 5: RPN 140. Confidence 0.8 cut by the 0.5 penalty.
    assert score.prior_used == ("detection", "occurrence")
    assert score.active_modes[0].rpn == 140
    assert score.active_modes[0].confidence == pytest.approx(0.4)
    assert score.health_score == pytest.approx(100 * (1 - 0.14 * 0.4))
    assert 0.0 <= score.health_score <= 100.0


def test_a_device_with_no_active_mode_scores_100_and_used_no_prior():
    score = _scorer().score("conv-02-motor", "motor", [])

    assert (score.health_score, score.prior_used, score.active_modes) == (100.0, (), ())


def test_measured_ratings_replace_the_priors_once_there_is_enough_history():
    mode = _measured("bearing_wear", 7, 0.8, o_rate=0.002, d_ratio=0.3)

    score = _scorer().score("conv-02-motor", "motor", [mode])

    # 0.002 incidents per device-hour is band 6, and a ratio of 0.3 is band 6.
    rated_mode = score.active_modes[0]
    assert (rated_mode.s, rated_mode.o, rated_mode.d, rated_mode.rpn) == (7, 6, 6, 252)
    assert rated_mode.prior_used == ()
    assert rated_mode.confidence == 0.8
    assert score.health_score == pytest.approx(100 * (1 - 0.252 * 0.8))


def test_history_short_of_the_minimum_still_uses_the_prior():
    mode = FmeaMode(
        mode_id="bearing_wear",
        detector_id="pdm.trend",
        severity=7,
        confidence=0.8,
        occurrence_history=OccurrenceHistory(device_hours=167.0, incidents=3),
        detection_history=DetectionHistory(
            matched_detections=9, mttd_p90_s=10.0, pf_interval_s=1000.0
        ),
    )

    score = _scorer().score("conv-02-motor", "motor", [mode])

    assert score.prior_used == ("detection", "occurrence")
    assert (score.active_modes[0].o, score.active_modes[0].d) == (4, 5)


def test_a_mode_with_no_history_and_no_prior_is_refused():
    mode = FmeaMode(mode_id="seal_leak", detector_id="pdm.trend", severity=5, confidence=0.5)

    with pytest.raises(MissingPriorError, match="no occurrence prior"):
        _scorer().score("conv-02-motor", "motor", [mode])


def test_a_mode_listed_twice_is_refused():
    mode = FmeaMode(mode_id="bearing_wear", detector_id="pdm.trend", severity=7, confidence=0.8)

    with pytest.raises(HealthError, match="more than once"):
        _scorer().score("conv-02-motor", "motor", [mode, mode])


def test_the_detection_rating_is_a_function_of_the_ratio_alone():
    table = DetectionTable.default()

    # VG-IOT-06: two devices with the same ratio rate the same.
    assert table.rate(30.0 / 3000.0) == table.rate(2.0 / 200.0) == 1
    assert table.rate(0.0100001) == 2
    assert table.rate(1.0) == 9
    assert table.rate(1.5) == 10
    assert [table.rate(v) for v in (0.0, 0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.75)] == [
        1, 2, 3, 4, 5, 6, 7, 8,
    ]  # fmt: skip


def test_the_occurrence_table_rises_with_the_incident_rate():
    table = OccurrenceTable.default()

    rates = [0.0, 5e-6, 5e-5, 2e-4, 5e-4, 2e-3, 5e-3, 2e-2, 5e-2, 0.5]
    assert [table.rate(rate) for rate in rates] == list(range(1, 11))


def test_a_rating_table_must_rise_and_end_open():
    # A rule broken inside a model reaches the caller as pydantic's
    # ValidationError, which is a ValueError carrying the rule's message.
    with pytest.raises(ValueError, match="no upper bound"):
        OccurrenceTable(bands=(RatingBand(upper=1.0, rating=1),))
    with pytest.raises(ValueError, match="must rise"):
        OccurrenceTable(bands=(RatingBand(upper=2.0, rating=1), RatingBand(upper=1.0, rating=2)))
    with pytest.raises(ValueError, match="never rate lower"):
        OccurrenceTable(
            bands=(RatingBand(upper=1.0, rating=5), RatingBand(upper=math.inf, rating=2))
        )


def test_the_recovery_threshold_is_tied_to_the_hysteresis_band():
    with pytest.raises(ValueError, match="recovered_above must equal"):
        HealthConfig(degraded_below=70.0, recovered_above=80.0)
    with pytest.raises(ValueError, match="failed_below must be below"):
        HealthConfig(failed_below=70.0)
    assert HealthConfig(degraded_below=60.0, recovered_above=68.0, hysteresis_band=8.0)


def test_the_action_priority_method_is_refused_by_name():
    with pytest.raises(ValueError, match="'action_priority' is not built"):
        HealthConfig(method="action_priority")


def test_rpn_collides_on_ordered_triples():
    counts = rpn_collisions()

    # 1000 ordered triples land on 120 distinct products. A product of 100 is
    # shared by 10 x 2 x 5, 2 x 10 x 5, and seven more.
    assert sum(counts.values()) == 1000
    assert len(counts) == 120
    assert counts[1] == 1
    assert counts[1000] == 1
    assert counts[100] == sum(
        1 for s in range(1, 11) for o in range(1, 11) for d in range(1, 11) if s * o * d == 100
    )
    assert counts[100] > 1


# Time to detect.


def _fault(
    instance: int, device: str, inject: float, *, detectable: float, clear=None, channel=None
):
    return InjectedFault(
        instance_id=f"F-MECH-BEARING.{instance:04d}",
        fault_id="F-MECH-BEARING",
        device_id=device,
        mode_id="bearing_wear",
        inject_sim_ts=inject,
        detectable_from_sim_ts=detectable,
        clear_sim_ts=clear,
        channel_id=channel,
    )


def _detection(event: str, device: str, at: float, mode: str = "bearing_wear", channel=None):
    return DetectedFault(
        event_id=event, detector_id="pdm.trend", device_id=device, mode_id_guess=mode,
        detect_sim_ts=at, channel_id=channel,
    )  # fmt: skip


def test_inv_mttd_1_every_summary_carries_the_detection_rate_and_the_censored_count():
    faults = [
        _fault(1, "motor-01", 1000.0, detectable=4000.0, clear=90000.0),
        _fault(2, "motor-02", 2000.0, detectable=6000.0, clear=90000.0),
        _fault(3, "motor-03", 3000.0, detectable=7000.0, clear=90000.0),
    ]
    detections = [_detection("d1", "motor-01", 4600.0), _detection("d2", "motor-02", 9000.0)]

    (summary,) = MttdAccountant().summarize(faults, detections)

    assert summary.fault_class == "F-MECH-BEARING"
    assert (summary.n_injected, summary.n_detected, summary.censored_n) == (3, 2, 1)
    assert summary.detection_rate == pytest.approx(2 / 3)
    assert summary.mttd_mean_s == pytest.approx((600.0 + 3000.0) / 2)
    assert (summary.p50_s, summary.max_s) == (pytest.approx(1800.0), 3000.0)
    # From the start of each effect: 3,600 s and 7,000 s.
    assert summary.mttd_from_onset_mean_s == pytest.approx((3600.0 + 7000.0) / 2)


def test_inv_mttd_1_holds_when_nothing_was_detected():
    (summary,) = MttdAccountant().summarize([_fault(1, "motor-01", 0.0, detectable=10.0)], [])

    assert summary.detection_rate == 0.0
    assert summary.censored_n == 1
    assert summary.mttd_mean_s is None
    assert summary.mttd_from_onset_mean_s is None


@given(
    waits=st.lists(
        st.tuples(
            st.floats(min_value=0.0, max_value=5000.0),
            st.floats(min_value=0.0, max_value=5000.0),
        ),
        min_size=1,
        max_size=6,
    )
)
def test_the_mean_from_the_start_of_the_effect_adds_the_wait_until_it_can_be_seen(waits):
    faults = [
        _fault(index, f"motor-{index}", 1000.0, detectable=1000.0 + unseen, clear=50000.0)
        for index, (unseen, _) in enumerate(waits)
    ]
    detections = [
        _detection(f"d{index}", f"motor-{index}", 1000.0 + unseen + seen)
        for index, (unseen, seen) in enumerate(waits)
    ]

    (summary,) = MttdAccountant().summarize(faults, detections)

    assert summary.mttd_mean_s is not None and summary.mttd_from_onset_mean_s is not None
    assert summary.mttd_from_onset_mean_s >= summary.mttd_mean_s
    assert summary.mttd_from_onset_mean_s == pytest.approx(
        sum(unseen + seen for unseen, seen in waits) / len(waits), abs=1e-6
    )


def test_a_detection_matches_the_earliest_open_fault_on_its_device_and_only_once():
    faults = [
        _fault(1, "motor-01", 1000.0, detectable=2000.0, clear=50000.0),
        _fault(2, "motor-01", 3000.0, detectable=4000.0, clear=50000.0),
    ]
    detections = [
        _detection("d1", "motor-01", 5000.0),
        _detection("d2", "motor-01", 6000.0),
        _detection("d3", "motor-01", 7000.0),
        _detection("d4", "motor-09", 5000.0),
    ]

    outcomes = MttdAccountant().match(faults, detections)

    assert [(o.detected_event_id, o.match_kind, o.injected_fault_id) for o in outcomes] == [
        ("d1", "true_positive", "F-MECH-BEARING.0001"),
        ("d4", "false_positive", None),
        ("d2", "true_positive", "F-MECH-BEARING.0002"),
        ("d3", "false_positive", None),
    ]
    assert outcomes[0].latency_s == 3000.0


def test_two_alarms_inside_one_window_are_one_true_and_one_false_positive():
    # docs/design/variability-and-faults.md F.5 lists this case.
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=5000.0)
    alarms = [_detection("d1", "motor-01", 2000.0), _detection("d2", "motor-01", 3000.0)]

    outcomes = MttdAccountant().match([fault], alarms)

    assert [outcome.match_kind for outcome in outcomes] == ["true_positive", "false_positive"]


def _repeats() -> MttdAccountant:
    return MttdAccountant(config=MttdConfig(repeat_is_false_positive=False))


def test_a_second_detection_of_a_found_fault_is_a_repeat_when_the_setting_says_so():
    faults = [
        _fault(1, "motor-01", 1000.0, detectable=2000.0, clear=50000.0),
        _fault(2, "motor-01", 3000.0, detectable=4000.0, clear=50000.0),
    ]
    detections = [
        _detection("d1", "motor-01", 5000.0),
        _detection("d2", "motor-01", 6000.0),
        _detection("d3", "motor-01", 7000.0),
        _detection("d4", "motor-09", 5000.0),
    ]

    outcomes = _repeats().match(faults, detections)

    # The third detection fits both faults, which are found, and is a repeat
    # of the earlier one. A detection on a device with no fault is not.
    assert [(o.detected_event_id, o.match_kind, o.injected_fault_id) for o in outcomes] == [
        ("d1", "true_positive", "F-MECH-BEARING.0001"),
        ("d4", "false_positive", None),
        ("d2", "true_positive", "F-MECH-BEARING.0002"),
        ("d3", "repeat", "F-MECH-BEARING.0001"),
    ]
    assert (outcomes[3].fault_class, outcomes[3].latency_s) == ("F-MECH-BEARING", 5000.0)
    assert MttdConfig().repeat_is_false_positive is True


def test_a_repeat_is_inside_the_window_of_the_fault_and_of_a_mode_that_fits():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=5000.0)
    first = _detection("d1", "motor-01", 2000.0)

    def second(at: float, mode: str = "bearing_wear") -> str:
        outcomes = _repeats().match([fault], [first, _detection("d2", "motor-01", at, mode)])
        return outcomes[1].match_kind

    assert second(5300.0) == "repeat"
    assert second(5301.0) == "false_positive"
    assert second(3000.0, mode="vibration_high") == "false_positive"


def test_a_detection_after_recorded_leakage_is_the_detection_and_not_a_repeat():
    fault = _fault(1, "motor-01", 1000.0, detectable=4000.0, clear=90000.0)
    detections = [_detection(f"d{at}", "motor-01", float(at)) for at in (2500, 4500, 6000)]
    accountant = MttdAccountant(
        config=MttdConfig(leakage_is_fatal=False, repeat_is_false_positive=False)
    )

    outcomes = accountant.match([fault], detections)

    assert [o.match_kind for o in outcomes] == ["leakage", "true_positive", "repeat"]
    assert [o.latency_s for o in outcomes] == [-1500.0, 500.0, 2000.0]


def test_the_summaries_do_not_count_a_repeat():
    faults = [_fault(1, "motor-01", 1000.0, detectable=2000.0, clear=50000.0)]
    detections = [_detection(f"d{index}", "motor-01", 3000.0 + index) for index in range(4)]

    assert _repeats().summarize(faults, detections) == MttdAccountant().summarize(
        faults, detections
    )
    (summary,) = _repeats().summarize(faults, detections)
    assert (summary.n_detected, summary.mttd_mean_s) == (1, 1000.0)


@given(
    faults=st.lists(
        st.tuples(
            st.sampled_from(["motor-01", "motor-02"]),
            st.floats(min_value=0.0, max_value=5000.0),
            st.floats(min_value=0.0, max_value=2000.0),
            st.one_of(st.none(), st.floats(min_value=0.0, max_value=8000.0)),
        ),
        max_size=5,
    ),
    detections=st.lists(
        st.tuples(
            st.sampled_from(["motor-01", "motor-02", "motor-03"]),
            st.floats(min_value=0.0, max_value=20000.0),
        ),
        max_size=12,
    ),
)
def test_the_setting_turns_some_false_positives_into_repeats_and_changes_nothing_else(
    faults, detections
):
    injected = [
        _fault(
            index,
            device,
            inject,
            detectable=inject + wait,
            clear=None if lasts is None else inject + wait + lasts,
        )
        for index, (device, inject, wait, lasts) in enumerate(faults)
    ]
    detected = [
        _detection(f"d{index}", device, at) for index, (device, at) in enumerate(detections)
    ]
    config = MttdConfig(leakage_is_fatal=False)
    plain = MttdAccountant(config=config).match(injected, detected)
    marked = MttdAccountant(
        config=config.model_copy(update={"repeat_is_false_positive": False})
    ).match(injected, detected)

    assert len(marked) == len(plain)
    found = {o.injected_fault_id for o in plain if o.match_kind == "true_positive"}
    for before, after in zip(plain, marked, strict=True):
        if after.match_kind != "repeat":
            assert after == before
            continue
        assert before.match_kind == "false_positive"
        assert after.detected_event_id == before.detected_event_id
        assert after.injected_fault_id in found
        assert after.latency_s is not None and after.latency_s >= 0.0


def test_a_fault_that_never_clears_closes_its_window_after_the_match_window():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0)
    accountant = MttdAccountant(config=MttdConfig(match_window_s=3600.0))

    inside = accountant.match([fault], [_detection("d1", "motor-01", 4600.0)])
    outside = accountant.match([fault], [_detection("d1", "motor-01", 4601.0)])

    assert [o.match_kind for o in inside] == ["true_positive"]
    assert [o.match_kind for o in outside] == ["false_positive", "miss"]


def test_a_cleared_fault_is_matched_through_the_grace_period_and_not_after():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=5000.0)

    late = MttdAccountant().match([fault], [_detection("d1", "motor-01", 5300.0)])
    too_late = MttdAccountant().match([fault], [_detection("d1", "motor-01", 5301.0)])

    assert late[0].match_kind == "true_positive"
    assert too_late[0].match_kind == "false_positive"


def test_a_guess_matches_another_mode_only_where_the_rule_says_so():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0)
    detection = _detection("d1", "motor-01", 2000.0, mode="vibration_high")

    strict = MttdAccountant().match([fault], [detection])
    mapped = MttdAccountant(compatible_modes={"vibration_high": ["bearing_wear"]}).match(
        [fault], [detection]
    )

    assert strict[0].match_kind == "false_positive"
    assert mapped[0].match_kind == "true_positive"


def test_a_detection_finds_a_fault_of_its_own_channel_and_not_of_another():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0, channel="velocity_rms")
    rule = {"vibration_high": ["bearing_wear"]}

    def kinds(mode: str, channel: str | None) -> list[str]:
        detection = _detection("d1", "motor-01", 2000.0, mode=mode, channel=channel)
        outcomes = MttdAccountant(compatible_modes=rule).match([fault], [detection])
        return [outcome.match_kind for outcome in outcomes]

    for mode in ("bearing_wear", "vibration_high"):
        assert kinds(mode, "velocity_rms") == ["true_positive"]
        assert kinds(mode, "temperature") == ["false_positive", "miss"]
        # An alarm that names no channel is held to the device and the mode.
        assert kinds(mode, None) == ["true_positive"]


def test_an_alarm_on_one_channel_takes_the_fault_of_that_channel_when_two_are_active():
    faults = [
        _fault(1, "motor-01", 0.0, detectable=1000.0, channel="temperature"),
        _fault(2, "motor-01", 500.0, detectable=1000.0, channel="velocity_rms"),
    ]

    outcomes = MttdAccountant().match(
        faults, [_detection("d1", "motor-01", 2000.0, channel="velocity_rms")]
    )

    assert [(o.match_kind, o.injected_fault_id) for o in outcomes] == [
        ("true_positive", "F-MECH-BEARING.0002"),
        ("miss", "F-MECH-BEARING.0001"),
    ]


def test_a_detection_before_the_fault_could_be_detected_is_leakage_and_fails_the_run():
    fault = _fault(1, "motor-01", 1000.0, detectable=4000.0, clear=90000.0)
    early = _detection("d1", "motor-01", 2500.0)

    with pytest.raises(LeakageError, match="1500.0 s before"):
        MttdAccountant().match([fault], [early])

    recorded = MttdAccountant(config=MttdConfig(leakage_is_fatal=False)).match([fault], [early])
    assert [o.match_kind for o in recorded] == ["leakage", "miss"]
    assert recorded[0].latency_s == -1500.0


def test_ground_truth_that_contradicts_itself_is_refused():
    with pytest.raises(ValueError, match="detectable before it is injected"):
        _fault(1, "motor-01", 1000.0, detectable=500.0)
    with pytest.raises(HealthError, match="share an instance id"):
        MttdAccountant().match(
            [_fault(1, "m-1", 0.0, detectable=1.0), _fault(1, "m-2", 0.0, detectable=1.0)], []
        )


# Precision, recall, F1, and false alarms (variability-and-faults.md C.6, F.5).

BEARING, CURRENT = "F-MECH-BEARING", "F-MECH-CURRENT"
CLASSES = {"bearing_wear": BEARING, "winding_short": CURRENT}
HOURS = {"motor-01": 150.0, "motor-02": 100.0}


def _score(faults, detections, *, hours=HOURS, monitored=None, **config):
    return MttdAccountant(config=MttdConfig(**config)).score(
        faults, detections, operating_hours=hours, guess_classes=CLASSES, monitored=monitored
    )


def test_a_run_is_scored_by_class_and_over_every_class():
    faults = [
        _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0),
        _fault(2, "motor-02", 0.0, detectable=1000.0, clear=9000.0),
    ]
    detections = [
        _detection("found", "motor-01", 2000.0),
        _detection("again", "motor-01", 3000.0),
        _detection("wrong", "motor-01", 4000.0, mode="winding_short"),
    ]

    report = _score(faults, detections)

    bearing, current = report.by_class
    assert (bearing.fault_class, current.fault_class) == (BEARING, CURRENT)
    # One found, one missed, and a second alarm on the one that was found.
    assert (bearing.true_positives, bearing.false_positives, bearing.false_negatives) == (1, 1, 1)
    assert (bearing.precision, bearing.recall, bearing.f1) == (0.5, 0.5, 0.5)
    # One false alarm in 250 device hours is four in a thousand.
    assert (report.operating_hours, bearing.false_alarms_per_1000_h) == (250.0, 4.0)
    # An alarm that finds nothing counts against the class it guessed.
    assert (current.n_faults, current.n_alarms, current.false_positives) == (0, 1, 1)
    assert (current.precision, current.recall, current.f1) == (0.0, None, 0.0)
    overall = report.overall
    assert (overall.fault_class, overall.n_faults, overall.n_alarms) == (None, 2, 3)
    assert overall.precision == pytest.approx(1 / 3)
    assert (overall.recall, overall.f1) == (0.5, pytest.approx(2 / 5))
    assert overall.false_alarms_per_1000_h == 8.0


def test_the_rate_is_over_operating_hours_and_not_over_the_devices_or_the_alarms():
    alarm = [_detection("d1", "motor-01", 2000.0)]

    assert _score([], alarm, hours={"motor-01": 500.0}).overall.false_alarms_per_1000_h == 2.0
    # The same alarm on a device that ran half as long is twice the rate, and
    # a second device that never ran adds nothing.
    idle = {"motor-01": 250.0, "motor-02": 0.0}
    assert _score([], alarm, hours=idle).overall.false_alarms_per_1000_h == 4.0


def test_a_repeat_counts_as_a_false_alarm_with_the_setting_on_or_off():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0)
    twice = [_detection("d1", "motor-01", 2000.0), _detection("d2", "motor-01", 3000.0)]

    assert _score([fault], twice) == _score([fault], twice, repeat_is_false_positive=False)
    assert _score([fault], twice).overall.false_positives == 1


def test_a_leaked_alarm_finds_nothing_and_counts_against_precision():
    fault = _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0)
    early = [_detection("d1", "motor-01", 500.0)]

    with pytest.raises(LeakageError):
        _score([fault], early)
    overall = _score([fault], early, leakage_is_fatal=False).overall

    assert (overall.leakage, overall.false_positives, overall.false_negatives) == (1, 0, 1)
    assert (overall.n_alarms, overall.precision, overall.recall) == (1, 0.0, 0.0)


def test_the_edges_of_a_window_and_two_faults_with_one_alarm():
    whole = _fault(1, "motor-01", 1000.0, detectable=1000.0, clear=5000.0)

    def found(at_s: float) -> int:
        return _score([whole], [_detection("d1", "motor-01", at_s)]).overall.true_positives

    assert (found(1000.0), found(5300.0), found(5300.000001)) == (1, 1, 0)
    overlapping = [whole, _fault(2, "motor-01", 2000.0, detectable=2000.0, clear=5000.0)]
    overall = _score(overlapping, [_detection("d1", "motor-01", 3000.0)]).overall
    assert (overall.true_positives, overall.false_negatives, overall.false_positives) == (1, 1, 0)


def test_a_fault_no_detector_reads_is_left_out_of_recall_and_named():
    faults = [
        _fault(1, "motor-01", 0.0, detectable=1000.0, clear=9000.0, channel="velocity_rms"),
        _fault(2, "motor-01", 0.0, detectable=1000.0, clear=9000.0, channel="temperature"),
        _fault(3, "motor-02", 0.0, detectable=1000.0, clear=9000.0),
        _fault(4, "motor-09", 0.0, detectable=1000.0, clear=9000.0),
    ]
    alarm = [_detection("d1", "motor-01", 2000.0, channel="velocity_rms")]

    report = _score(faults, alarm, monitored={("motor-01", "velocity_rms")})

    assert (report.overall.n_faults, report.overall.recall) == (1, 1.0)
    assert [(one.instance_id, one.reason) for one in report.excluded] == [
        ("F-MECH-BEARING.0002", "no detector reads motor-01 channel temperature"),
        ("F-MECH-BEARING.0003", "no detector reads motor-02 as a whole"),
        ("F-MECH-BEARING.0004", "motor-09 has no operating hours"),
    ]
    # With no streams named, each device that ran is watched whole.
    every = _score(faults, alarm)
    assert (every.overall.n_faults, len(every.excluded)) == (3, 1)


def test_a_run_with_no_fault_and_no_alarm_has_no_precision_and_no_recall():
    report = _score([], [])

    assert report.by_class == () and report.excluded == ()
    overall = report.overall
    assert (overall.precision, overall.recall, overall.f1) == (None, None, None)
    assert overall.false_alarms_per_1000_h == 0.0


def test_what_a_score_refuses():
    alarm = _detection("d1", "motor-01", 2000.0)

    for hours in ({}, {"motor-01": 0.0}):
        with pytest.raises(HealthError, match="no operating hours to score over"):
            _score([], [], hours=hours)
    for bad in (-1.0, float("nan"), float("inf")):
        with pytest.raises(HealthError, match="not a length of time"):
            _score([], [], hours={"motor-01": bad})
    with pytest.raises(HealthError, match="d1 is an alarm on motor-01, which has no operating"):
        _score([], [alarm], hours={"motor-02": 1.0})
    with pytest.raises(HealthError, match="gives no class for it"):
        _score([], [_detection("d1", "motor-01", 2000.0, mode="ghost")])
    with pytest.raises(HealthError, match="share an event id"):
        _score([], [alarm, alarm])


# Scoring reads the published payloads.


def _injected_record(**overrides):
    record = {
        "fault_id": "F-MECH-BEARING",
        "instance_id": "F-MECH-BEARING.0001",
        "device_id": "motor-01",
        "channel_id": "velocity_rms",
        "mode_id": "bearing_wear",
        "catalog_id": "F-MECH-BEARING",
        "params": {"time_to_failure_h": 400},
        "inject_sim_ts": 1000.0,
        "detectable_from_sim_ts": 4000.0,
    }
    record.update(overrides)
    return record


def _detected_record(**overrides):
    record = {
        "detector_id": "pdm.trend",
        "device_id": "motor-01",
        "channel_id": None,
        "mode_id_guess": "bearing_wear",
        "evidence_window": {"start_sim_ts": 4000.0, "end_sim_ts": 4600.0},
        "detect_sim_ts": 4600.0,
        "confidence": None,
    }
    record.update(overrides)
    return record


def test_an_injected_fault_is_read_from_the_payload_of_its_event():
    fault = InjectedFault.from_record(_injected_record(), clear_sim_ts=90000.0)

    assert fault == _fault(
        1, "motor-01", 1000.0, detectable=4000.0, clear=90000.0, channel="velocity_rms"
    )
    assert InjectedFault.from_record(_injected_record()).clear_sim_ts is None


def test_a_detected_fault_is_read_from_the_payload_of_its_event():
    detection = DetectedFault.from_record(_detected_record(), event_id="d1")

    # The payload has no id, and a null confidence is the default of the model.
    assert detection == _detection("d1", "motor-01", 4600.0)
    assert detection.confidence == 1.0
    named = DetectedFault.from_record(_detected_record(channel_id="velocity_rms"), event_id="d1")
    assert named.channel_id == "velocity_rms"
    assert (
        DetectedFault.from_record(_detected_record(confidence=0.4), event_id="d1").confidence == 0.4
    )


def test_the_two_payloads_score_as_the_models_built_by_hand_do():
    fault = InjectedFault.from_record(_injected_record(), clear_sim_ts=90000.0)
    detection = DetectedFault.from_record(_detected_record(), event_id="d1")

    (outcome,) = MttdAccountant().match([fault], [detection])

    assert (outcome.match_kind, outcome.latency_s) == ("true_positive", 600.0)


def test_a_fault_that_never_shows_is_refused_and_so_is_a_payload_with_a_field_gone():
    with pytest.raises(
        HealthError, match=r"F-MECH-BEARING\.0001 has a null detectable_from_sim_ts"
    ):
        InjectedFault.from_record(_injected_record(detectable_from_sim_ts=None))
    for field in ("instance_id", "fault_id", "device_id", "channel_id", "mode_id", "inject_sim_ts"):
        gone = {key: value for key, value in _injected_record().items() if key != field}
        with pytest.raises(HealthError, match=f"an injected fault record has no '{field}'"):
            InjectedFault.from_record(gone)
    for field in (
        "detector_id",
        "device_id",
        "channel_id",
        "mode_id_guess",
        "detect_sim_ts",
        "confidence",
    ):
        gone = {key: value for key, value in _detected_record().items() if key != field}
        with pytest.raises(HealthError, match=f"a detected fault record has no '{field}'"):
            DetectedFault.from_record(gone, event_id="d1")
    with pytest.raises(ValueError, match="detectable before it is injected"):
        InjectedFault.from_record(_injected_record(detectable_from_sim_ts=500.0))
