"""`FleetHealthHistory`: the fleet over a window, from the events of one run.

The run here is three devices. A conveyor motor is scored healthy, then twice
with a worn bearing, which degrades it once the low score has stood for the
dwell. A dock portal's reader is scored once with a severity 9 mode, which
fails it at once. A second motor enrolls and is never scored.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from twinflow.fleet import (
    DetectedFault,
    DetectionPrior,
    DetectionPriorEntry,
    DeviceEnrolled,
    DeviceHealthReport,
    DeviceRegistry,
    DeviceSpec,
    FaultClassDetection,
    FleetHealthHistory,
    FleetHealthReport,
    FmeaMode,
    HealthError,
    HealthScored,
    HealthScorer,
    InjectedFault,
    LeakageError,
    ModeRating,
    MttdAccountant,
    OccurrencePrior,
    OccurrencePriorEntry,
    RegistryError,
)

MOTOR, READER, SPARE = "conv-02-motor", "dock-3-portal-a", "conv-04-motor"
PLACES = {
    MOTOR: ("motor", "acme/dc-01/sortation/conv-02/conv-02-motor"),
    READER: ("rfid_reader", "acme/dc-01/receiving/dock-3/dock-3-portal-a"),
    SPARE: ("motor", "acme/dc-01/sortation/conv-04/conv-04-motor"),
}
BASIS = "repo-defined test prior"

SCORER = HealthScorer(
    occurrence_prior=OccurrencePrior(
        entries=(
            OccurrencePriorEntry(
                mode_id="bearing_wear", device_type="motor", rating=10, basis=BASIS
            ),
            OccurrencePriorEntry(
                mode_id="ant_vswr", device_type="rfid_reader", rating=4, basis=BASIS
            ),
        )
    ),
    detection_prior=DetectionPrior(
        entries=(
            DetectionPriorEntry(
                detector_id="pdm.trend", mode_id="bearing_wear", rating=10, basis=BASIS
            ),
            DetectionPriorEntry(detector_id="rf.vswr", mode_id="ant_vswr", rating=5, basis=BASIS),
        )
    ),
)
WORN = FmeaMode(mode_id="bearing_wear", detector_id="pdm.trend", severity=8, confidence=1.0)
MISMATCHED = FmeaMode(mode_id="ant_vswr", detector_id="rf.vswr", severity=9, confidence=0.8)


def specs() -> list[DeviceSpec]:
    return [
        DeviceSpec(
            device_id=device,
            edge_node_id="edge-01",
            type_id=kind,
            serial=f"SN-{device}",
            uns_path=path,
        )
        for device, (kind, path) in PLACES.items()
    ]


def enrolled(seq: int, at: float, device: str) -> DeviceEnrolled:
    return DeviceEnrolled(
        sim_ts=at,
        producer_id="fleet",
        seq=seq,
        device_id=device,
        serial=f"SN-{device}",
        cert_fingerprint="c1" * 32,
        uns_path=PLACES[device][1],
        edge_node_id="edge-01",
    )


def scored(seq: int, at: float, device: str, *modes: FmeaMode) -> HealthScored:
    return HealthScored(
        sim_ts=at,
        producer_id="fleet",
        seq=seq,
        device_id=device,
        score=SCORER.score(device, PLACES[device][0], list(modes)),
    )


def events() -> list:
    return [
        enrolled(0, 10.0, MOTOR),
        enrolled(1, 11.0, READER),
        enrolled(2, 12.0, SPARE),
        scored(3, 100.0, MOTOR),
        scored(4, 400.0, MOTOR, WORN),
        scored(5, 500.0, READER, MISMATCHED),
        scored(6, 800.0, MOTOR, WORN),
    ]


def fault(instance: int, device: str, inject: float, *, lag: float = 50.0) -> InjectedFault:
    bearing = device != READER
    return InjectedFault(
        instance_id=f"F.{instance:04d}",
        fault_id="F-MECH-BEARING" if bearing else "F-RF-VSWR",
        device_id=device,
        mode_id="bearing_wear" if bearing else "ant_vswr",
        inject_sim_ts=inject,
        detectable_from_sim_ts=inject + lag,
    )


def found(event: str, device: str, at: float) -> DetectedFault:
    bearing = device != READER
    return DetectedFault(
        event_id=event,
        detector_id="pdm.trend" if bearing else "rf.vswr",
        device_id=device,
        mode_id_guess="bearing_wear" if bearing else "ant_vswr",
        detect_sim_ts=at,
    )


FAULTS = [fault(1, MOTOR, 300.0), fault(2, SPARE, 350.0), fault(3, READER, 450.0)]
DETECTIONS = [found("d1", MOTOR, 400.0), found("d2", READER, 520.0), found("d3", SPARE, 950.0)]


def history(
    *,
    tick_hz: int = 1000,
    injected: Sequence[InjectedFault] = FAULTS,
    detections: Sequence[DetectedFault] = DETECTIONS,
) -> FleetHealthHistory:
    return FleetHealthHistory(
        specs(), events(), tick_hz=tick_hz, injected=injected, detections=detections
    )


def by_id(report: FleetHealthReport) -> dict[str, DeviceHealthReport]:
    return {device.device_id: device for device in report.devices}


def test_each_device_has_its_last_score_inside_the_window_and_its_state_at_the_end():
    report = history().report(0.0, 1000.0)

    assert [device.device_id for device in report.devices] == sorted(PLACES)
    devices = by_id(report)
    assert devices[MOTOR].health_score == pytest.approx(60.0)
    assert devices[MOTOR].lifecycle_state == "degraded"
    assert devices[READER].health_score == pytest.approx(92.8)
    assert devices[READER].lifecycle_state == "failed"
    assert (devices[MOTOR].device_type, devices[MOTOR].area) == ("motor", "sortation")
    assert (devices[READER].device_type, devices[READER].area) == ("rfid_reader", "receiving")


def test_a_device_the_window_never_scored_has_no_score_and_no_mode_and_keeps_its_state():
    spare = by_id(history().report(0.0, 1000.0))[SPARE]

    assert (spare.health_score, spare.active_modes) == (None, ())
    assert spare.lifecycle_state == "enrolled"

    # The motor was scored at 100 s, 400 s, and 800 s. A window after all three
    # holds no score for it, and the state every earlier event left stands.
    later = by_id(history().report(900.0, 1000.0))[MOTOR]
    assert (later.health_score, later.active_modes) == (None, ())
    assert later.lifecycle_state == "degraded"


def test_the_state_is_the_one_the_registry_holds_at_the_end_of_the_window():
    # At 500 s the low score has stood for 100 s of the 300 s dwell.
    early = by_id(history().report(0.0, 500.0))
    assert early[MOTOR].health_score == pytest.approx(60.0)
    assert early[MOTOR].lifecycle_state == "healthy"

    for end in (50.0, 450.0, 500.0, 800.0, 801.0, 2000.0):
        registry = DeviceRegistry(specs())
        registry.replay(event for event in events() if event.sim_ts < end)
        report = history().report(0.0, end)
        assert {d.device_id: d.lifecycle_state for d in report.devices} == {
            record.device_id: record.lifecycle_state for record in registry.records()
        }


def test_an_event_at_the_end_of_the_window_is_outside_it():
    at_the_score = by_id(history().report(0.0, 500.0))[READER]
    past_the_score = by_id(history().report(0.0, 500.001))[READER]

    assert (at_the_score.health_score, at_the_score.lifecycle_state) == (None, "enrolled")
    assert past_the_score.health_score == pytest.approx(92.8)
    assert past_the_score.lifecycle_state == "failed"


def test_a_score_before_the_window_is_not_the_windows_score():
    motor = by_id(history().report(150.0, 390.0))[MOTOR]

    assert motor.health_score is None
    assert motor.lifecycle_state == "healthy"


def test_a_mode_carries_its_three_ratings_by_name_and_their_product():
    motor = by_id(history().report(0.0, 1000.0))[MOTOR]

    assert motor.active_modes == (
        ModeRating(
            mode_id="bearing_wear",
            detector_id="pdm.trend",
            severity=8,
            occurrence=10,
            detection=10,
            rpn=800,
            confidence=0.5,
        ),
    )
    reader = by_id(history().report(0.0, 1000.0))[READER].active_modes[0]
    assert (reader.severity, reader.occurrence, reader.detection, reader.rpn) == (9, 4, 5, 180)
    assert reader.confidence == pytest.approx(0.4)


def test_the_time_to_detect_is_over_the_faults_the_window_injected():
    report = history().report(0.0, 1000.0)

    assert report.detection == (
        FaultClassDetection(
            fault_class="F-MECH-BEARING",
            n_injected=2,
            n_detected=2,
            detection_rate=1.0,
            censored_n=0,
            mttd_from_onset_mean_s=350.0,
            mttd_mean_s=300.0,
            p50_s=300.0,
            p90_s=500.0,
            max_s=550.0,
        ),
        FaultClassDetection(
            fault_class="F-RF-VSWR",
            n_injected=1,
            n_detected=1,
            detection_rate=1.0,
            censored_n=0,
            mttd_from_onset_mean_s=70.0,
            mttd_mean_s=20.0,
            p50_s=20.0,
            p90_s=20.0,
            max_s=20.0,
        ),
    )
    assert report.detection == tuple(
        FaultClassDetection.of(mttd) for mttd in MttdAccountant().summarize(FAULTS, DETECTIONS)
    )


def test_a_fault_found_after_the_window_ends_is_censored_in_it():
    # The spare motor's fault is injected at 350 s and found at 950 s.
    bearing = history().report(0.0, 900.0).detection[0]

    assert (bearing.n_injected, bearing.n_detected, bearing.censored_n) == (2, 1, 1)
    assert bearing.detection_rate == 0.5
    assert (bearing.mttd_mean_s, bearing.max_s) == (50.0, 50.0)


def test_a_window_that_injects_no_fault_reports_no_time_to_detect():
    assert history().report(600.0, 1000.0).detection == ()
    assert history(injected=(), detections=()).report(0.0, 1000.0).detection == ()


def test_a_window_in_ticks_is_the_same_window_in_seconds():
    class Window:
        start_sim_ticks = 150_000
        end_sim_ticks = 900_000

    assert history().fleet_health(Window()) == history().report(150.0, 900.0)
    assert history(tick_hz=10).fleet_health(Window()) == history().report(15_000.0, 90_000.0)


def test_the_order_the_events_are_handed_over_in_does_not_reach_the_report():
    backwards = FleetHealthHistory(
        list(reversed(specs())),
        list(reversed(events())),
        tick_hz=1000,
        injected=list(reversed(FAULTS)),
        detections=list(reversed(DETECTIONS)),
    )

    assert backwards.report(0.0, 1000.0) == history().report(0.0, 1000.0)
    assert backwards.report(0.0, 1000.0).model_dump_json() == (
        history().report(0.0, 1000.0).model_dump_json()
    )


def test_the_accountant_the_history_is_given_decides_what_leakage_does():
    early = [found("d0", MOTOR, 310.0)]

    with pytest.raises(LeakageError):
        history(detections=early).report(0.0, 1000.0)


@pytest.mark.parametrize("tick_hz", [0, -1000])
def test_a_tick_rate_that_is_not_positive_is_refused(tick_hz):
    with pytest.raises(HealthError, match="ticks in one second"):
        history(tick_hz=tick_hz)


def test_a_fleet_with_no_device_is_refused():
    with pytest.raises(HealthError, match="no device"):
        FleetHealthHistory([], [], tick_hz=1000)


@pytest.mark.parametrize("path", ["acme/dc-01", "acme/dc-01//conv-02/motor", "motor"])
def test_a_device_whose_path_names_no_area_is_refused(path):
    spec = DeviceSpec(
        device_id=MOTOR, edge_node_id="edge-01", type_id="motor", serial="SN-1", uns_path=path
    )

    with pytest.raises(HealthError, match="names no area"):
        FleetHealthHistory([spec], [], tick_hz=1000)


def test_an_event_for_a_device_the_fleet_does_not_hold_is_refused_when_the_history_is_built():
    stray = enrolled(9, 20.0, MOTOR).model_copy(update={"device_id": "ghost-01"})

    with pytest.raises(RegistryError, match="ghost-01"):
        FleetHealthHistory(specs(), [*events(), stray], tick_hz=1000)


@pytest.mark.parametrize(("start", "end"), [(100.0, 100.0), (500.0, 100.0)])
def test_a_window_that_does_not_move_forward_is_refused(start, end):
    with pytest.raises(HealthError, match="the window starts"):
        history().report(start, end)
