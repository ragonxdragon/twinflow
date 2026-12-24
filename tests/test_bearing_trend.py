"""Scenario S-IOT-08, the bearing trend, and the last clause of gate VAL-GATE-PDM-001.

docs/design/iot-fleet.md 7.3. `twinflow.sensors.vibration` plays a conveyor
motor with an F-MECH-BEARING fault and keeps the answer key.
`twinflow.fleet.pdm` reads the readings and the twin state, and never the
key. This file is the only place the two meet, and it reads the key only to
score a prediction already made.

The run is 21 days of 15-minute windows at the standing seed. The motor's
shift lengthens from 10 hours a day to 18, so the raw series rises with
nothing wrong. The fault starts on day 4 and is a straight ramp
(`severity_exponent` 1.0) that would fail the bearing on day 20.

The detector fits the duty-cycle correction on the first three days, watches
the residual of the running windows with an EWMA, and fits the trend from
the change the alarm points back to. The prediction scored is the first one
whose whole interval is inside the planning horizon, which is the one that
would raise a work order.

Two trend models are scored. The straight line of 5.14 step 4 holds the
crossing of the straight ramp and is late on a fault that accelerates
(`severity_exponent` 2.1). The ramp model, `assess_ramp`, fits the onset and
the curvature with the rise and holds the crossing of both.

Not asserted here: `maintenance.workorder.requested.v1` and its runbook
reference. Nothing publishes that event yet.
"""

from __future__ import annotations

import pytest

from twinflow.fleet import (
    DutyCycleRegression,
    MannKendall,
    PdmPrediction,
    PdmRampPrediction,
    assess,
    assess_ramp,
)
from twinflow.rng import generator_for
from twinflow.sensors import (
    BearingFault,
    BearingGroundTruth,
    MotorVibration,
    VibrationChannelConfig,
    VibrationSeries,
    shift_schedule,
)

DAY = 86400.0
SEED = 20260101
DEVICE = "conv-02-motor"
REFERENCE_DAYS = 3
#: The detector looks again every hour of running time.
STEP = 4
#: Measured on this code at seeds 1 to 20. See the test that reads it.
HELD_OF_TWENTY = 18
#: The ramp model at the same seeds, on the straight ramp and on the
#: accelerating one. See the test that reads it.
RAMP_HELD_OF_TWENTY = {1.0: 19, 2.1: 19}

CONFIG = VibrationChannelConfig(device_id=DEVICE)
CHANNEL = MotorVibration(CONFIG)
SCHEDULE = shift_schedule(
    21, sample_period_s=CONFIG.sample_period_s, first_day_hours=10.0, last_day_hours=18.0
)


def _fault(severity_exponent: float) -> BearingFault:
    return BearingFault(
        instance_id="F-MECH-BEARING.0001",
        onset_s=4 * DAY,
        time_to_failure_h=16 * 24.0,
        severity_exponent=severity_exponent,
        failure_rms=9.0,
    )


def _run(fault: BearingFault | None, seed: int = SEED) -> VibrationSeries:
    noise = generator_for(f"sensor.vibration.{DEVICE}.noise", base_seed=seed)
    return CHANNEL.series(SCHEDULE, noise, fault=fault)


class Detector:
    """What the fleet side does with one run. It is handed no ground truth."""

    def __init__(self, run: VibrationSeries) -> None:
        reference = [i for i, at in enumerate(run.times) if at < REFERENCE_DAYS * DAY]
        self.fit = DutyCycleRegression.fit(
            [run.observed[i] for i in reference], {"motor": [run.states[i] for i in reference]}
        )
        residual = self.fit.residuals(run.observed, {"motor": list(run.states)})
        running = [i for i, state in enumerate(run.states) if state == "running"]
        self.residual = residual
        self.baseline = [residual[i] for i in running if run.times[i] < REFERENCE_DAYS * DAY]
        self.watched = [i for i in running if run.times[i] >= REFERENCE_DAYS * DAY]
        self.times = run.times
        #: The alarm limit in the residual's terms.
        self.limit = CONFIG.alarm_limit_rms - self.fit.expected({"motor": "running"})

    def first_alarm_s(self) -> float:
        """When the EWMA on the residual first alarms toward the limit."""
        found = assess(
            self.baseline,
            [self.times[i] for i in self.watched],
            [self.residual[i] for i in self.watched],
            limit=self.limit,
            device_id=DEVICE,
            channel_id="vibration_rms",
        )
        assert found.alarm_index is not None
        return self.times[self.watched[found.alarm_index]]

    def prediction_that_raises_a_work_order(self) -> PdmPrediction:
        for end in range(10, len(self.watched) + 1, STEP):
            seen = self.watched[:end]
            found = assess(
                self.baseline,
                [self.times[i] for i in seen],
                [self.residual[i] for i in seen],
                limit=self.limit,
                device_id=DEVICE,
                channel_id="vibration_rms",
            ).prediction
            if found is not None and found.inside_planning_horizon:
                return found
        raise AssertionError("no prediction fell inside the planning horizon")

    def ramp_prediction_that_raises_a_work_order(self) -> PdmRampPrediction:
        """The same watch with the ramp model in place of the line."""
        for end in range(10, len(self.watched) + 1, STEP):
            seen = self.watched[:end]
            found = assess_ramp(
                self.baseline,
                [self.times[i] for i in seen],
                [self.residual[i] for i in seen],
                limit=self.limit,
                device_id=DEVICE,
                channel_id="vibration_rms",
            ).prediction
            if found is not None and found.inside_planning_horizon:
                return found
        raise AssertionError("no ramp prediction fell inside the planning horizon")


