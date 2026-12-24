"""The motor vibration channel and the bearing fault of F-MECH-BEARING."""

from __future__ import annotations

from dataclasses import replace

import pytest

from twinflow.rng import generator_for
from twinflow.sensors import (
    BearingFault,
    MotorVibration,
    VibrationChannelConfig,
    VibrationError,
    shift_schedule,
)

DAY = 86400.0
STREAM = "sensor.vibration.conv-02-motor.noise"


def _channel(**overrides) -> MotorVibration:
    return MotorVibration(VibrationChannelConfig(device_id="conv-02-motor", **overrides))


_FAULT = BearingFault(
    instance_id="F-MECH-BEARING.0001",
    onset_s=4 * DAY,
    time_to_failure_h=16 * 24.0,
    severity_exponent=1.0,
    failure_rms=9.0,
)


def _fault(**overrides: float) -> BearingFault:
    return replace(_FAULT, **overrides)


def test_a_healthy_motor_reads_its_running_level_and_its_idle_level():
    channel = _channel()

    assert channel.clean_rms(0.0, "running") == 2.0
    assert channel.clean_rms(0.0, "idle") == 0.2
    with pytest.raises(VibrationError, match="'running' or 'idle'"):
        channel.clean_rms(0.0, "faulted")


def test_the_fault_ramps_the_running_level_from_onset_to_failure_and_spares_the_idle_one():
    channel = _channel()
    fault = _fault()

    assert channel.clean_rms(4 * DAY, "running", fault) == 2.0
    assert channel.clean_rms(12 * DAY, "running", fault) == pytest.approx(5.5)
    assert channel.clean_rms(20 * DAY, "running", fault) == pytest.approx(9.0)
    assert channel.clean_rms(30 * DAY, "running", fault) == pytest.approx(9.0)
    assert channel.clean_rms(12 * DAY, "idle", fault) == 0.2


def test_the_severity_exponent_bends_the_ramp_and_its_inverse_undoes_it():
    fault = _fault(severity_exponent=2.0)

    assert fault.severity(12 * DAY) == pytest.approx(0.25)
    assert fault.time_of_severity(0.25) == pytest.approx(12 * DAY)
    assert fault.severity(3 * DAY) == 0.0
    assert fault.failure_s == 20 * DAY


def test_the_ground_truth_is_the_closed_form_of_the_fault_and_the_channel():
    truth = _channel().ground_truth(_fault())

    # Rise 7.0 mm/s over 16 days. The alarm limit of 4.5 is 2.5 above the
    # running level, and three noise deviations are 0.45.
    assert truth.fault_id == "F-MECH-BEARING"
    assert truth.onset_profile == "ramp"
    assert (truth.t_inject, truth.t_failure) == (4 * DAY, 20 * DAY)
    assert truth.alarm_crossing_s == pytest.approx((4 + 16 * 2.5 / 7.0) * DAY)
    assert truth.detectable_from == pytest.approx((4 + 16 * 0.45 / 7.0) * DAY)
    assert truth.parameters == {
        "time_to_failure_h": 384.0,
        "severity_exponent": 1.0,
        "failure_rms": 9.0,
    }


def test_the_true_crossing_of_a_bent_ramp_is_where_the_clean_level_meets_the_limit():
    channel = _channel()
    fault = _fault(severity_exponent=2.1)

    truth = channel.ground_truth(fault)

    assert channel.clean_rms(truth.alarm_crossing_s, "running", fault) == pytest.approx(4.5)
    assert channel.clean_rms(truth.detectable_from, "running", fault) == pytest.approx(2.45)


def test_a_series_keeps_the_reading_and_the_answer_key_apart():
    channel = _channel()
    states = shift_schedule(6, sample_period_s=900.0, first_day_hours=12.0, last_day_hours=12.0)

    run = channel.series(states, generator_for(STREAM, base_seed=7), fault=_fault())

    assert len(run.times) == len(run.observed) == len(run.clean) == 6 * 96
    assert run.times[1] - run.times[0] == 900.0
    assert run.observed != run.clean
    assert max(abs(o - c) for o, c in zip(run.observed, run.clean, strict=True)) < 1.0
    assert set(run.states) == {"running", "idle"}


def test_a_fault_moves_the_clean_level_and_consumes_no_draw():
    channel = _channel()
    states = shift_schedule(8, sample_period_s=900.0, first_day_hours=12.0, last_day_hours=12.0)

    healthy = channel.series(states, generator_for(STREAM, base_seed=7))
    faulted = channel.series(states, generator_for(STREAM, base_seed=7), fault=_fault())

    noise_healthy = [o - c for o, c in zip(healthy.observed, healthy.clean, strict=True)]
    noise_faulted = [o - c for o, c in zip(faulted.observed, faulted.clean, strict=True)]
    assert noise_faulted == pytest.approx(noise_healthy, abs=1e-12)
    before_onset = [i for i, at in enumerate(healthy.times) if at <= 4 * DAY]
    assert all(healthy.observed[i] == faulted.observed[i] for i in before_onset)
    assert faulted.clean[-40] > healthy.clean[-40]


def test_the_same_seed_gives_the_same_series_and_another_seed_another():
    channel = _channel()
    states = shift_schedule(2, sample_period_s=900.0, first_day_hours=8.0, last_day_hours=8.0)

    first = channel.series(states, generator_for(STREAM, base_seed=7))
    again = channel.series(states, generator_for(STREAM, base_seed=7))
    other = channel.series(states, generator_for(STREAM, base_seed=8))

    assert first == again
    assert first.observed != other.observed


def test_a_schedule_lengthens_its_running_block_from_the_first_day_to_the_last():
    states = shift_schedule(5, sample_period_s=900.0, first_day_hours=8.0, last_day_hours=16.0)

    per_day = [states[day * 96 : (day + 1) * 96].count("running") for day in range(5)]

    assert per_day == [32, 40, 48, 56, 64]
    assert states[23] == "idle"
    assert states[24] == "running"


def test_a_channel_or_a_fault_that_makes_no_sense_is_refused():
    with pytest.raises(VibrationError, match="idle_rms < running_rms < alarm_limit_rms"):
        _channel(running_rms=5.0)
    with pytest.raises(VibrationError, match="must be positive"):
        _channel(noise_sd=0.0)
    with pytest.raises(VibrationError, match="time_to_failure_h must be positive"):
        _fault(time_to_failure_h=0.0)
    with pytest.raises(VibrationError, match="the alarm would never ring"):
        _channel().ground_truth(_fault(failure_rms=4.0))
    with pytest.raises(VibrationError, match="must divide a day"):
        shift_schedule(2, sample_period_s=7000.0, first_day_hours=8.0, last_day_hours=8.0)
    with pytest.raises(VibrationError, match="at most 18 hours"):
        shift_schedule(2, sample_period_s=900.0, first_day_hours=8.0, last_day_hours=20.0)