def _holds(prediction: PdmPrediction | PdmRampPrediction, truth: BearingGroundTruth) -> bool:
    assert prediction.crossing_lower_ts is not None
    assert prediction.crossing_upper_ts is not None
    return prediction.crossing_lower_ts <= truth.alarm_crossing_s <= prediction.crossing_upper_ts


def test_the_duty_cycle_correction_removes_the_schedule_so_the_trend_is_not_the_shift_pattern():
    healthy = _run(fault=None)
    detector = Detector(healthy)

    raw = MannKendall().test(healthy.observed)
    corrected = MannKendall().test([detector.residual[i] for i in detector.watched])

    assert raw.trend == "increasing"
    assert corrected.trend == "none"


def test_val_gate_pdm_001_the_predicted_interval_holds_the_true_crossing_time():
    fault = _fault(severity_exponent=1.0)
    prediction = Detector(_run(fault)).prediction_that_raises_a_work_order()
    truth = CHANNEL.ground_truth(fault)

    assert prediction.subject == "pdm.prediction.v1"
    assert prediction.mann_kendall.trend == "increasing"
    assert prediction.time_to_threshold.status == "bounded"
    assert (
        0 < prediction.slope_lower_per_s <= prediction.slope_per_s <= prediction.slope_upper_per_s
    )
    assert _holds(prediction, truth)
    # The clean level reaches the limit on day 9.71. The prediction is made
    # on day 4.5, more than five days ahead of it.
    assert truth.alarm_crossing_s == pytest.approx((4 + 16 * 2.5 / 7.0) * DAY)
    assert prediction.predicted_at == pytest.approx(4.5 * DAY, abs=0.1 * DAY)
    assert prediction.crossing_lower_ts == pytest.approx(5.62 * DAY, abs=0.01 * DAY)
    assert prediction.crossing_upper_ts == pytest.approx(33.61 * DAY, abs=0.01 * DAY)


def test_the_trend_is_raised_before_the_raw_reading_reaches_its_alarm_limit():
    run = _run(_fault(severity_exponent=1.0))
    prediction = Detector(run).prediction_that_raises_a_work_order()

    raw_alarm = next(
        at for at, value in zip(run.times, run.observed, strict=True)
        if value >= CONFIG.alarm_limit_rms
    )  # fmt: skip

    assert prediction.predicted_at < raw_alarm
    assert raw_alarm - prediction.predicted_at > 4 * DAY


def test_the_same_seed_gives_the_same_prediction():
    fault = _fault(severity_exponent=1.0)

    first = Detector(_run(fault)).prediction_that_raises_a_work_order()
    again = Detector(_run(fault)).prediction_that_raises_a_work_order()

    assert first == again


def test_how_often_the_interval_holds_the_true_crossing_over_twenty_seeds():
    """A measurement, pinned so a change to it is seen.

    18 of 20 is below the 95% the slope interval is built for. The interval
    covers the slope alone. The onset the line is fitted from is an estimate
    as well, and an onset placed early flattens the line and moves the
    interval late.
    """
    fault = _fault(severity_exponent=1.0)
    truth = CHANNEL.ground_truth(fault)

    held = [
        _holds(Detector(_run(fault, seed)).prediction_that_raises_a_work_order(), truth)
        for seed in range(1, 21)
    ]

    assert sum(held) == HELD_OF_TWENTY


def test_a_fault_that_accelerates_is_predicted_late_by_a_straight_line():
    """The known limit of 5.14 step 4, pinned as a fact and not as a goal.

    With `severity_exponent` 2.1 the wear speeds up toward failure. A straight
    line through what has been seen cannot know that, and its whole interval
    falls after the true crossing. The ramp model below holds it.
    """
    fault = _fault(severity_exponent=2.1)
    prediction = Detector(_run(fault)).prediction_that_raises_a_work_order()
    truth = CHANNEL.ground_truth(fault)

    assert prediction.time_to_threshold.status == "bounded"
    assert prediction.crossing_lower_ts is not None
    assert prediction.crossing_lower_ts > truth.alarm_crossing_s
    assert not _holds(prediction, truth)


def test_the_straight_line_is_late_on_the_accelerating_fault_at_every_one_of_twenty_seeds():
    """A measurement, pinned so a change to it is seen."""
    fault = _fault(severity_exponent=2.1)
    truth = CHANNEL.ground_truth(fault)

    late = 0
    for seed in range(1, 21):
        prediction = Detector(_run(fault, seed)).prediction_that_raises_a_work_order()
        assert prediction.crossing_lower_ts is not None
        late += prediction.crossing_lower_ts > truth.alarm_crossing_s

    assert late == 20


def test_val_gate_pdm_001_the_ramp_interval_holds_the_true_crossing_of_an_accelerating_fault():
    fault = _fault(severity_exponent=2.1)
    prediction = Detector(_run(fault)).ramp_prediction_that_raises_a_work_order()
    truth = CHANNEL.ground_truth(fault)

    assert (prediction.subject, prediction.model) == ("pdm.prediction.v1", "power_ramp")
    assert prediction.time_to_threshold.status == "bounded"
    assert _holds(prediction, truth)
    # The clean level reaches the limit on day 13.80. The prediction is made
    # on day 8.3, more than five days ahead of it.
    assert truth.alarm_crossing_s == pytest.approx((4 + 16 * (2.5 / 7.0) ** (1 / 2.1)) * DAY)
    assert prediction.predicted_at == pytest.approx(8.3 * DAY, abs=0.1 * DAY)
    assert prediction.crossing_lower_ts == pytest.approx(11.60 * DAY, abs=0.05 * DAY)
    assert prediction.crossing_upper_ts == pytest.approx(37.06 * DAY, abs=0.05 * DAY)
    # The fit reads the wear as speeding up, and no supported curve sits at
    # the end of the exponents tried.
    assert prediction.exponent > 1.0
    assert not prediction.exponent_at_edge


def test_the_ramp_interval_holds_the_true_crossing_of_the_straight_ramp_as_well():
    fault = _fault(severity_exponent=1.0)
    prediction = Detector(_run(fault)).ramp_prediction_that_raises_a_work_order()
    truth = CHANNEL.ground_truth(fault)

    assert prediction.time_to_threshold.status == "bounded"
    assert _holds(prediction, truth)
    assert prediction.predicted_at == pytest.approx(5.3 * DAY, abs=0.1 * DAY)
    assert prediction.crossing_lower_ts == pytest.approx(7.08 * DAY, abs=0.05 * DAY)
    assert prediction.crossing_upper_ts == pytest.approx(34.27 * DAY, abs=0.05 * DAY)


@pytest.mark.slow
@pytest.mark.parametrize("severity_exponent", sorted(RAMP_HELD_OF_TWENTY))
def test_how_often_the_ramp_interval_holds_the_true_crossing_over_twenty_seeds(
    severity_exponent: float,
):
    """A measurement, pinned so a change to it is seen.

    19 of 20 on both shapes, from an interval built for 95%. The ramp fits
    its own onset and curvature, so the two things the straight line gets
    wrong are inside the interval and not outside it.
    """
    fault = _fault(severity_exponent=severity_exponent)
    truth = CHANNEL.ground_truth(fault)

    held = [
        _holds(Detector(_run(fault, seed)).ramp_prediction_that_raises_a_work_order(), truth)
        for seed in range(1, 21)
    ]

    assert sum(held) == RAMP_HELD_OF_TWENTY[severity_exponent]


def test_the_ewma_alarms_before_the_time_the_answer_key_calls_detectable():
    """An open question, pinned: iot-fleet.md 9.22.

    `detectable_from` is the first instant one sample's shift passes three
    noise standard deviations. An EWMA adds up many small shifts, so on a
    ramp it alarms after the onset and before that instant. The scoring rule
    of variability-and-faults.md C.6 expects no detection that early and
    reads one as label leakage, which this is not: the detector is handed
    readings and twin state alone.
    """
    fault = _fault(severity_exponent=1.0)
    truth = CHANNEL.ground_truth(fault)

    alarms = [Detector(_run(fault, seed)).first_alarm_s() for seed in [SEED, *range(1, 21)]]

    assert all(truth.t_inject < at < truth.detectable_from for at in alarms)
